from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from enum import StrEnum
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageOps, UnidentifiedImageError

from core.diagnostics import diagnostics
from core.knowledge_base import KnowledgeBase
from core.models import STANDARD_SHOT_TYPES, normalize_shot_type

OPENROUTER_CHAT_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
SHOT_TAXONOMY_VERSION = "capture-order-defect-evidence-v6"
ROTATION_CONFIDENCE_THRESHOLD = 0.88


class VisionClassifierError(RuntimeError):
    pass


class ShotType(StrEnum):
    FRONT = "FRONT"
    BACK = "BACK"
    UPPER = "UPPER"
    DETAIL = "DETAIL"
    DEFECT = "DEFECT"
    TAG = "TAG"
    CARE_LABEL = "CARE_LABEL"
    ETC = "ETC"


@dataclass(frozen=True, slots=True)
class ShotClassification:
    image_path: str
    shot_type: ShotType
    confidence: float
    image_hash: str
    source: str
    model: str
    rotation_degrees: int = 0
    rotation_confidence: float = 0.0


@dataclass(frozen=True, slots=True)
class VisionClassifierConfig:
    api_key: str = field(default="", repr=False, compare=False)
    model: str = "google/gemini-2.5-flash-lite"
    fallback_model: str = "openai/gpt-4o-mini"
    batch_size: int = 6
    max_parallel_batches: int = 3
    timeout_seconds: float = 45.0
    max_retries: int = 2
    thumbnail_size: int = 512
    jpeg_quality: int = 78

    @classmethod
    def from_environment(cls, *, model: str = "") -> VisionClassifierConfig:
        return cls(
            api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
            model=(
                model.strip()
                or os.getenv(
                    "OPENROUTER_SHOT_MODEL", "google/gemini-2.5-flash-lite"
                ).strip()
            ),
            fallback_model=os.getenv(
                "OPENROUTER_SHOT_FALLBACK_MODEL", "openai/gpt-4o-mini"
            ).strip(),
        )


@dataclass(frozen=True, slots=True)
class _PreparedImage:
    path: str
    data: bytes
    image_hash: str
    file_size: int
    file_mtime_ns: int

    @property
    def data_url(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"


Transport = Callable[
    [str, Mapping[str, str], Mapping[str, Any], float], Mapping[str, Any]
]


def _post_json(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout: float,
) -> Mapping[str, Any]:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **dict(headers)},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        decoded = json.loads(response.read().decode("utf-8"))
    if not isinstance(decoded, Mapping):
        raise VisionClassifierError("OpenRouter 응답이 JSON 객체가 아닙니다.")
    return decoded


def _prepare_thumbnail(path: Path, config: VisionClassifierConfig) -> _PreparedImage:
    try:
        stat = path.stat()
        with Image.open(path) as source:
            source.draft("RGB", (config.thumbnail_size, config.thumbnail_size))
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail(
                (config.thumbnail_size, config.thumbnail_size),
                Image.Resampling.LANCZOS,
            )
            canvas = Image.new(
                "RGB", (config.thumbnail_size, config.thumbnail_size), "#d4d4d4"
            )
            left = (config.thumbnail_size - image.width) // 2
            top = (config.thumbnail_size - image.height) // 2
            canvas.paste(image, (left, top))
            output = BytesIO()
            canvas.save(
                output,
                format="JPEG",
                quality=max(45, min(85, config.jpeg_quality)),
                optimize=True,
            )
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise VisionClassifierError(
            f"샷 분류용 이미지를 읽을 수 없습니다: {path.name}"
        ) from exc
    data = output.getvalue()
    return _PreparedImage(
        path=str(path.resolve()),
        data=data,
        image_hash=hashlib.sha256(data).hexdigest(),
        file_size=stat.st_size,
        file_mtime_ns=stat.st_mtime_ns,
    )


def _fallback_from_filename(path: str) -> ShotType:
    name = Path(path).stem.casefold()
    if re.search(r"(?:care|wash|laundry|케어|세탁|혼용|내부택)", name):
        return ShotType.CARE_LABEL
    if re.search(r"(?:tag|label|neck|택|라벨|목택|브랜드택)", name):
        return ShotType.TAG
    if re.search(r"(?:front|정면|앞면)", name):
        return ShotType.FRONT
    if re.search(r"(?:back|rear|후면|뒷면|등판)", name):
        return ShotType.BACK
    if re.search(r"(?:upper|neckline|상반신|넥라인)", name):
        return ShotType.UPPER
    if re.search(r"(?:defect|flaw|damage|stain|하자|오염|이염|보풀)", name):
        return ShotType.DEFECT
    if re.search(r"(?:detail|closeup|logo|디테일|접사|로고|원단)", name):
        return ShotType.DETAIL
    return ShotType.ETC


