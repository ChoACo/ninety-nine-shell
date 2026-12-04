from __future__ import annotations

import hashlib
import json
import os
import sys
import traceback
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

from PIL import (
    Image,
    ImageChops,
    ImageEnhance,
    ImageFilter,
    ImageOps,
    ImageStat,
    UnidentifiedImageError,
)

from core.diagnostics import diagnostics
from core.models import ImageType, ProductItem, normalize_image_type

CANVAS_SIZE = 1_200
CENTER_COLOR = "#F8F9FA"
EDGE_COLOR = "#E9ECEF"
STUDIO_SUFFIX = "_studio"
STUDIO_TEMP_SUFFIX = "_studio_tmp"
BACKUP_FOLDER_NAME = "원본사진"
STAGING_FOLDER_NAME = ".ninety-nine-studio"
REVIEW_FOLDER_NAME = "확인요망"
IGNORED_FOLDER_MARKERS = (BACKUP_FOLDER_NAME, REVIEW_FOLDER_NAME, "확인 요망 상품", STAGING_FOLDER_NAME)
DERIVED_IMAGE_SUFFIXES = (
    "_studio.jpg",
    "_studio.png",
    "_studio_tmp.jpg",
    "_clean.jpg",
)
ELIGIBLE_IMAGE_TYPES = frozenset({ImageType.FRONT, ImageType.BACK})
U2NET_MODEL_SIZE = 175_997_641
U2NET_MODEL_SHA256 = "8D10D2F3BB75AE3B6D527C77944FC5E7DCD94B29809D47A739A7A728A912B491"
STUDIO_RENDERER_VERSION = "u2net-8d10d2f3-v1"
STUDIO_METADATA_SUFFIX = ".studio.json"
_IMAGE_TYPE_ALIASES = {
    "FRONT": ImageType.FRONT,
    "FRONT_FULL": ImageType.FRONT,
    "BACK": ImageType.BACK,
    "BACK_FULL": ImageType.BACK,
    "DETAIL": ImageType.DETAIL,
    "DETAIL_BODY": ImageType.DETAIL,
}

BackgroundRemover = Callable[[Image.Image], Image.Image | bytes | bytearray]
_REMBG_FAILURE_LOCK = threading.Lock()
_REMBG_FAILURE_LOGGED = False
_STUDIO_SWAP_LOCK = threading.RLock()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


@lru_cache(maxsize=8)
def _verified_model(path_text: str, size: int, modified_ns: int) -> Path:
    del size, modified_ns
    path = Path(path_text)
    if path.stat().st_size != U2NET_MODEL_SIZE or _sha256(path) != U2NET_MODEL_SHA256:
        raise RuntimeError(
            "스튜디오 U2Net 모델 파일이 손상되었거나 공식 버전이 아닙니다. "
            "Ninety-Nine Seller 1.1.2 이상 설치 파일로 다시 설치해 주세요."
        )
    return path


def _model_candidates() -> list[tuple[Path, Path]]:
    candidates: list[tuple[Path, Path]] = []
    legacy_home = os.getenv("U2NET_HOME", "").strip()
    if legacy_home:
        root = Path(legacy_home).expanduser().resolve()
        candidates.append((root, root / "u2net.onnx"))
    rembg_home = os.getenv("REMBG_HOME", "").strip()
    if rembg_home:
        root = Path(rembg_home).expanduser().resolve()
        candidates.append((root, root / "models" / "u2net" / "u2net.onnx"))
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent / "models" / "rembg"
        candidates.append((root, root / "models" / "u2net" / "u2net.onnx"))
    source_root = Path(__file__).resolve().parents[1] / "assets" / "rembg"
    candidates.append(
        (source_root, source_root / "models" / "u2net" / "u2net.onnx")
    )
    default_root = Path.home() / ".rembg"
    candidates.append(
        (default_root, default_root / "models" / "u2net" / "u2net.onnx")
    )
    return candidates


