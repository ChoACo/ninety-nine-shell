from __future__ import annotations

import re
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from core.knowledge_base import KnowledgeBase
from core.diagnostics import diagnostics
from core.models import SHOT_TYPE_PRIORITY, ImageType, ProductImage, ProductItem
from core.vision_classifier import (
    ShotClassification,
    ShotType,
    VisionClassifierConfig,
    VisionShotClassifier,
)

SUPPORTED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
}
DERIVED_IMAGE_SUFFIXES = (
    "_studio.jpg",
    "_studio.png",
    "_studio_tmp.jpg",
    "_clean.jpg",
)
IGNORED_FOLDER_MARKERS = (
    "원본사진",
    "확인요망",
    "확인 요망 상품",
    ".ninety-nine-studio",
)
FORCED_TIME_GAP_SECONDS = 180.0
FRONT_BURST_MAX_SECONDS = 5.0
MIN_PRODUCT_IMAGES = 3
SEQUENCE_PRIORITY = SHOT_TYPE_PRIORITY

_FILENAME_TIMESTAMP = re.compile(
    r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?!\d)"
)


@dataclass(frozen=True, slots=True)
class CaptureTime:
    value: datetime
    source: str


@dataclass(slots=True)
class GroupingSession:
    """AI classifications, editable cuts and the products derived from them."""

    folder: str
    classifications: list[ShotClassification]
    cut_after_indices: set[int] = field(default_factory=set)
    boundary_sources: dict[int, str] = field(default_factory=dict)
    products: list[ProductItem] = field(default_factory=list)

    @property
    def image_paths(self) -> list[str]:
        return [classification.image_path for classification in self.classifications]

    @property
    def image_hashes(self) -> list[str]:
        return [classification.image_hash for classification in self.classifications]

    @property
    def shot_types(self) -> list[str]:
        return [classification.shot_type.value for classification in self.classifications]


def discover_images(folder: str | Path) -> list[Path]:
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"사진 폴더를 찾을 수 없습니다: {root}")
    return [
        path
        for path in root.rglob("*")
        if (
            path.is_file()
            and path.suffix.casefold() in SUPPORTED_IMAGE_EXTENSIONS
            and not _is_ignored_scan_path(path, root)
        )
    ]


def _is_ignored_scan_path(path: Path, root: Path) -> bool:
    name = path.name.casefold()
    if any(name.endswith(suffix) for suffix in DERIVED_IMAGE_SUFFIXES):
        return True
    try:
        relative_directories = path.resolve().relative_to(root).parts[:-1]
    except ValueError:
        return True
    return any(
        marker.casefold() in directory.casefold()
        for directory in relative_directories
        for marker in IGNORED_FOLDER_MARKERS
    )


def _parse_filename_timestamp(path: Path) -> datetime | None:
    match = _FILENAME_TIMESTAMP.search(path.stem)
    if match is None:
        return None
    try:
        value = datetime.strptime(
            f"{match.group('date')}{match.group('time')}", "%Y%m%d%H%M%S"
        )
    except ValueError:
        return None
    return value.replace(tzinfo=timezone.utc)


def _parse_exif_timestamp(path: Path) -> datetime | None:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            for tag_id in (36867, 36868, 306):
                raw_value = exif.get(tag_id)
                if not raw_value:
                    continue
                value = str(raw_value).strip().replace("\x00", "")
                try:
                    parsed = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
                except ValueError:
                    continue
                return parsed.replace(tzinfo=timezone.utc)
    except (OSError, UnidentifiedImageError):
        return None
    return None


def extract_capture_time(image_path: str | Path) -> CaptureTime:
    path = Path(image_path)
    filename_time = _parse_filename_timestamp(path)
    if filename_time is not None:
        return CaptureTime(filename_time, "filename")
    exif_time = _parse_exif_timestamp(path)
    if exif_time is not None:
        return CaptureTime(exif_time, "exif")
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        modified = datetime.min.replace(tzinfo=timezone.utc)
    return CaptureTime(modified, "file_mtime")


def natural_filename_key(path: str | Path) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", Path(path).name)
        if part
    )