def _safe_shot_type(value: object) -> ShotType:
    normalized = normalize_shot_type(value)
    return ShotType.ETC if normalized == "UNKNOWN" else ShotType(normalized)


def _error_image_hash(path: Path) -> str:
    try:
        stat = path.stat()
        identity = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    except OSError:
        identity = str(path.resolve())
    return hashlib.sha256(identity.encode("utf-8", errors="replace")).hexdigest()


class VisionShotClassifier:
    """Batch OpenRouter classifier with a persistent SQLite cache."""

    def __init__(
        self,
        knowledge_base: KnowledgeBase,
        config: VisionClassifierConfig | None = None,
        *,
        transport: Transport | None = None,
    ) -> None:
        self.knowledge_base = knowledge_base
        self.config = config or VisionClassifierConfig.from_environment()
        self._transport = transport or _post_json

    @staticmethod
    def _cache_is_reusable(cached: Mapping[str, Any]) -> bool:
        model = str(cached.get("model") or "")
        if model == "manual-hotkey":
            return True
        try:
            confident = float(cached.get("confidence") or 0) >= 0.85
        except (TypeError, ValueError):
            return False
        if not confident:
            return False
        if SHOT_TAXONOMY_VERSION in model:
            return True
        # Keep reliable existing work. Only ambiguous/old defect decisions need
        # the new rubric; a release must not bill for every unchanged photo.
        return ("lookbook-eight-types-orientation-v5" in model
                and cached.get("shot_type") in {"FRONT", "BACK", "UPPER", "DETAIL", "TAG", "CARE_LABEL"})

    def _cached_by_stat(self, path: Path) -> ShotClassification | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        cached = self.knowledge_base.get_cached_image_classification(
            path,
            file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns,
        )
        if cached is None:
            return None
        if not self._cache_is_reusable(cached):
            return None
        return ShotClassification(
            image_path=str(path.resolve()),
            shot_type=_safe_shot_type(cached["shot_type"]),
            confidence=float(cached["confidence"]),
            image_hash=str(cached["image_hash"]),
            source="local_image_cache",
            model=str(cached["model"]),
            rotation_degrees=int(cached.get("rotation_degrees") or 0),
            rotation_confidence=float(cached.get("rotation_confidence") or 0.0),
        )

    def _request(self, payload: Mapping[str, Any], *, model_override: str = "") -> Mapping[str, Any]:
        models = [model_override or self.config.model]
        if self.config.fallback_model and self.config.fallback_model not in models:
            models.append(self.config.fallback_model)
        request_payload = dict(payload)
        if len(models) == 1:
            request_payload["model"] = models[0]
        else:
            request_payload["models"] = models
        headers = {"Authorization": f"Bearer {self.config.api_key.strip()}"}
        for attempt in range(max(0, self.config.max_retries) + 1):
            try:
                return self._transport(
                    OPENROUTER_CHAT_ENDPOINT,
                    headers,
                    request_payload,
                    self.config.timeout_seconds,
                )
            except HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt >= self.config.max_retries:
                    raise VisionClassifierError(
                        f"OpenRouter HTTP 오류: {exc.code}"
                    ) from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt >= self.config.max_retries:
                    raise VisionClassifierError(
                        "OpenRouter 샷 분류 요청에 실패했습니다."
                    ) from exc
            time.sleep(0.35 * (2**attempt))
        raise VisionClassifierError("OpenRouter 샷 분류 요청에 실패했습니다.")

    @staticmethod
    def _response_text(response: Mapping[str, Any]) -> str:
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionClassifierError(
                "OpenRouter 응답에서 분류 결과를 찾지 못했습니다."
            ) from exc
        if isinstance(content, str):
            return content
        if isinstance(content, Sequence):
            return "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, Mapping)
            )
        raise VisionClassifierError("OpenRouter 분류 결과가 텍스트가 아닙니다.")

    def _classify_remote_batch(
        self,
        batch: Sequence[_PreparedImage],
        *,
        retry_missing: bool = True,
        model_override: str = "",
        verify_defects: bool = True,
    ) -> list[ShotClassification]:
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"입력은 정확히 {len(batch)}장입니다. results에 정확히 {len(batch)}개만 반환하고 각 index는 한 번씩 사용하세요. "
                    "각 이미지를 독립적으로 다음 8가지 중 정확히 하나로 분류하세요. "
                    "FRONT=상품 전체의 정면(상의/하의/드레스/가방/모자 모두 포함), BACK=상품 전체의 후면, "
                    "UPPER=상반신 또는 넥라인 중심, DETAIL=로고/원단/시그니처 접사, "
                    "DEFECT=구멍/찢김/명확한 얼룩/부품 파손이 실제로 보이는 사진만. "
                    "주름, 자연스러운 접힘, 그림자, 반사, 워싱, 원단결, 봉제선, 디자인 프린트는 하자가 아닙니다. "
                    "손상이 의심되지만 확실하지 않으면 DETAIL로 분류하세요. "
                    "DEFECT는 defect_kind와 손상 위치 및 관찰 근거 defect_evidence를 반드시 기입하고, "
                    "다른 유형은 defect_kind=NONE, defect_evidence는 빈 문자열로 반환하세요. "
                    "TAG=브랜드 로고/목택만 크게 찍은 사진(목 안쪽 인쇄 로고 포함), CARE_LABEL=세탁/혼용률 안내 라벨, "
                    "ETC=상품과 관계없는 사진입니다. 상품 전체가 보이면 정면/후면을 판단하며 ETC로 미루지 마세요. "
                    "로고, 자수, 와펜, 문구, 라벨, 봉제선만 크게 보이면 상품 전신이 "
                    "아니므로 FRONT/BACK으로 분류하지 마세요. 또한 EXIF 정방향 적용 후에도 "
                    "사진이 확실히 옆이나 거꾸로 누워 있을 때만 사람이 똑바로 보는 데 필요한 "
                    "시계방향 회전값을 90/180/270 중 하나로 반환하고, 애매하면 반드시 0과 낮은 "
                    "confidence를 반환하세요. 반드시 입력 index를 그대로 반환하세요."
                ),
            }
        ]
        for index, prepared in enumerate(batch):
            content.append({"type": "text", "text": f"image_index={index}"})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": prepared.data_url, "detail": "low"},
                }
            )
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "results": {
                    "type": "array",
                    "minItems": len(batch),
                    "maxItems": len(batch),
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "index": {"type": "integer", "minimum": 0, "maximum": len(batch) - 1},
                            "shot_type": {
                                "type": "string",
                                "enum": list(STANDARD_SHOT_TYPES),
                            },
                            "confidence": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": 1,
                            },
                            "defect_kind": {"type": "string", "enum": ["NONE", "HOLE", "TEAR", "STAIN", "BROKEN_PART"]},
                            "defect_evidence": {"type": "string", "maxLength": 120},
                            "rotation_degrees": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 270,
                            },
                            "rotation_confidence": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": 1,
                            },
                        },
                        "required": [
                            "index",
                            "shot_type",
                            "confidence",
                            "rotation_degrees",
                            "rotation_confidence",
                            "defect_kind",
                            "defect_evidence",
                        ],
                    },
                }
            },
            "required": ["results"],
        }
        content[0]["text"] += (
            '\nReturn compact JSON on one line, without indentation or whitespace padding. '
            'Example shape: {"results":[{"index":0,"shot_type":"FRONT","confidence":0.95,'
            '"defect_kind":"NONE","defect_evidence":"","rotation_degrees":0,"rotation_confidence":0.0}]}'
        )
        payload = {
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "max_tokens": max(1024, len(batch) * 240),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "clothing_shot_classification",
                    "strict": True,
                    "schema": schema,
                },
            },
            "provider": {"sort": "price", "require_parameters": True},
        }
        started = time.monotonic()
        response = self._request(payload, model_override=model_override)
        diagnostics.log_vision_call("photo-classification", len(batch), response.get("model", model_override or self.config.model), response, time.monotonic() - started)
        response_model = str(response.get("model") or self.config.model)
        cache_model = f"{response_model}#{SHOT_TAXONOMY_VERSION}"
        raw_text = self._response_text(response).strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text)
        try:
            decoded = json.loads(raw_text)
            raw_results = decoded["results"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise VisionClassifierError(
                "OpenRouter 샷 분류 JSON을 해석하지 못했습니다."
            ) from exc
        by_index: dict[int, Mapping[str, Any]] = {}
        for item in raw_results:
            if isinstance(item, Mapping):
                index = int(item.get("index", -1))
                if index < 0 or index >= len(batch) or index in by_index:
                    raise VisionClassifierError("사진 분류 응답의 이미지 번호가 올바르지 않습니다.")
                by_index[index] = item
        results: list[ShotClassification] = []
        for index, prepared in enumerate(batch):
            item = by_index.get(index)
            if item is None:
                if retry_missing:
                    try:
                        retried = self._classify_remote_batch(
                            [prepared], retry_missing=False
                        )
                    except Exception:  # noqa: BLE001 - retry remains image-scoped
                        diagnostics.log_system_error(
                            "core.vision_classifier.missing_retry",
                            traceback.format_exc(),
                        )
                    else:
                        if retried:
                            results.extend(retried)
                            continue
                raise VisionClassifierError(f"사진 분류 응답 누락: {Path(prepared.path).name}")
            shot_type = _safe_shot_type(item.get("shot_type"))
            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0))))
            except (TypeError, ValueError):
                confidence = 0.0
            if shot_type == ShotType.DEFECT and (
                confidence < 0.92
                or item.get("defect_kind") not in {"HOLE", "TEAR", "STAIN", "BROKEN_PART"}
                or len(str(item.get("defect_evidence") or "").strip()) < 8
            ):
                shot_type = ShotType.DETAIL
            try:
                rotation_degrees = int(item.get("rotation_degrees", 0)) % 360
                rotation_confidence = max(
                    0.0,
                    min(1.0, float(item.get("rotation_confidence", 0))),
                )
            except (TypeError, ValueError):
                rotation_degrees = 0
                rotation_confidence = 0.0
            if (
                rotation_degrees not in {90, 180, 270}
                or rotation_confidence < ROTATION_CONFIDENCE_THRESHOLD
            ):
                rotation_degrees = 0
            classification = ShotClassification(
                image_path=prepared.path,
                shot_type=shot_type,
                confidence=confidence,
                image_hash=prepared.image_hash,
                source="openrouter",
                model=cache_model,
                rotation_degrees=rotation_degrees,
                rotation_confidence=rotation_confidence,
            )
            if not (shot_type == ShotType.DEFECT and verify_defects and self.config.fallback_model):
                self._cache_classification(prepared, classification)
            results.append(classification)
        suspects = [index for index, result in enumerate(results) if result.shot_type == ShotType.DEFECT]
        if verify_defects and suspects and self.config.fallback_model:
            review_batch = [batch[index] for index in suspects]
            try:
                reviewed = self._classify_remote_batch(review_batch, retry_missing=False,
                    model_override=self.config.fallback_model, verify_defects=False)
            except Exception:
                # An unconfirmed suspicion must not be displayed as a defect.
                reviewed = [replace(results[index], shot_type=ShotType.DETAIL, confidence=0.5,
                                    source="defect_review_required") for index in suspects]
            for index, result in zip(suspects, reviewed, strict=True):
                results[index] = result
                self._cache_classification(batch[index], result)
        return results

    def _cache_classification(self, prepared, classification: ShotClassification) -> None:
        try:
            self.knowledge_base.cache_image_classification(
                    image_hash=prepared.image_hash,
                    image_path=prepared.path,
                    file_size=prepared.file_size,
                    file_mtime_ns=prepared.file_mtime_ns,
                    shot_type=classification.shot_type.value,
                    confidence=classification.confidence,
                    model=classification.model,
                    rotation_degrees=classification.rotation_degrees,
                    rotation_confidence=classification.rotation_confidence,
                )
        except Exception:  # noqa: BLE001 - failed cache must not repeat paid API calls
            diagnostics.log_system_error("core.vision_classifier.cache", traceback.format_exc())

    def _classify_resilient(self, batch: Sequence[_PreparedImage]) -> list[ShotClassification]:
        cached = {item.path: self._cached_by_stat(Path(item.path)) for item in batch}
        pending = [item for item in batch if cached[item.path] is None]
        if len(pending) < len(batch):
            fresh = {item.image_path: item for item in self._classify_resilient(pending)} if pending else {}
            return [cached[item.path] or fresh[item.path] for item in batch]
        try:
            return self._classify_remote_batch(batch)
        except Exception as exc:
            if "HTTP 오류: 401" in str(exc) or "HTTP 오류: 402" in str(exc) or "HTTP 오류: 403" in str(exc):
                raise
            if len(batch) > 1:
                middle = len(batch) // 2
                return self._classify_resilient(batch[:middle]) + self._classify_resilient(batch[middle:])
            if self.config.fallback_model and self.config.fallback_model != self.config.model:
                return self._classify_remote_batch(batch, retry_missing=False, model_override=self.config.fallback_model)
            raise

    def classify_paths(
        self,
        image_paths: Sequence[str | Path],
        *,
        progress_callback: Callable[[int], None] | None = None,
        cancel_token: Any = None,
    ) -> list[ShotClassification]:
        paths = [Path(path).expanduser().resolve() for path in image_paths]
        results: dict[str, ShotClassification] = {}
        missing: list[_PreparedImage] = []
        for index, path in enumerate(paths, start=1):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            try:
                cached = self._cached_by_stat(path)
                if cached is not None:
                    results[str(path)] = cached
                else:
                    prepared = _prepare_thumbnail(path, self.config)
                    hash_cached = self.knowledge_base.get_cached_image_classification(
                        path,
                        file_size=prepared.file_size,
                        file_mtime_ns=prepared.file_mtime_ns,
                        image_hash=prepared.image_hash,
                    )
                    if hash_cached is not None and self._cache_is_reusable(hash_cached):
                        results[str(path)] = ShotClassification(
                            image_path=str(path),
                            shot_type=_safe_shot_type(hash_cached["shot_type"]),
                            confidence=float(hash_cached["confidence"]),
                            image_hash=prepared.image_hash,
                            source="local_image_cache",
                            model=str(hash_cached["model"]),
                            rotation_degrees=int(
                                hash_cached.get("rotation_degrees") or 0
                            ),
                            rotation_confidence=float(
                                hash_cached.get("rotation_confidence") or 0.0
                            ),
                        )
                    else:
                        missing.append(prepared)
            except Exception:  # noqa: BLE001 - isolate an unreadable/corrupt image
                diagnostics.log_system_error(
                    "core.vision_classifier.image", traceback.format_exc()
                )
                results[str(path)] = ShotClassification(
                    image_path=str(path),
                    shot_type=ShotType.ETC,
                    confidence=0.0,
                    image_hash=_error_image_hash(path),
                    source="image_error_fallback",
                    model="none",
                )
            if progress_callback:
                progress_callback(int(index / max(1, len(paths)) * 25))

        if missing and not self.config.api_key.strip():
            for prepared in missing:
                results[prepared.path] = ShotClassification(
                    image_path=prepared.path,
                    shot_type=_fallback_from_filename(prepared.path),
                    confidence=0.35,
                    image_hash=prepared.image_hash,
                    source="filename_fallback_no_api_key",
                    model="none",
                )
        elif missing:
            batch_size = max(1, min(16, self.config.batch_size))
            batches = [
                missing[index : index + batch_size]
                for index in range(0, len(missing), batch_size)
            ]
            with ThreadPoolExecutor(
                max_workers=max(1, min(self.config.max_parallel_batches, len(batches)))
            ) as executor:
                futures = {
                    executor.submit(self._classify_resilient, batch): batch
                    for batch in batches
                }
                completed = 0
                for future in as_completed(futures):
                    if cancel_token is not None:
                        cancel_token.raise_if_cancelled()
                    batch = futures[future]
                    try:
                        classifications = future.result()
                    except Exception as exc:
                        diagnostics.log_system_error("core.vision_classifier", traceback.format_exc())
                        names = ", ".join(Path(item.path).name for item in batch[:3])
                        raise VisionClassifierError(
                            f"사진 분류에 실패해 기존 상품과 사진 순서를 유지했습니다: {names}. {exc}"
                        ) from exc
                    for classification in classifications:
                        results[classification.image_path] = classification
                    completed += len(batch)
                    if progress_callback:
                        progress_callback(25 + int(completed / len(missing) * 75))
        if progress_callback:
            progress_callback(100)
        return [results[str(path)] for path in paths]


__all__ = [
    "OPENROUTER_CHAT_ENDPOINT",
    "ROTATION_CONFIDENCE_THRESHOLD",
    "SHOT_TAXONOMY_VERSION",
    "ShotClassification",
    "ShotType",
    "VisionClassifierConfig",
    "VisionClassifierError",
    "VisionShotClassifier",
]