def configure_studio_model() -> Path:
    """Select and verify the bundled official model without downloading it."""

    invalid_error: RuntimeError | None = None
    seen: set[str] = set()
    for home, model in _model_candidates():
        key = str(model).casefold()
        if key in seen or not model.is_file():
            continue
        seen.add(key)
        try:
            stat = model.stat()
            verified = _verified_model(str(model), stat.st_size, stat.st_mtime_ns)
        except (OSError, RuntimeError) as exc:
            invalid_error = RuntimeError(str(exc))
            continue
        if model.parent == home:
            os.environ["U2NET_HOME"] = str(home)
            os.environ.pop("REMBG_HOME", None)
        else:
            os.environ.pop("U2NET_HOME", None)
            os.environ["REMBG_HOME"] = str(home)
        return verified
    if invalid_error is not None:
        raise invalid_error
    raise RuntimeError(
        "고품질 스튜디오 U2Net 모델을 찾을 수 없습니다. "
        "Ninety-Nine Seller 1.1.2 이상 설치 파일로 다시 설치해 주세요."
    )


@dataclass(frozen=True, slots=True)
class StudioRenderResult:
    source_path: str
    output_path: str
    mask_engine: str
    created: bool


@dataclass(slots=True)
class StudioBatchResult:
    mapping: dict[str, str] = field(default_factory=dict)
    backups: dict[str, str] = field(default_factory=dict)
    mask_engines: dict[str, str] = field(default_factory=dict)
    rendered: int = 0
    reused: int = 0
    skipped: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class StudioRenderStatus:
    total: int
    completed: int
    missing_paths: tuple[str, ...]

    @property
    def percent(self) -> int:
        return 100 if self.total == 0 else round(self.completed / self.total * 100)

    @property
    def complete(self) -> bool:
        return not self.missing_paths


@dataclass(frozen=True, slots=True)
class _StudioCandidate:
    source: Path
    image_type: ImageType
    dominant_color: tuple[int, int, int] | None = None
    rotation_degrees: int = 0
    rotation_confidence: float = 0.0


def studio_output_path(
    image_path: str | Path, output_dir: str | Path | None = None
) -> Path:
    source = Path(image_path).expanduser().resolve()
    if source.stem.casefold().endswith(STUDIO_TEMP_SUFFIX):
        return source
    directory = (
        Path(output_dir).expanduser().resolve() if output_dir else source.parent
    )
    return directory / f"{source.stem}{STUDIO_TEMP_SUFFIX}.jpg"


def is_studio_derivative_path(image_path: str | Path) -> bool:
    name = Path(image_path).name.casefold()
    return any(name.endswith(suffix) for suffix in DERIVED_IMAGE_SUFFIXES)


def _normalize_image_type(image_type: object) -> ImageType | None:
    raw_value = str(image_type or "").strip()
    enum_name = raw_value.rsplit(".", 1)[-1].upper()
    return _IMAGE_TYPE_ALIASES.get(enum_name, normalize_image_type(image_type))


def is_studio_eligible(image_type: object) -> bool:
    return _normalize_image_type(image_type) in ELIGIBLE_IMAGE_TYPES


def preferred_studio_path(image_path: str | Path) -> str:
    """Studio output atomically replaces the source name, so it is always preferred."""

    return str(Path(image_path).expanduser().resolve())


def _color_distance(
    first: tuple[int, int, int], second: tuple[int, int, int]
) -> float:
    return sum((left - right) ** 2 for left, right in zip(first, second, strict=True)) ** 0.5


def extract_dominant_color(image_path: str | Path) -> tuple[int, int, int]:
    """Extract the garment's dominant RGB color while rejecting corner backdrop."""

    source_path = Path(image_path).expanduser().resolve()
    try:
        with Image.open(source_path) as opened:
            rgb = ImageOps.exif_transpose(opened).convert("RGB")
            rgb.thumbnail((128, 128), Image.Resampling.LANCZOS)
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError(f"주 색상을 추출할 수 없는 이미지입니다: {source_path.name}") from exc

    background = _corner_background_color(rgb)
    width, height = rgb.size
    inset_x = max(1, round(width * 0.06))
    inset_y = max(1, round(height * 0.04))
    candidates = [
        pixel
        for y in range(inset_y, height - inset_y)
        for x in range(inset_x, width - inset_x)
        if _color_distance((pixel := rgb.getpixel((x, y))), background) >= 28
    ]
    if not candidates:
        candidates = [
            rgb.getpixel((x, y))
            for y in range(height)
            for x in range(width)
        ]
    strip = Image.new("RGB", (len(candidates), 1))
    strip.putdata(candidates)
    quantized = strip.quantize(colors=12, method=Image.Quantize.MEDIANCUT)
    counts = quantized.getcolors(maxcolors=256) or []
    palette = quantized.getpalette() or []
    if not counts or not palette:
        return tuple(int(channel) for channel in ImageStat.Stat(strip).median)  # type: ignore[return-value]
    _count, palette_index = max(counts)
    offset = palette_index * 3
    return tuple(int(channel) for channel in palette[offset : offset + 3])  # type: ignore[return-value]