def chronological_sort_key(
    path: str | Path,
) -> tuple[int, datetime, tuple[tuple[int, int | str], ...], str]:
    candidate = Path(path)
    captured_at = _parse_filename_timestamp(candidate) or _parse_exif_timestamp(
        candidate
    )
    return (
        0 if captured_at is not None else 1,
        captured_at or datetime.max.replace(tzinfo=timezone.utc),
        natural_filename_key(candidate),
        str(candidate.resolve()).casefold(),
    )


def sort_images_chronologically(paths: Iterable[str | Path]) -> list[Path]:
    """Restore source order only; elapsed time never affects product boundaries."""

    return sorted((Path(path) for path in paths), key=chronological_sort_key)


def _reliable_delta_seconds(
    previous_path: str | Path,
    current_path: str | Path,
) -> float | None:
    previous = extract_capture_time(previous_path)
    current = extract_capture_time(current_path)
    if previous.source not in {"filename", "exif"} or current.source not in {
        "filename",
        "exif",
    }:
        return None
    return max(0.0, (current.value - previous.value).total_seconds())


def infer_ai_cut_indices(
    classifications: Sequence[ShotClassification],
    learned_decisions: dict[int, bool] | None = None,
) -> tuple[set[int], dict[int, str]]:
    """Infer visual-cycle boundaries without using elapsed capture time.

    A FRONT always starts a product. Consecutive TAG/CARE_LABEL tail shots stay
    together, and the first body shot after that tail starts the next visual
    cycle. Learned user Cut/Merge decisions remain the highest-priority override.
    """

    decisions = learned_decisions or {}
    cuts: set[int] = set()
    sources: dict[int, str] = {}
    for index in range(1, len(classifications)):
        boundary_index = index - 1
        delta_seconds = _reliable_delta_seconds(
            classifications[index - 1].image_path,
            classifications[index].image_path,
        )
        if delta_seconds is not None and delta_seconds >= FORCED_TIME_GAP_SECONDS:
            cuts.add(boundary_index)
            sources[boundary_index] = "time_gap_split"
            continue
        if boundary_index in decisions:
            if decisions[boundary_index]:
                cuts.add(boundary_index)
                sources[boundary_index] = "learned_boundary"
            else:
                sources[boundary_index] = "learned_merge"
            continue
        current_type = classifications[index].shot_type
        previous_type = classifications[index - 1].shot_type
        is_front_burst = (
            previous_type == ShotType.FRONT
            and current_type == ShotType.FRONT
            and delta_seconds is not None
            and delta_seconds <= FRONT_BURST_MAX_SECONDS
        )
        tag_types = {ShotType.TAG, ShotType.CARE_LABEL}
        starts_after_tag_tail = previous_type in tag_types and current_type not in tag_types
        if (current_type == ShotType.FRONT and not is_front_burst) or starts_after_tag_tail:
            cuts.add(boundary_index)
            if starts_after_tag_tail:
                sources[boundary_index] = (
                    "ai_tag_to_front"
                    if current_type == ShotType.FRONT
                    else "ai_tag_to_body"
                )
            else:
                sources[boundary_index] = "ai_front_start"
    return cuts, sources


def balance_small_groups(
    classifications: Sequence[ShotClassification],
    cut_after_indices: Iterable[int],
    boundary_sources: dict[int, str] | None = None,
) -> tuple[set[int], dict[int, str]]:
    """Absorb 1-2 shot fragments without crossing a forced 180-second boundary."""

    cuts = {
        int(index)
        for index in cut_after_indices
        if 0 <= int(index) < len(classifications) - 1
    }
    sources = dict(boundary_sources or {})

    def ranges() -> list[tuple[int, int]]:
        starts = [0, *(index + 1 for index in sorted(cuts))]
        ends = [*sorted(cuts), len(classifications) - 1]
        return list(zip(starts, ends, strict=True)) if classifications else []

    while True:
        groups = ranges()
        fragment_index = next(
            (
                index
                for index, (start, end) in enumerate(groups)
                if end - start + 1 < MIN_PRODUCT_IMAGES
            ),
            None,
        )
        if fragment_index is None or len(groups) <= 1:
            break
        start, end = groups[fragment_index]
        fragment_types = {
            item.shot_type for item in classifications[start : end + 1]
        }
        candidates: list[tuple[float, int]] = []
        if fragment_index > 0:
            boundary = start - 1
            if sources.get(boundary) not in {"time_gap_split", "learned_boundary"}:
                gap = _reliable_delta_seconds(
                    classifications[boundary].image_path,
                    classifications[start].image_path,
                )
                score = gap if gap is not None else 60.0
                if fragment_types <= {ShotType.TAG, ShotType.CARE_LABEL}:
                    score -= 100.0
                if (
                    classifications[boundary].shot_type
                    in {ShotType.TAG, ShotType.CARE_LABEL}
                    and classifications[start].shot_type == ShotType.FRONT
                ):
                    score += 100.0
                candidates.append((score, boundary))
        if fragment_index < len(groups) - 1:
            boundary = end
            if sources.get(boundary) not in {"time_gap_split", "learned_boundary"}:
                gap = _reliable_delta_seconds(
                    classifications[end].image_path,
                    classifications[end + 1].image_path,
                )
                score = gap if gap is not None else 60.0
                if classifications[start].shot_type == ShotType.FRONT:
                    score -= 10.0
                if (
                    classifications[end].shot_type
                    in {ShotType.TAG, ShotType.CARE_LABEL}
                    and classifications[end + 1].shot_type == ShotType.FRONT
                ):
                    score += 100.0
                candidates.append((score, boundary))
        if not candidates:
            break
        _score, removed_boundary = min(candidates, key=lambda item: item[0])
        cuts.discard(removed_boundary)
        sources.pop(removed_boundary, None)
    return cuts, sources


def _product_image(
    classification: ShotClassification,
) -> ProductImage:
    capture = extract_capture_time(classification.image_path)
    image_type = {
        ShotType.FRONT: ImageType.FRONT,
        ShotType.BACK: ImageType.BACK,
        ShotType.UPPER: ImageType.UPPER,
        ShotType.DETAIL: ImageType.DETAIL,
        ShotType.DEFECT: ImageType.DEFECT,
        ShotType.TAG: ImageType.TAG,
        ShotType.CARE_LABEL: ImageType.CARE_LABEL,
        ShotType.ETC: ImageType.ETC,
    }[classification.shot_type]
    return ProductImage(
        path=classification.image_path,
        image_type=image_type,
        captured_at=capture.value,
        timestamp_source=capture.source,
        label_confidence=(
            classification.confidence
            if classification.shot_type in {ShotType.TAG, ShotType.CARE_LABEL}
            else 0.0
        ),
        rotation_degrees=classification.rotation_degrees,
        rotation_confidence=classification.rotation_confidence,
    )


def products_from_cuts(
    classifications: Sequence[ShotClassification],
    cut_after_indices: Iterable[int],
    *,
    boundary_sources: dict[int, str] | None = None,
) -> list[ProductItem]:
    cuts = {
        int(index)
        for index in cut_after_indices
        if 0 <= int(index) < len(classifications) - 1
    }
    sources = boundary_sources or {}
    segments: list[tuple[int, list[ShotClassification]]] = []
    start = 0
    for index in range(len(classifications) - 1):
        if index in cuts:
            segments.append((start, list(classifications[start : index + 1])))
            start = index + 1
    if classifications:
        segments.append((start, list(classifications[start:])))

    products: list[ProductItem] = []
    for segment_start, segment in segments:
        # Classification must never reorder a shooting sequence by role.
        images = [_product_image(classification) for classification in segment]
        front = next((image for image in images if image.image_type == ImageType.FRONT), None)
        if front is not None:
            images = [front, *(image for image in images if image is not front)]
        product = ProductItem(image_paths=[])
        product.set_images(images)
        product.representative_image = next(
            (
                image.path
                for image in images
                if image.image_type == ImageType.FRONT
            ),
            images[0].path if images else "",
        )
        preceding_boundary = segment_start - 1
        source = (
            "session_start"
            if segment_start == 0
            else sources.get(preceding_boundary, "user_timeline_cut")
        )
        product.analysis_source = f"AI 샷 그룹핑: {source}"
        products.append(product)
    return products