def detail_has_wall_background(
    image_path: str | Path, dominant_color: tuple[int, int, int] | None
) -> bool:
    """Conservatively distinguish a wall-backed detail from a fabric-filling macro."""

    if dominant_color is None:
        return False
    try:
        with Image.open(Path(image_path).expanduser().resolve()) as opened:
            rgb = ImageOps.exif_transpose(opened).convert("RGB")
            rgb.thumbnail((128, 128), Image.Resampling.LANCZOS)
    except (OSError, UnidentifiedImageError):
        return False
    width, height = rgb.size
    border = max(2, min(width, height) // 10)
    edge_pixels = [
        rgb.getpixel((x, y))
        for y in range(height)
        for x in range(width)
        if x < border or x >= width - border or y < border or y >= height - border
    ]
    if not edge_pixels:
        return False
    background = _corner_background_color(rgb)
    background_share = sum(
        _color_distance(pixel, background) <= 34 for pixel in edge_pixels
    ) / len(edge_pixels)
    garment_edge_share = sum(
        _color_distance(pixel, dominant_color) <= 42 for pixel in edge_pixels
    ) / len(edge_pixels)
    return (
        _color_distance(background, dominant_color) >= 30
        and background_share >= 0.36
        and garment_edge_share < 0.60
    )


def _product_dominant_color(product: ProductItem) -> tuple[int, int, int] | None:
    cached = getattr(product, "dominant_color", None)
    if isinstance(cached, (list, tuple)) and len(cached) == 3:
        try:
            return tuple(max(0, min(255, int(value))) for value in cached)  # type: ignore[return-value]
        except (TypeError, ValueError):
            pass
    front = next(
        (
            Path(image.path).expanduser().resolve()
            for image in product.images
            if _normalize_image_type(image.image_type) == ImageType.FRONT
            and not is_studio_derivative_path(image.path)
        ),
        None,
    )
    if front is None:
        return None
    try:
        dominant = extract_dominant_color(front)
    except ValueError:
        return None
    product.dominant_color = dominant
    return dominant


def _candidate_sources(
    products: Iterable[ProductItem],
    *,
    include_color: bool = True,
) -> tuple[list[_StudioCandidate], int]:
    product_list = list(products)
    sources: list[_StudioCandidate] = []
    seen: set[str] = set()
    total_images = 0
    for product in product_list:
        dominant_color = _product_dominant_color(product) if include_color else None
        for image in product.images:
            total_images += 1
            source = Path(image.path).expanduser().resolve()
            image_type = _normalize_image_type(image.image_type)
            if (
                not is_studio_eligible(image_type)
                or is_studio_derivative_path(source)
                or any(
                    marker.casefold() in part.casefold()
                    for part in source.parts[:-1]
                    for marker in IGNORED_FOLDER_MARKERS
                )
            ):
                continue
            key = str(source).casefold()
            if key not in seen:
                sources.append(
                    _StudioCandidate(
                        source,
                        image_type,
                        dominant_color,
                        int(getattr(image, "rotation_degrees", 0) or 0),
                        float(getattr(image, "rotation_confidence", 0.0) or 0.0),
                    )
                )
                seen.add(key)
    return sources, total_images


def _resolve_source_root(
    sources: Iterable[Path], source_root: str | Path | None
) -> Path:
    source_list = [path.expanduser().resolve() for path in sources]
    if source_root is not None:
        root = Path(source_root).expanduser().resolve()
    elif source_list:
        root = Path(os.path.commonpath([str(path.parent) for path in source_list]))
    else:
        root = Path.cwd().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"스튜디오 원본 폴더를 찾을 수 없습니다: {root}")
    for source in source_list:
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"스튜디오 이미지가 선택 폴더 밖에 있습니다: {source}"
            ) from exc
    return root