def repair_product_photo_roles(products: Sequence[ProductItem], classifications: Sequence[ShotClassification]) -> None:
    """Apply successful classification without changing product fields or membership."""
    by_path = {item.image_path: item for item in classifications}
    if any(item.source.startswith("filename_fallback") for item in classifications):
        raise ValueError("분류 실패 결과로 기존 사진을 변경할 수 없습니다.")
    for product in products:
        records = {image.path: image for image in product.images}
        for path, image in records.items():
            result = by_path.get(path)
            if result is not None:
                image.image_type = ImageType(result.shot_type.value)
                image.rotation_degrees = result.rotation_degrees
                image.rotation_confidence = result.rotation_confidence
        ordered = [records[str(path)] for path in sort_images_chronologically(records)]
        front = next((image for image in ordered if image.image_type == ImageType.FRONT), None)
        if front is not None:
            ordered = [front, *(image for image in ordered if image is not front)]
        product.set_images(ordered)
        product.representative_image = front.path if front is not None else (ordered[0].path if ordered else "")


def build_grouping_session(
    folder: str | Path,
    *,
    knowledge_base: KnowledgeBase | None = None,
    classifier: VisionShotClassifier | None = None,
    classifier_config: VisionClassifierConfig | None = None,
    progress_callback: Callable[[int], None] | None = None,
    cancel_token: object | None = None,
) -> GroupingSession:
    root = Path(folder).expanduser().resolve()
    paths = sort_images_chronologically(discover_images(root))
    if not paths:
        return GroupingSession(str(root), [])
    knowledge = knowledge_base or KnowledgeBase()
    shot_classifier = classifier or VisionShotClassifier(
        knowledge, classifier_config or VisionClassifierConfig.from_environment()
    )
    try:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        classifier_kwargs: dict[str, object] = {
            "progress_callback": (
                (lambda value: progress_callback(5 + int(value * 0.75)))
                if progress_callback
                else None
            )
        }
        if cancel_token is not None:
            classifier_kwargs["cancel_token"] = cancel_token
        classifications = shot_classifier.classify_paths(paths, **classifier_kwargs)
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        learned = knowledge.get_learned_boundary_decisions(
            (item.image_hash for item in classifications),
            (item.shot_type.value for item in classifications),
        )
        cuts, sources = infer_ai_cut_indices(classifications, learned)
        cuts, sources = balance_small_groups(classifications, cuts, sources)
        for index, classification in enumerate(classifications):
            previous_boundary = index - 1
            reason = (
                "session_start"
                if index == 0
                else sources.get(previous_boundary, "same_product_sequence")
            )
            diagnostics.log_grouping(
                classification.image_path,
                classification.shot_type.value,
                reason,
            )
        products = products_from_cuts(
            classifications, cuts, boundary_sources=sources
        )
    except Exception:  # noqa: BLE001 - preserve full grouping traceback
        diagnostics.log_system_error("core.grouping", traceback.format_exc())
        raise
    if progress_callback:
        progress_callback(100)
    return GroupingSession(
        folder=str(root),
        classifications=list(classifications),
        cut_after_indices=cuts,
        boundary_sources=sources,
        products=products,
    )


def confirm_grouping_boundaries(
    session: GroupingSession,
    cut_after_indices: Iterable[int],
    knowledge_base: KnowledgeBase,
) -> GroupingSession:
    cuts = {
        int(index)
        for index in cut_after_indices
        if 0 <= int(index) < len(session.classifications) - 1
    }
    knowledge_base.learn_boundary_feedback(
        session.image_hashes,
        session.shot_types,
        cuts,
        image_paths=session.image_paths,
    )
    sources = {
        index: "user_timeline_cut"
        for index in cuts
    }
    for index, classification in enumerate(session.classifications):
        previous_boundary = index - 1
        diagnostics.log_grouping(
            classification.image_path,
            classification.shot_type.value,
            (
                "session_start"
                if index == 0
                else sources.get(previous_boundary, "user_timeline_merge")
            ),
        )
    products = products_from_cuts(
        session.classifications,
        cuts,
        boundary_sources=sources,
    )
    return GroupingSession(
        folder=session.folder,
        classifications=list(session.classifications),
        cut_after_indices=cuts,
        boundary_sources=sources,
        products=products,
    )


def group_images(
    folder: str | Path,
    *,
    progress_callback: Callable[[int], None] | None = None,
    knowledge_base: KnowledgeBase | None = None,
    classifier: VisionShotClassifier | None = None,
    classifier_config: VisionClassifierConfig | None = None,
    cancel_token: object | None = None,
) -> list[ProductItem]:
    return build_grouping_session(
        folder,
        knowledge_base=knowledge_base,
        classifier=classifier,
        classifier_config=classifier_config,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
    ).products


def normalize_product_roles(product: ProductItem) -> None:
    images = product.images
    if not images:
        return
    if product.representative_image not in product.image_paths:
        product.representative_image = next(
            (
                image.path
                for image in images
                if image.image_type == ImageType.FRONT
            ),
            images[0].path,
        )


def move_image_between_products(
    source: ProductItem,
    target: ProductItem,
    image_path: str,
    target_index: int | None = None,
) -> None:
    if source.product_id == target.product_id:
        reorder_image(
            source, image_path, target_index if target_index is not None else -1
        )
        return
    if len(source.images) <= 1:
        raise ValueError("원본 상품 그룹에는 사진을 한 장 이상 남겨야 합니다.")
    image = source.remove_image(image_path)
    target.add_image(image, target_index)
    normalize_product_roles(source)
    normalize_product_roles(target)


def reorder_image(product: ProductItem, image_path: str, target_index: int) -> None:
    normalized = str(Path(image_path).resolve())
    images = product.images
    selected = next((image for image in images if image.path == normalized), None)
    if selected is None:
        raise KeyError(f"그룹에 없는 이미지입니다: {image_path}")
    images.remove(selected)
    index = len(images) if target_index < 0 else max(0, min(target_index, len(images)))
    images.insert(index, selected)
    product.set_images(images)
    normalize_product_roles(product)


def merge_products(target: ProductItem, sources: Iterable[ProductItem]) -> ProductItem:
    merged = target.images
    known_paths = {image.path for image in merged}
    for source in sources:
        if source.product_id == target.product_id:
            continue
        for image in source.images:
            if image.path not in known_paths:
                merged.append(image)
                known_paths.add(image.path)
    target.set_images(merged)
    normalize_product_roles(target)
    return target


def split_product(product: ProductItem, image_paths: Iterable[str]) -> ProductItem:
    selected_paths = {str(Path(path).resolve()) for path in image_paths}
    selected = [image for image in product.images if image.path in selected_paths]
    if not selected:
        raise ValueError("분할할 사진이 선택되지 않았습니다.")
    if len(selected) >= len(product.images):
        raise ValueError("원본 상품 그룹에는 사진을 한 장 이상 남겨야 합니다.")
    product.set_images(
        [image for image in product.images if image.path not in selected_paths]
    )
    created = ProductItem(image_paths=[])
    created.set_images(selected)
    normalize_product_roles(product)
    normalize_product_roles(created)
    return created


__all__ = [
    "CaptureTime",
    "DERIVED_IMAGE_SUFFIXES",
    "GroupingSession",
    "IGNORED_FOLDER_MARKERS",
    "ImageType",
    "ProductImage",
    "ProductItem",
    "ShotClassification",
    "ShotType",
    "build_grouping_session",
    "balance_small_groups",
    "chronological_sort_key",
    "confirm_grouping_boundaries",
    "discover_images",
    "extract_capture_time",
    "group_images",
    "infer_ai_cut_indices",
    "merge_products",
    "move_image_between_products",
    "natural_filename_key",
    "normalize_product_roles",
    "products_from_cuts",
    "reorder_image",
    "sort_images_chronologically",
    "split_product",
]