def original_backup_path(
    image_path: str | Path, source_root: str | Path
) -> Path:
    source = Path(image_path).expanduser().resolve()
    root = Path(source_root).expanduser().resolve()
    try:
        relative = source.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"원본 백업 대상이 선택 폴더 밖에 있습니다: {source}") from exc
    backup_root = (root / BACKUP_FOLDER_NAME).resolve()
    backup = (backup_root / relative).resolve()
    try:
        backup.relative_to(backup_root)
    except ValueError as exc:  # pragma: no cover - defensive path traversal guard
        raise ValueError(f"안전하지 않은 원본 백업 경로입니다: {backup}") from exc
    return backup


def studio_metadata_path(
    image_path: str | Path, source_root: str | Path
) -> Path:
    backup = original_backup_path(image_path, source_root)
    return backup.with_name(f".{backup.name}{STUDIO_METADATA_SUFFIX}")


def staged_studio_path(image_path: str | Path, source_root: str | Path) -> Path:
    source = Path(image_path).expanduser().resolve()
    root = Path(source_root).expanduser().resolve()
    try:
        relative = source.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"스튜디오 이미지가 선택 폴더 밖에 있습니다: {source}") from exc
    staging_root = (root / STAGING_FOLDER_NAME).resolve()
    target = (staging_root / relative).with_suffix(".jpg").resolve()
    try:
        target.relative_to(staging_root)
    except ValueError as exc:  # pragma: no cover
        raise ValueError(f"안전하지 않은 스튜디오 임시 경로입니다: {target}") from exc
    return target


def _fresh_staged_image(source: Path, staged: Path) -> bool:
    try:
        return staged.is_file() and staged.stat().st_mtime_ns >= source.stat().st_mtime_ns
    except OSError:
        return False


def _valid_studio_metadata(path: Path) -> bool:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(value, dict):
        return False
    engine = str(value.get("engine") or "")
    if value.get("renderer_version") != STUDIO_RENDERER_VERSION:
        return False
    if engine.startswith("rembg"):
        return value.get("model_sha256") == U2NET_MODEL_SHA256
    return engine.startswith("injected")


def _write_studio_metadata(path: Path, engine: str) -> None:
    value = {
        "schema_version": 1,
        "renderer_version": STUDIO_RENDERER_VERSION,
        "engine": engine,
        "model_sha256": U2NET_MODEL_SHA256 if engine.startswith("rembg") else None,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def studio_render_status(
    products: Iterable[ProductItem], *, source_root: str | Path | None = None,
    stage_only: bool = False,
) -> StudioRenderStatus:
    """Return exact fresh-derivative coverage for export synchronization."""

    candidates, _total_images = _candidate_sources(products, include_color=False)
    sources = [candidate.source for candidate in candidates]
    root = _resolve_source_root(sources, source_root)
    if stage_only:
        missing = tuple(
            str(source)
            for source in sources
            if not _fresh_staged_image(source, staged_studio_path(source, root))
        )
    else:
        missing = tuple(
            str(source)
            for source in sources
            if not (
                source.is_file()
                and original_backup_path(source, root).is_file()
                and _valid_studio_metadata(studio_metadata_path(source, root))
            )
        )
    return StudioRenderStatus(
        total=len(sources),
        completed=len(sources) - len(missing),
        missing_paths=missing,
    )


def _coerce_removed_image(value: Any) -> Image.Image:
    if isinstance(value, Image.Image):
        return value.convert("RGBA")
    if isinstance(value, bytes | bytearray):
        with Image.open(BytesIO(value)) as decoded:
            return decoded.convert("RGBA")
    raise TypeError("배경 제거기가 지원되지 않는 결과 형식을 반환했습니다.")


def _rembg_foreground(source: Image.Image) -> Image.Image:
    try:
        from rembg import remove
    except ImportError as exc:
        raise RuntimeError("rembg 패키지가 설치되지 않았습니다.") from exc

    try:
        removed = remove(
            source,
            session=_rembg_session(),
            alpha_matting=True,
            alpha_matting_foreground_threshold=235,
            alpha_matting_background_threshold=20,
            alpha_matting_erode_size=8,
        )
    except TypeError:
        removed = remove(source, session=_rembg_session())
    return _coerce_removed_image(removed)


@lru_cache(maxsize=1)
def _rembg_session() -> Any:
    """Reuse one ONNX session after selecting the verified offline model."""

    from rembg import new_session

    configure_studio_model()
    return new_session("u2net")


def _corner_background_color(source: Image.Image) -> tuple[int, int, int]:
    rgb = source.convert("RGB")
    patch = max(2, min(rgb.size) // 18)
    width, height = rgb.size
    samples = (
        rgb.crop((0, 0, patch, patch)),
        rgb.crop((width - patch, 0, width, patch)),
        rgb.crop((0, height - patch, patch, height)),
        rgb.crop((width - patch, height - patch, width, height)),
    )
    channels = [[], [], []]
    for sample in samples:
        median = ImageStat.Stat(sample).median
        for index in range(3):
            channels[index].append(int(median[index]))
    return tuple(sorted(values)[len(values) // 2] for values in channels)  # type: ignore[return-value]


def _pillow_foreground_fallback(source: Image.Image) -> Image.Image:
    """Conservative offline fallback; rembg remains the preferred mask engine."""

    rgba = source.convert("RGBA")
    rgb = rgba.convert("RGB")
    backdrop = Image.new("RGB", rgb.size, _corner_background_color(rgb))
    difference = ImageChops.difference(rgb, backdrop)
    red, green, blue = difference.split()
    distance = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    distance = ImageEnhance.Contrast(distance).enhance(1.8)
    mask = distance.point(lambda value: 0 if value < 18 else min(255, (value - 18) * 5))
    mask = mask.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(2.2))
    mask = ImageChops.multiply(mask, rgba.getchannel("A"))
    rgba.putalpha(mask)
    return rgba


def extract_foreground(
    source: Image.Image, *, remover: BackgroundRemover | None = None
) -> tuple[Image.Image, str]:
    if remover is not None:
        return _coerce_removed_image(remover(source.copy())), "injected"
    try:
        return _rembg_foreground(source.copy()), "rembg"
    except Exception as exc:
        global _REMBG_FAILURE_LOGGED
        with _REMBG_FAILURE_LOCK:
            if not _REMBG_FAILURE_LOGGED:
                diagnostics.log_system_error(
                    "core.image_studio.rembg", traceback.format_exc()
                )
                _REMBG_FAILURE_LOGGED = True
        raise RuntimeError(
            "고품질 스튜디오 배경 제거를 실행하지 못했습니다. "
            "Ninety-Nine Seller 1.1.2 이상 설치 파일로 다시 설치해 주세요. "
            f"({type(exc).__name__}: {exc})"
        ) from exc


def studio_runtime_smoke_test() -> None:
    """Run one real offline U2Net inference for installer/release validation."""

    configure_studio_model()
    sample = Image.new("RGB", (96, 128), "white")
    sample.paste((160, 55, 35), (25, 16, 71, 116))
    foreground = _rembg_foreground(sample)
    alpha_min, alpha_max = foreground.getchannel("A").getextrema()
    if foreground.size != sample.size or alpha_min >= alpha_max:
        raise RuntimeError("U2Net 스튜디오 추론 결과의 알파 마스크가 올바르지 않습니다.")


def _protect_dominant_color(
    foreground: Image.Image,
    source: Image.Image,
    dominant_color: tuple[int, int, int],
) -> Image.Image:
    """Restore garment-colored pixels to full alpha after aggressive cutout."""

    rgb = source.convert("RGB")
    reference = Image.new("RGB", rgb.size, dominant_color)
    difference = ImageChops.difference(rgb, reference)
    red, green, blue = difference.split()
    rgb_distance = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    rgb_match = rgb_distance.point(lambda value: 255 if value <= 48 else 0)

    source_h, source_s, source_v = rgb.convert("HSV").split()
    dominant_h, dominant_s, dominant_v = Image.new(
        "RGB", (1, 1), dominant_color
    ).convert("HSV").getpixel((0, 0))
    hue_delta = ImageChops.difference(source_h, Image.new("L", rgb.size, dominant_h))
    hue_delta = hue_delta.point(lambda value: min(value, 256 - value))
    saturation_delta = ImageChops.difference(
        source_s, Image.new("L", rgb.size, dominant_s)
    )
    value_delta = ImageChops.difference(source_v, Image.new("L", rgb.size, dominant_v))
    hsv_match = ImageChops.multiply(
        hue_delta.point(lambda value: 255 if value <= 16 else 0),
        ImageChops.multiply(
            saturation_delta.point(lambda value: 255 if value <= 64 else 0),
            value_delta.point(lambda value: 255 if value <= 88 else 0),
        ),
    )
    protection = ImageChops.lighter(rgb_match, hsv_match).filter(
        ImageFilter.MaxFilter(3)
    )
    protected = foreground.convert("RGBA")
    protected.putalpha(ImageChops.lighter(protected.getchannel("A"), protection))
    return protected


def create_studio_background(
    canvas_size: int = CANVAS_SIZE,
    center_color: str = CENTER_COLOR,
    edge_color: str = EDGE_COLOR,
) -> Image.Image:
    radial = Image.radial_gradient("L").resize(
        (canvas_size, canvas_size), Image.Resampling.BICUBIC
    )
    return ImageOps.colorize(radial, black=center_color, white=edge_color).convert(
        "RGBA"
    )


def _fit_foreground(foreground: Image.Image, canvas_size: int) -> Image.Image:
    alpha = foreground.getchannel("A")
    bounds = alpha.getbbox()
    if bounds is None:
        raise ValueError("의류 전경 마스크가 비어 있습니다.")
    cropped = foreground.crop(bounds)
    max_width = int(canvas_size * 0.82)
    max_height = int(canvas_size * 0.84)
    scale = min(max_width / cropped.width, max_height / cropped.height)
    size = (
        max(1, round(cropped.width * scale)),
        max(1, round(cropped.height * scale)),
    )
    return cropped.resize(size, Image.Resampling.LANCZOS)


def render_studio_image(
    image_path: str | Path,
    output_path: str | Path | None = None,
    *,
    canvas_size: int = CANVAS_SIZE,
    shadow_dilation_px: int = 13,
    shadow_blur_radius: float = 30.0,
    shadow_opacity: float = 0.15,
    shadow_offset: tuple[int, int] = (5, 8),
    jpeg_quality: int = 94,
    force: bool = False,
    remover: BackgroundRemover | None = None,
    protected_color: tuple[int, int, int] | None = None,
    rotation_degrees: int = 0,
    rotation_confidence: float = 0.0,
) -> StudioRenderResult:
    source_path = Path(image_path).expanduser().resolve()
    if is_studio_derivative_path(source_path):
        return StudioRenderResult(
            str(source_path), str(source_path), "derived_skipped", False
        )
    destination = studio_output_path(
        source_path,
        Path(output_path).expanduser().resolve().parent if output_path else None,
    )
    if not source_path.is_file():
        raise FileNotFoundError(f"스튜디오 원본 이미지를 찾을 수 없습니다: {source_path}")

    try:
        with Image.open(source_path) as opened:
            source = ImageOps.exif_transpose(opened).convert("RGBA")
            rotation = int(rotation_degrees or 0) % 360
            if rotation in {90, 180, 270} and float(rotation_confidence or 0.0) >= 0.88:
                source = source.rotate(-rotation, expand=True)
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError(f"지원되지 않거나 손상된 이미지입니다: {source_path.name}") from exc

    foreground, mask_engine = extract_foreground(source, remover=remover)
    if protected_color is not None:
        foreground = _protect_dominant_color(foreground, source, protected_color)
        mask_engine = f"{mask_engine}+color_memory"
    fitted = _fit_foreground(foreground, canvas_size)
    canvas = create_studio_background(canvas_size)
    left = (canvas_size - fitted.width) // 2
    top = max(36, (canvas_size - fitted.height) // 2 - 8)

    garment_alpha = fitted.getchannel("A")
    kernel_size = max(3, int(shadow_dilation_px) * 2 + 1)
    if kernel_size % 2 == 0:
        kernel_size += 1
    shadow_padding = max(
        kernel_size,
        round(float(shadow_blur_radius) * 3),
        abs(int(shadow_offset[0])),
        abs(int(shadow_offset[1])),
    )
    padded_alpha = Image.new(
        "L",
        (
            garment_alpha.width + shadow_padding * 2,
            garment_alpha.height + shadow_padding * 2,
        ),
        0,
    )
    padded_alpha.paste(garment_alpha, (shadow_padding, shadow_padding))
    dilated = padded_alpha.filter(ImageFilter.MaxFilter(kernel_size))
    blurred = dilated.filter(ImageFilter.GaussianBlur(float(shadow_blur_radius)))
    opacity = max(0.0, min(1.0, float(shadow_opacity)))
    shadow_alpha = blurred.point(lambda value: round(value * opacity))
    shadow = Image.new("RGBA", shadow_alpha.size, (0, 0, 0, 0))
    shadow.putalpha(shadow_alpha)
    canvas.alpha_composite(
        shadow,
        (
            left - shadow_padding + int(shadow_offset[0]),
            top - shadow_padding + int(shadow_offset[1]),
        ),
    )
    canvas.alpha_composite(fitted, (left, top))

    destination.parent.mkdir(parents=True, exist_ok=True)
    working = destination.with_name(f".{destination.stem}.part{destination.suffix}")
    try:
        canvas.convert("RGB").save(
            working,
            format="JPEG",
            quality=max(80, min(100, int(jpeg_quality))),
            subsampling=0,
            optimize=True,
        )
        working.replace(destination)
    finally:
        if working.exists():
            working.unlink()
    diagnostics.log_system_event(
        "core.image_studio",
        f"studio_temp_rendered source={source_path.name} output={destination.name} mask={mask_engine}",
    )
    return StudioRenderResult(
        str(source_path), str(destination), mask_engine, True
    )


def render_products_studio_images(
    products: Iterable[ProductItem],
    *,
    source_root: str | Path | None = None,
    progress_callback: Callable[[int], None] | None = None,
    force: bool = False,
    remover: BackgroundRemover | None = None,
    stage_only: bool = False,
    cancel_token: Any = None,
) -> StudioBatchResult:
    product_list = list(products)
    candidates, total_images = _candidate_sources(product_list)
    result = StudioBatchResult()
    result.skipped = total_images - len(candidates)
    total = len(candidates)
    if not total:
        if progress_callback:
            progress_callback(100)
        return result
    root = _resolve_source_root(
        [candidate.source for candidate in candidates], source_root
    )
    if stage_only:
        created_paths: list[Path] = []
        for index, candidate in enumerate(candidates, start=1):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            source = candidate.source
            destination = staged_studio_path(source, root)
            if _fresh_staged_image(source, destination) and not force:
                result.mapping[str(source)] = str(destination)
                result.mask_engines[str(source)] = "cached_stage"
                result.reused += 1
            else:
                try:
                    rendered = render_studio_image(
                        source,
                        output_path=destination,
                        force=True,
                        remover=remover,
                        protected_color=(
                            candidate.dominant_color
                            if candidate.image_type == ImageType.DETAIL
                            else None
                        ),
                        rotation_degrees=candidate.rotation_degrees,
                        rotation_confidence=candidate.rotation_confidence,
                    )
                    rendered_path = Path(rendered.output_path)
                    if rendered_path != destination:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        rendered_path.replace(destination)
                    created_paths.append(destination)
                    result.mapping[str(source)] = str(destination)
                    result.mask_engines[str(source)] = rendered.mask_engine
                    result.rendered += 1
                except Exception as exc:  # noqa: BLE001
                    result.failures.append(
                        {
                            "image_path": str(source),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    diagnostics.log_system_error(
                        "core.image_studio.stage", traceback.format_exc()
                    )
                    break
            if progress_callback:
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                progress_callback(round(index / total * 100))
        if result.failures:
            for created in created_paths:
                if created.is_file():
                    created.unlink()
            result.mapping.clear()
            result.mask_engines.clear()
            result.rendered = 0
        if progress_callback:
            progress_callback(100)
        return result
    pending: list[tuple[Path, Path, Path, str]] = []

    with _STUDIO_SWAP_LOCK:
        for index, candidate in enumerate(candidates, start=1):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            source = candidate.source
            backup = original_backup_path(source, root)
            metadata = studio_metadata_path(source, root)
            if (
                source.is_file()
                and backup.is_file()
                and _valid_studio_metadata(metadata)
                and not force
            ):
                result.mapping[str(source)] = str(source)
                result.backups[str(source)] = str(backup)
                result.mask_engines[str(source)] = "cached_swap"
                result.reused += 1
            else:
                render_source = backup if backup.is_file() else source
                try:
                    rendered = render_studio_image(
                        render_source,
                        output_path=studio_output_path(source),
                        force=True,
                        remover=remover,
                        protected_color=(
                            candidate.dominant_color
                            if candidate.image_type == ImageType.DETAIL
                            else None
                        ),
                        rotation_degrees=candidate.rotation_degrees,
                        rotation_confidence=candidate.rotation_confidence,
                    )
                except Exception as exc:  # noqa: BLE001 - isolate one corrupt photo
                    result.failures.append(
                        {
                            "image_path": str(source),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    diagnostics.log_system_error(
                        "core.image_studio", traceback.format_exc()
                    )
                else:
                    pending.append(
                        (
                            source,
                            Path(rendered.output_path),
                            backup,
                            rendered.mask_engine,
                        )
                    )
            if progress_callback:
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                progress_callback(round(index / total * 80))

        if result.failures:
            for _source, temporary, _backup, _engine in pending:
                if temporary.is_file():
                    temporary.unlink()
            if progress_callback:
                progress_callback(100)
            return result

        committed: list[tuple[Path, Path, Path | None, Path]] = []
        try:
            for index, (source, temporary, backup, engine) in enumerate(
                pending, start=1
            ):
                backup.parent.mkdir(parents=True, exist_ok=True)
                rollback: Path | None = None
                if backup.is_file():
                    rollback = source.with_name(
                        f"{source.stem}_studio_rollback_tmp{source.suffix}"
                    )
                    if rollback.exists():
                        rollback.unlink()
                    source.replace(rollback)
                else:
                    source.replace(backup)
                try:
                    temporary.replace(source)
                except Exception:
                    if rollback is not None and rollback.is_file():
                        rollback.replace(source)
                    elif backup.is_file():
                        backup.replace(source)
                    raise
                metadata = studio_metadata_path(source, root)
                committed.append((source, backup, rollback, metadata))
                _write_studio_metadata(metadata, engine)
                result.mapping[str(source)] = str(source)
                result.backups[str(source)] = str(backup)
                result.mask_engines[str(source)] = engine
                result.rendered += 1
                diagnostics.log_system_event(
                    "core.image_studio",
                    f"studio_atomic_swap source={source.name} backup={backup}",
                )
                if progress_callback:
                    progress_callback(80 + round(index / max(1, len(pending)) * 20))
        except Exception as exc:  # noqa: BLE001 - rollback the complete swap set
            diagnostics.log_system_error("core.image_studio.swap", traceback.format_exc())
            result.failures.append(
                {"image_path": str(source), "error": f"{type(exc).__name__}: {exc}"}
            )
            for committed_source, committed_backup, rollback, metadata in reversed(committed):
                if metadata.is_file():
                    metadata.unlink()
                if committed_source.is_file():
                    committed_source.unlink()
                if rollback is not None and rollback.is_file():
                    rollback.replace(committed_source)
                elif committed_backup.is_file():
                    committed_backup.replace(committed_source)
            result.mapping.clear()
            result.backups.clear()
            result.mask_engines.clear()
            result.rendered = 0
        finally:
            for _source, temporary, _backup, _engine in pending:
                if temporary.is_file():
                    temporary.unlink()
            for _source, _backup, rollback, _metadata in committed:
                if rollback is not None and rollback.is_file():
                    rollback.unlink()
            if progress_callback:
                progress_callback(100)
    return result


__all__ = [
    "BACKUP_FOLDER_NAME",
    "CANVAS_SIZE",
    "DERIVED_IMAGE_SUFFIXES",
    "ELIGIBLE_IMAGE_TYPES",
    "REVIEW_FOLDER_NAME",
    "STAGING_FOLDER_NAME",
    "StudioBatchResult",
    "StudioRenderStatus",
    "StudioRenderResult",
    "U2NET_MODEL_SHA256",
    "configure_studio_model",
    "create_studio_background",
    "detail_has_wall_background",
    "extract_dominant_color",
    "extract_foreground",
    "is_studio_eligible",
    "is_studio_derivative_path",
    "original_backup_path",
    "preferred_studio_path",
    "render_products_studio_images",
    "render_studio_image",
    "studio_output_path",
    "studio_metadata_path",
    "studio_render_status",
    "staged_studio_path",
    "studio_runtime_smoke_test",
]
