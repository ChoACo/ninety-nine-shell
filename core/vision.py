from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
import traceback
from queue import Queue
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from PIL import Image, ImageOps, UnidentifiedImageError

from core.catalog_normalization import canonical_brand, enforce_audience_guardrail
from core.knowledge_base import KnowledgeBase
from core.diagnostics import diagnostics
from core.models import (
    ImageType,
    GenderTarget,
    ProductItem,
    normalize_gender_target,
    normalize_image_type,
)
from core.scraper import build_clean_query
from core.secure_store import SecureStore

MEASUREMENT_KEYS = (
    "shoulder_cm",
    "chest_cm",
    "sleeve_cm",
    "length_cm",
    "waist_cm",
)

_diagnostic_product_id: ContextVar[str] = ContextVar(
    "vision_diagnostic_product_id", default=""
)


def easyocr_model_directory() -> Path:
    """Return a writable model directory kept outside the one-file EXE."""

    explicit = os.getenv("NINETY_NINE_EASYOCR_MODEL_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    module_root = os.getenv("EASYOCR_MODULE_PATH", "").strip()
    if module_root:
        return (Path(module_root).expanduser() / "model").resolve()
    if getattr(sys, "frozen", False):
        portable = Path(sys.executable).resolve().parent / "models" / "easyocr"
        if portable.is_dir():
            return portable
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return (base / "NinetyNineSeller" / "models" / "easyocr").resolve()


PRODUCT_ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "brand": {"type": "string"},
        "gender_target": {
            "type": "string",
            "enum": ["MEN", "WOMEN", "KIDS", "UNISEX"],
        },
        "category": {"type": "string"},
        "size": {"type": "string"},
        "vintage_era": {"type": "string"},
        "material": {"type": "string"},
        "estimated_measurements": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **{key: {"type": ["number", "null"]} for key in MEASUREMENT_KEYS},
                "confidence": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                },
            },
            "required": [*MEASUREMENT_KEYS, "confidence"],
        },
        "condition": {
            "type": "string",
            "enum": ["새상품", "사용감 없음", "사용감 적음", "사용감 많음", "확인 필요"],
        },
        "condition_notes": {"type": "string"},
        "features": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 8,
        },
        "seo_title": {"type": "string", "maxLength": 40},
        "description": {"type": "string", "minLength": 10, "maxLength": 2000},
        "hashtags": {
            "type": "array",
            "items": {"type": "string"},
        },
        "search_keywords": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 5,
        },
        "clean_search_query": {"type": "string"},
        "ai_suggested_price": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100000000,
        },
    },
    "required": [
        "brand",
        "gender_target",
        "category",
        "size",
        "vintage_era",
        "material",
        "estimated_measurements",
        "condition",
        "condition_notes",
        "features",
        "seo_title",
        "description",
        "hashtags",
        "search_keywords",
        "clean_search_query",
        "ai_suggested_price",
    ],
}

ANALYSIS_PROMPT = """당신은 한국 중고·빈티지 의류 시장의 전문 셀러이자 감정 보조자입니다.
기본 이미지는 대표 정면, 후면, 목택, 케어라벨입니다. 디테일은 필요할 때만 추가됩니다. 사진에 없는 영역의 상태를 판단하지 마세요.
로컬 OCR 텍스트와 라벨 이미지를 우선 근거로 삼고, 보이지 않는 사실은 만들어내지 마세요.

분석 및 작성 규칙:
1. brand는 정식 국문명과 영문명을 '국문 / ENGLISH' 형태로 작성합니다. 확정 불가하면 빈 문자열입니다.
1-1. gender_target은 라벨의 명시적 성별·연령 표기 → 품목·브랜드 특성 → 사이즈 체계 → 실측 순으로 판별합니다. KIDS/JUNIOR/BABY/BOYS/GIRLS 또는 아동 연령·신장(100~155cm) 근거가 명확할 때만 KIDS입니다. EU 44~56, 한국 성인 85~115, 여성 55/66/77/88, XS~4XL/Free, 성인 하의 인치, 우영미·마르지엘라·솔리드옴므·아크네 등 성인 브랜드만으로 KIDS를 선택하지 마세요. 케어라벨 소재명 KID MOHAIR/KIDSKIN/KID LEATHER/BABY ALPACA/CASHMERE 및 BOYFRIEND/GIRLFRIEND는 아동 근거가 아닙니다. 원피스·스커트·블라우스는 명시적 아동 라벨이 없으면 WOMEN, 명확한 남녀공용은 UNISEX, 근거 부족은 MEN입니다.
2. category는 패딩/다운, 코트, 자켓, 점퍼/바람막이, 가디건, 후드/집업, 맨투맨, 니트/스웨터, 셔츠/남방, 반팔 티셔츠, 긴팔 티셔츠, 데님/청바지, 슬랙스/팬츠, 트레이닝/조거, 반바지, 원피스, 스커트 중 가장 가까운 세부 품목으로 작성합니다.
3. size에는 실제 택 표기만 기록합니다. 판독할 수 없으면 '확인 필요'로 두고 Free라고 추측하지 않습니다. 권장 체형 사이즈는 근거 있는 실측이 없으면 추정하지 않습니다.
3-1. 폴로 랄프 로렌(Polo Ralph Lauren), 타미힐피거, 버버리 등의 목택은 메인 브랜드 라벨의 우측 끝 또는 하단에 조그맣게 달린 별도 사이즈 꼬리표 탭(Sub-tag: S, M, L, XL, 95, 100, CUSTOM FIT 등)을 반드시 정밀 확대 검사하여 표기 사이즈를 정확히 추출합니다.
3-2. 목택 또는 보조 사이즈 탭에서 사이즈가 식별되면 해당 표기 사이즈를 채택합니다.
4. vintage_era는 택 디자인, 폰트, 제조국 등 시각 근거가 충분할 때만 씁니다. 근거가 부족하면 빈 문자열입니다.
5. material은 케어라벨의 소재명과 혼용률을 그대로 정리합니다. 읽히지 않는 수치는 추측하지 않습니다.
6. estimated_measurements는 기준 물체가 없는 사진 추정치입니다. 신뢰할 근거가 없으면 각 수치를 null, confidence를 low로 반환합니다.
7. 전체 상태를 확인하지 못했다면 condition은 '확인 필요'입니다. 하자 없음, 미사용, 새상품, 최상급 등 근거 없는 상태 단정을 판매문에 쓰지 마세요. condition_notes에는 관찰한 내용과 확인되지 않은 영역을 구분합니다.
8. features에는 패턴, 칼라, 로고, 봉제, 핏 등 판매 포인트만 간결하게 기록합니다.
9. seo_title은 의류에서 '[사이즈] 브랜드명 핵심특징/패턴 품목명 감성컬러명' 순서로 작성합니다. 가방·모자·목도리·스카프·넥타이·벨트·지갑 등 사이즈를 확인할 수 없는 잡화는 [기타]/[확인 필요]/[Free] 말머리를 생략하고 size는 Free 또는 빈 문자열로 둡니다.
9-1. 맨 앞 대괄호에는 의류의 실제로 확인된 표기 사이즈만 씁니다. 확인되지 않은 의류 사이즈를 Free로 대신하지 않습니다.
9-2. 브랜드명 뒤에는 사진과 라벨로 확인되는 핵심 특징·패턴·핏 중 판매력이 높은 표현만 간결하게 배치하고, 품목명은 셔츠·니트·플리스 집업 자켓처럼 구체적으로 씁니다.
9-3. 컬러는 '파랑', '노랑', '회색' 같은 단순 표현 대신 실제 사진에 근거한 스카이블루, 샌드베이지, 오트밀, 머스타드, 멜란지그레이 등 정돈된 룩북 감성 컬러명으로 표현합니다. 보이지 않는 색상은 임의로 만들지 않습니다.
9-4. '★', '◆', '급처', '득템', 반복 구두점처럼 촌스럽거나 판매를 재촉하는 특수문자·문구는 사용하지 않습니다.
9-5. 공백을 포함해 반드시 40자 이내로 작성합니다. 길이를 줄여야 하면 사이즈·브랜드·품목명을 우선 보존하고 중복 수식어부터 제거합니다.
seo_title 예시:
- [M/95] 캘빈클라인 셰르파 플리스 집업 자켓 샌드베이지
- [L/100] 버버리 노바체크 롱슬리브 드레스 셔츠 스카이블루
- [Free] 세터 로고 자수 루즈핏 니트 라벤더
10. description은 확인된 정보만 사용해 자연스러운 한국어 판매 설명으로 씁니다. 사진 평가 과정이나 AI 분석 사실을 설명문에 넣지 않습니다.
10-1. 확인된 색상·실루엣·소재·디테일 가운데 실제로 드러난 정보만 골라 2~4개의 짧은 문장으로 작성합니다. 근거가 적으면 한 문장만 씁니다.
10-2. 브랜드·사이즈·소재·추천 사이즈는 별도 필드에 있으므로 설명문에서 반복하지 않습니다. 특히 '확인 필요', '인식 불가', '미확인', '알 수 없음', 빈 값 대체 문구, AI 평가 문구를 쓰지 말고 해당 정보 자체를 생략합니다.
10-3. 사진만으로 확인하지 못한 상태, 오염·파손 부재, 착용감·계절성은 단정하지 않습니다. 스타일링 제안은 짧고 구체적으로 쓸 수 있을 때만 포함합니다.
10-4. 광고투·과장·감탄사·자기소개·메타 설명을 피하고, 확인된 정보가 적어도 임의 사실을 보태 분량을 채우지 않습니다. 일반 텍스트와 자연스러운 문장만 반환합니다.
11. clean_search_query는 브랜드와 핵심 특징 또는 카테고리만 사용한 2~3단어 검색어로 작성합니다(예: '버버리 셔츠', '나이키 스우시 맨투맨').
12. hashtags는 # 기호 없이 태그당 9자 이내로 정확히 5개, search_keywords는 보조 검색용 1~5개 구문으로 작성합니다.
13. ai_suggested_price는 브랜드 등급, 소재 혼용률, 추정 연식을 근거로 산출한 참고용 원화 가치입니다. 확신이 없으면 0이며 실제 판매가로 확정하지 않습니다.
14. 반드시 지정된 JSON 스키마의 필드만 포함한 JSON 객체를 반환합니다. 마크다운이나 추가 설명은 금지합니다.
"""


def _analysis_user_text(
    ocr_texts: Sequence[str], images: Sequence[PreparedImage]
) -> str:
    image_manifest = "\n".join(
        f"- 이미지 {index}: {image.role} ({Path(image.source_path).name})"
        for index, image in enumerate(images, start=1)
    )
    return (
        "아래 이미지와 OCR 근거로 상품 한 벌을 분석하세요.\n"
        f"이미지 순서와 역할:\n{image_manifest or '(이미지 없음)'}\n\n"
        "로컬 OCR 텍스트:\n"
        + ("\n".join(ocr_texts) if ocr_texts else "(없음)")
    )


class VisionError(RuntimeError):
    pass


class VisionSchemaError(VisionError):
    pass


def sanitize_hashtags(
    raw_tags: object, fallback_values: Sequence[object] = ()
) -> list[str]:
    """Best-effort hashtag cleanup that never rejects an otherwise useful result."""

    candidates = [raw_tags] if isinstance(raw_tags, str) else raw_tags
    if not isinstance(candidates, Sequence):
        candidates = ()
    sanitized: list[str] = []
    for tag in candidates:
        if not isinstance(tag, str):
            continue
        clean = tag.strip().lstrip("#").strip()
        if clean:
            sanitized.append(clean[:9])
    sanitized = list(dict.fromkeys(sanitized))[:5]
    defaults = [*fallback_values, "빈티지", "중고의류", "데일리룩", "세컨핸드", "구제의류"]
    for fallback in defaults:
        clean = str(fallback or "").strip().lstrip("#").strip()[:9]
        if clean and clean not in sanitized:
            sanitized.append(clean)
        if len(sanitized) == 5:
            break
    return sanitized[:5]


def app_config_path() -> Path:
    explicit = os.getenv("NINETY_NINE_CONFIG_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    from core.profile_context import app_data_root
    shared = app_data_root() / "config.json"
    if not shared.exists():
        executable_dir = Path(sys.executable).resolve().parent
        candidates = ([executable_dir / "data" / "config.json",
                       executable_dir.parent / "data" / "config.json"]
                      if getattr(sys, "frozen", False) else
                      [Path(__file__).resolve().parents[1] / "data" / "config.json"])
        for legacy in candidates:
            if not legacy.is_file():
                continue
            try:
                decoded = json.loads(legacy.read_text(encoding="utf-8"))
                if not isinstance(decoded, dict):
                    continue
                raw = dict(decoded.get("vision", decoded))
                store = SecureStore(service="NinetyNineSeller.Vision")
                sidecar = SecureStore(legacy.with_suffix(legacy.suffix + ".secrets.json"), service="NinetyNineSeller.Vision")
                provider = str(raw.get("provider") or "openrouter")
                for name in ("openrouter", "openai", "gemini"):
                    key = (raw.get("openrouter_api_key") if name == "openrouter" else "") or (raw.get("api_key") if provider == name else "") or sidecar.get(f"vision.{name}")
                    if key and not store.get(f"vision.{name}"):
                        store.set(f"vision.{name}", str(key))
                raw.pop("api_key", None)
                raw.pop("openrouter_api_key", None)
                payload = dict(decoded) if "vision" in decoded else {"version": 3}
                payload["vision"] = raw
                shared.parent.mkdir(parents=True, exist_ok=True)
                temporary = shared.with_suffix(".migration.tmp")
                temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, shared)
                break
            except (OSError, ValueError, TypeError):
                continue
    return shared


def _read_persisted_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path).expanduser().resolve() if path else app_config_path()
    if not config_path.is_file():
        store = _vision_secure_store(config_path, explicit=path is not None)
        return {"provider": "openrouter", "api_key": store.get("vision.openrouter"),
                "openrouter_api_key": store.get("vision.openrouter")}
    try:
        decoded = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(decoded, Mapping):
        return {}
    vision = decoded.get("vision", decoded)
    if not isinstance(vision, Mapping):
        return {}
    values = dict(vision)
    store = _vision_secure_store(config_path, explicit=path is not None)
    provider = str(values.get("provider") or "openrouter").strip().lower()
    legacy_api_key = str(values.pop("api_key", "") or "")
    legacy_openrouter_key = str(values.pop("openrouter_api_key", "") or "")
    if legacy_openrouter_key:
        store.set("vision.openrouter", legacy_openrouter_key)
    if legacy_api_key and provider in {"openrouter", "openai", "gemini"}:
        store.set(f"vision.{provider}", legacy_api_key)
    values["api_key"] = store.get(f"vision.{provider}")
    values["openrouter_api_key"] = store.get("vision.openrouter")
    if legacy_api_key or legacy_openrouter_key:
        sanitized = dict(decoded)
        sanitized_vision = dict(values)
        sanitized_vision.pop("api_key", None)
        sanitized_vision.pop("openrouter_api_key", None)
        sanitized["vision"] = sanitized_vision
        temporary = config_path.with_suffix(config_path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(sanitized, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, config_path)
    return values


def _vision_secure_store(config_path: Path, *, explicit: bool) -> SecureStore:
    path = (
        config_path.with_suffix(config_path.suffix + ".secrets.json")
        if explicit
        else None
    )
    return SecureStore(path, service="NinetyNineSeller.Vision")


def normalize_openrouter_model(model: str) -> str:
    """Return a canonical OpenRouter model id for common shorthand names."""

    normalized = model.strip()
    aliases = {
        "gemini-2.0-flash": "google/gemini-2.5-flash",
        "gemini-2.0-flash-001": "google/gemini-2.5-flash",
        "google/gemini-2.0-flash": "google/gemini-2.5-flash",
        "google/gemini-2.0-flash-001": "google/gemini-2.5-flash",
        "google/gemini-flash-1.5": "google/gemini-2.5-flash",
        "gpt-4o-mini": "openai/gpt-4o-mini",
        "qwen/qwen-2.5-vl-72b-instruct": "qwen/qwen2.5-vl-72b-instruct",
    }
    alias = aliases.get(normalized.casefold())
    if alias:
        return alias
    if "/" not in normalized:
        lowered = normalized.casefold()
        if lowered.startswith("gemini-"):
            return f"google/{normalized}"
        if lowered.startswith(("gpt-", "o1", "o3", "o4")):
            return f"openai/{normalized}"
    return normalized or "openai/gpt-4o-mini"


@dataclass(frozen=True, slots=True)
class VisionConfig:
    provider: str = "openrouter"
    model: str = "auto"
    api_key: str = field(default="", repr=False, compare=False)
    enable_easyocr: bool = True
    easyocr_gpu: bool = False
    studio_enabled: bool = True
    max_image_dimension: int = 512
    jpeg_quality: int = 78
    request_timeout_seconds: float = 45.0
    max_retries: int = 2

    @classmethod
    def from_environment(
        cls, *, config_path: str | Path | None = None
    ) -> VisionConfig:
        persisted = _read_persisted_config(config_path)
        requested_env = os.getenv("NINETY_NINE_VISION_PROVIDER", "").strip().lower()
        persisted_provider = str(persisted.get("provider") or "").strip().lower()
        openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        openai_key = os.getenv("OPENAI_API_KEY", "").strip()
        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        requested = requested_env or persisted_provider
        if not requested or requested == "auto":
            requested = (
                "openrouter"
                if openrouter_key
                else "openai"
                if openai_key
                else "gemini"
                if gemini_key
                else "openrouter"
            )
        common = {
            "api_key": (
                str(
                    (
                        persisted.get("openrouter_api_key")
                        if requested == "openrouter"
                        else persisted.get("api_key")
                    )
                    or ""
                )
                if persisted_provider == requested
                else ""
            ),
            "enable_easyocr": bool(persisted.get("enable_easyocr", True)),
            "easyocr_gpu": bool(persisted.get("easyocr_gpu", False)),
            "studio_enabled": bool(persisted.get("studio_enabled", True)),
            "max_image_dimension": int(persisted.get("max_image_dimension", 512)),
            "jpeg_quality": int(persisted.get("jpeg_quality", 78)),
            "request_timeout_seconds": float(
                persisted.get("request_timeout_seconds", 45.0)
            ),
            "max_retries": int(persisted.get("max_retries", 2)),
        }
        if requested == "openrouter":
            return cls(
                provider="openrouter",
                model=os.getenv(
                    "OPENROUTER_VISION_MODEL",
                    str(
                        persisted.get("model")
                        or "openai/gpt-4o-mini"
                    ),
                ),
                **common,
            )
        if requested == "openai":
            return cls(
                provider="openai",
                model=os.getenv(
                    "OPENAI_VISION_MODEL",
                    str(persisted.get("model") or "gpt-4o-mini"),
                ),
                **common,
            )
        if requested == "gemini":
            return cls(
                provider="gemini",
                model=os.getenv(
                    "GEMINI_VISION_MODEL",
                    str(persisted.get("model") or "gemini-3.6-flash"),
                ),
                **common,
            )
        return cls(provider="local", model="local-rules", **common)

    def resolved_api_key(self) -> str:
        variable = {
            "openrouter": "OPENROUTER_API_KEY",
            "openai": "OPENAI_API_KEY",
            "gemini": "GEMINI_API_KEY",
        }.get(self.provider, "")
        environment_key = os.getenv(variable, "").strip() if variable else ""
        return environment_key or self.api_key.strip()

    def resolved_model(self) -> str:
        if self.model:
            return (
                normalize_openrouter_model(self.model)
                if self.provider == "openrouter"
                else self.model.strip()
            )
        if self.provider == "openrouter":
            return "openai/gpt-4o-mini"
        if self.provider == "openai":
            return "gpt-4o-mini"
        if self.provider == "gemini":
            return "gemini-3.6-flash"
        return "local-rules"


def save_vision_config(
    config: VisionConfig, path: str | Path | None = None
) -> Path:
    """Persist the selected provider, model and user-entered key atomically."""

    config_path = Path(path).expanduser().resolve() if path else app_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_persisted_config(path)
    openrouter_key = str(existing.get("openrouter_api_key") or "")
    openrouter_model = str(
        existing.get("openrouter_model") or "openai/gpt-4o-mini"
    )
    if config.provider == "openrouter":
        openrouter_key = config.api_key
        openrouter_model = config.resolved_model()
    store = _vision_secure_store(config_path, explicit=path is not None)
    if config.provider in {"openrouter", "openai", "gemini"}:
        store.set(f"vision.{config.provider}", config.api_key)
    if openrouter_key:
        store.set("vision.openrouter", openrouter_key)
    payload = {
        "version": 3,
        "vision": {
            "provider": config.provider,
            "model": config.resolved_model(),
            "openrouter_model": openrouter_model,
            "enable_easyocr": config.enable_easyocr,
            "easyocr_gpu": config.easyocr_gpu,
            "studio_enabled": bool(config.studio_enabled),
            "max_image_dimension": config.max_image_dimension,
            "jpeg_quality": config.jpeg_quality,
            "request_timeout_seconds": config.request_timeout_seconds,
            "max_retries": config.max_retries,
        },
    }
    temporary = config_path.with_suffix(config_path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(config_path)
    return config_path


def load_openrouter_settings(
    path: str | Path | None = None,
) -> tuple[str, str]:
    """Return effective OpenRouter key/model independently of active provider."""

    persisted = _read_persisted_config(path)
    key = os.getenv("OPENROUTER_API_KEY", "").strip() or str(
        persisted.get("openrouter_api_key")
        or (
            persisted.get("api_key")
            if str(persisted.get("provider") or "") == "openrouter"
            else ""
        )
        or ""
    ).strip()
    model = os.getenv("OPENROUTER_VISION_MODEL", "").strip() or str(
        persisted.get("openrouter_model")
        or (
            persisted.get("model")
            if str(persisted.get("provider") or "") == "openrouter"
            else ""
        )
        or "openai/gpt-4o-mini"
    ).strip()
    return key, normalize_openrouter_model(model)


@dataclass(frozen=True, slots=True)
class PreparedImage:
    source_path: str
    role: str
    mime_type: str
    data: bytes = field(repr=False)
    width: int
    height: int

    @property
    def data_url(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


@dataclass(frozen=True, slots=True)
class VisionProductResult:
    brand: str
    gender_target: str
    category: str
    size: str
    vintage_era: str
    material: str
    estimated_measurements: dict[str, float | None | str]
    condition: str
    condition_notes: str
    features: list[str]
    seo_title: str
    description: str
    hashtags: list[str]
    search_keywords: list[str]
    clean_search_query: str
    ai_suggested_price: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> VisionProductResult:
        data = dict(value)
        data.setdefault("clean_search_query", "")
        data.setdefault("gender_target", GenderTarget.MEN.value)
        data["hashtags"] = sanitize_hashtags(
            data.get("hashtags", []),
            [
                data.get("brand", ""),
                data.get("category", ""),
                *(data.get("features", []) if isinstance(data.get("features"), list) else []),
            ],
        )
        value = data
        expected = set(PRODUCT_ANALYSIS_SCHEMA["required"])
        missing = expected - set(value)
        unknown = set(value) - expected
        if missing or unknown:
            raise VisionSchemaError(
                f"Vision JSON 필드 불일치: missing={sorted(missing)}, unknown={sorted(unknown)}"
            )
        string_fields = (
            "brand",
            "gender_target",
            "category",
            "size",
            "vintage_era",
            "material",
            "condition",
            "condition_notes",
            "seo_title",
            "description",
            "clean_search_query",
        )
        for name in string_fields:
            if not isinstance(value[name], str):
                raise VisionSchemaError(f"{name}은 문자열이어야 합니다.")
        for name in ("features", "search_keywords"):
            if not isinstance(value[name], list) or not all(
                isinstance(item, str) for item in value[name]
            ):
                raise VisionSchemaError(f"{name}은 문자열 배열이어야 합니다.")
        if not any(item.strip() for item in value["search_keywords"]):
            raise VisionSchemaError("search_keywords는 한 개 이상이어야 합니다.")
        normalized_hashtags = list(value["hashtags"])
        # Provider-side maxLength support varies. Enforce the Bunjang title
        # boundary locally without discarding the rest of a useful analysis.
        value["seo_title"] = value["seo_title"].strip()[:40]
        description_length = len(value["description"].strip())
        if not 10 <= description_length <= 2_000:
            raise VisionSchemaError("description은 10~2,000자여야 합니다.")
        if value["condition"] not in {
            "새상품",
            "사용감 없음",
            "사용감 적음",
            "사용감 많음",
            "확인 필요",
        }:
            raise VisionSchemaError("condition 값이 올바르지 않습니다.")
        suggested_price = value["ai_suggested_price"]
        if (
            isinstance(suggested_price, bool)
            or not isinstance(suggested_price, int)
            or not 0 <= suggested_price <= 100_000_000
        ):
            raise VisionSchemaError(
                "ai_suggested_price는 0 이상 1억원 이하의 정수여야 합니다."
            )

        measurements = value["estimated_measurements"]
        if not isinstance(measurements, Mapping):
            raise VisionSchemaError("estimated_measurements는 객체여야 합니다.")
        expected_measurements = {*MEASUREMENT_KEYS, "confidence"}
        if set(measurements) != expected_measurements:
            raise VisionSchemaError("estimated_measurements 필드가 스키마와 다릅니다.")
        normalized_measurements: dict[str, float | None | str] = {}
        for key in MEASUREMENT_KEYS:
            measurement = measurements[key]
            if measurement is not None and not isinstance(measurement, int | float):
                raise VisionSchemaError(f"{key}는 숫자 또는 null이어야 합니다.")
            normalized_measurements[key] = (
                float(measurement) if measurement is not None else None
            )
        confidence = measurements["confidence"]
        if confidence not in {"high", "medium", "low"}:
            raise VisionSchemaError("실측 confidence 값이 올바르지 않습니다.")
        normalized_measurements["confidence"] = str(confidence)
        normalized_strings = {
            name: value[name].strip() for name in string_fields
        }
        normalized_strings["gender_target"] = normalize_gender_target(
            normalized_strings["gender_target"]
        ).value
        normalized_strings["size"] = normalized_strings["size"] or "Free"
        normalized_strings["clean_search_query"] = build_clean_query(
            normalized_strings["clean_search_query"] or value["search_keywords"],
            brand=normalized_strings["brand"],
            category=normalized_strings["category"],
            features=value["features"],
            gender_target=normalized_strings["gender_target"],
        )
        return cls(
            **normalized_strings,
            estimated_measurements=normalized_measurements,
            features=[item.strip() for item in value["features"] if item.strip()][:8],
            hashtags=normalized_hashtags,
            search_keywords=[
                item.strip() for item in value["search_keywords"] if item.strip()
            ][:5],
            ai_suggested_price=suggested_price,
        )

    @classmethod
    def from_json(cls, raw_json: str) -> VisionProductResult:
        cleaned = raw_json.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
        try:
            value = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise VisionSchemaError("Vision 응답이 유효한 JSON이 아닙니다.") from exc
        if not isinstance(value, Mapping):
            raise VisionSchemaError("Vision 응답 최상위 값은 객체여야 합니다.")
        return cls.from_mapping(value)

    def to_updates(self, ocr_texts: Sequence[str], source: str) -> dict[str, Any]:
        return {
            "brand": self.brand,
            "gender_target": self.gender_target,
            "category": self.category or "기타",
            "size": self.size,
            "vintage_era": self.vintage_era,
            "material": self.material,
            "estimated_measurements": dict(self.estimated_measurements),
            "condition": self.condition,
            "condition_notes": self.condition_notes,
            "features": list(self.features),
            "search_keywords": list(self.search_keywords),
            "clean_search_query": self.clean_search_query,
            "seo_title": self.seo_title,
            "title": self.seo_title,
            "description": self.description,
            "hashtags": list(self.hashtags),
            "ai_suggested_price": self.ai_suggested_price,
            "ocr_texts": list(ocr_texts),
            "analysis_source": source,
        }


class OCRExtractor(Protocol):
    def extract(self, product: ProductItem) -> list[str]: ...


class EasyOCRExtractor:
    """Lazy, shared EasyOCR reader; model loading happens once per process."""

    _reader_lock = threading.RLock()
    _inference_slots = threading.BoundedSemaphore(2)
    _readers: ClassVar[dict[tuple[tuple[str, ...], bool, str], Any]] = {}
    _unavailable_reason: ClassVar[str] = ""

    def __init__(
        self,
        languages: Sequence[str] = ("ko", "en"),
        *,
        gpu: bool = False,
        minimum_confidence: float = 0.25,
    ) -> None:
        self.languages = tuple(languages)
        self.gpu = gpu
        self.minimum_confidence = minimum_confidence
        self.last_error = ""

    def _reader(self) -> Any | None:
        model_directory = easyocr_model_directory()
        cache_key = (self.languages, self.gpu, str(model_directory))
        with self._reader_lock:
            if cache_key in self._readers:
                return self._readers[cache_key]
            if self._unavailable_reason:
                self.last_error = self._unavailable_reason
                return None
            try:
                import easyocr  # type: ignore[import-not-found]

                reader = easyocr.Reader(
                    list(self.languages),
                    gpu=self.gpu,
                    model_storage_directory=str(model_directory),
                    verbose=False,
                )
            except (ImportError, OSError, RuntimeError, ValueError, URLError) as exc:
                self.__class__._unavailable_reason = str(exc)
                self.last_error = str(exc)
                return None
            self._readers[cache_key] = reader
            return reader

    @staticmethod
    def _target_paths(product: ProductItem) -> list[str]:
        tag_paths = [image.path for image in product.tag_images]
        if tag_paths:
            return tag_paths[:2]
        alternatives = [
            path for path in reversed(product.image_paths) if path != product.main_image
        ]
        return alternatives[:2]

    def extract(self, product: ProductItem) -> list[str]:
        reader = self._reader()
        if reader is None:
            return []
        texts: list[str] = []
        for image_path in self._target_paths(product):
            try:
                with self._inference_slots:
                    detections = reader.readtext(
                        image_path,
                        detail=1,
                        paragraph=False,
                        decoder="greedy",
                    )
            except (OSError, RuntimeError, ValueError) as exc:
                self.last_error = str(exc)
                continue
            for detection in detections:
                if len(detection) < 3:
                    continue
                text, confidence = str(detection[1]).strip(), float(detection[2])
                if text and confidence >= self.minimum_confidence:
                    texts.append(text)
        return list(dict.fromkeys(texts))


class VisionProvider(Protocol):
    name: str
    model: str

    def analyze(
        self, images: Sequence[PreparedImage], ocr_texts: Sequence[str]
    ) -> Mapping[str, Any]: ...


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
        raise VisionError("Vision API 응답 형식이 객체가 아닙니다.")
    return decoded


class _HTTPVisionProvider:
    name = "http"

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        timeout: float = 45.0,
        max_retries: int = 2,
        transport: Transport | None = None,
        cancel_token: Any = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Vision API 키가 설정되지 않았습니다.")
        self._api_key = api_key.strip()
        self.model = model
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self._transport = transport or _post_json
        self.cancel_token = cancel_token

    def _call_transport(
        self, url: str, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        if self.cancel_token is None:
            return self._transport(url, headers, payload, self.timeout)
        outcome: Queue[tuple[bool, object]] = Queue(maxsize=1)

        def request_runner() -> None:
            try:
                outcome.put(
                    (True, self._transport(url, headers, payload, self.timeout))
                )
            except BaseException as exc:  # noqa: BLE001 - re-raised in caller
                outcome.put((False, exc))

        thread = threading.Thread(
            target=request_runner,
            name="nns-vision-http",
            daemon=True,
        )
        thread.start()
        while thread.is_alive():
            self.cancel_token.raise_if_cancelled()
            thread.join(0.05)
        succeeded, value = outcome.get_nowait()
        if not succeeded:
            raise value  # type: ignore[misc]
        if not isinstance(value, Mapping):
            raise VisionError("Vision API 응답 형식이 객체가 아닙니다.")
        return value

    def _request(
        self, url: str, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        for attempt in range(self.max_retries + 1):
            try:
                if self.cancel_token is not None:
                    self.cancel_token.raise_if_cancelled()
                return self._call_transport(url, headers, payload)
            except HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt >= self.max_retries:
                    detail = str(exc.reason or "요청 실패")
                    try:
                        body = exc.read().decode("utf-8", errors="replace")
                        decoded = json.loads(body)
                        if isinstance(decoded, Mapping):
                            error = decoded.get("error")
                            if isinstance(error, Mapping):
                                detail = str(error.get("message") or detail)
                            elif error:
                                detail = str(error)
                        elif body.strip():
                            detail = body.strip()
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        pass
                    raise VisionError(f"HTTP {exc.code}: {detail[:1_000]}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt >= self.max_retries:
                    raise VisionError(
                        "Vision API 네트워크 요청에 실패했습니다."
                    ) from exc
            delay = 0.4 * (2**attempt)
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline:
                if self.cancel_token is not None:
                    self.cancel_token.raise_if_cancelled()
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        raise VisionError("Vision API 요청에 실패했습니다.")


class OpenAIVisionProvider(_HTTPVisionProvider):
    name = "openai"

    def analyze(
        self, images: Sequence[PreparedImage], ocr_texts: Sequence[str]
    ) -> Mapping[str, Any]:
        content: list[dict[str, Any]] = [
            {
                "type": "input_text",
                "text": _analysis_user_text(ocr_texts, images),
            }
        ]
        content.extend(
            {
                "type": "input_image",
                "image_url": image.data_url,
                "detail": "low",
            }
            for image in images
        )
        payload = {
            "model": self.model,
            "instructions": ANALYSIS_PROMPT,
            "input": [{"role": "user", "content": content}],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "clothing_product_analysis",
                    "strict": True,
                    "schema": PRODUCT_ANALYSIS_SCHEMA,
                }
            },
            "temperature": 0.1,
            "max_output_tokens": 1_800,
            "store": False,
        }
        response = self._request(
            "https://api.openai.com/v1/responses",
            {"Authorization": f"Bearer {self._api_key}"},
            payload,
        )
        raw_text = response.get("output_text")
        if not isinstance(raw_text, str):
            raw_text = ""
            for output_item in response.get("output", []):
                if not isinstance(output_item, Mapping):
                    continue
                for part in output_item.get("content", []):
                    if isinstance(part, Mapping) and part.get("type") == "output_text":
                        raw_text += str(part.get("text", ""))
        return asdict(VisionProductResult.from_json(str(raw_text)))


class OpenRouterVisionProvider(_HTTPVisionProvider):
    name = "openrouter"
    fallback_model = "openai/gpt-4o-mini"

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        timeout: float = 45.0,
        max_retries: int = 2,
        transport: Transport | None = None,
        cancel_token: Any = None,
    ) -> None:
        super().__init__(
            api_key,
            normalize_openrouter_model(model),
            timeout=timeout,
            max_retries=max_retries,
            transport=transport,
            cancel_token=cancel_token,
        )
        self.last_failover_message = ""

    @staticmethod
    def _is_endpoint_unavailable(error: BaseException) -> bool:
        message = str(error).casefold()
        return "no endpoints found" in message or bool(
            re.search(r"(?:^|\D)404(?:\D|$)", message)
        )

    def _request_completion(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        response = self._request(
            "https://openrouter.ai/api/v1/chat/completions",
            {
                "Authorization": f"Bearer {self._api_key.strip()}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://localhost",
                "X-Title": "NinetyNineSeller",
            },
            payload,
        )
        error = response.get("error")
        if isinstance(error, Mapping):
            code = str(error.get("code") or "").strip()
            message = str(error.get("message") or "OpenRouter 요청 실패").strip()
            prefix = f"HTTP {code}: " if code else ""
            raise VisionError(f"{prefix}{message}")
        if error:
            raise VisionError(str(error))
        return response

    def analyze(
        self, images: Sequence[PreparedImage], ocr_texts: Sequence[str]
    ) -> Mapping[str, Any]:
        started_at = time.perf_counter()
        product_id = _diagnostic_product_id.get() or "unknown"
        raw_response: Mapping[str, Any] | str = ""
        diagnostic_model = self.model
        self.last_failover_message = ""
        try:
            prompt_text = (
                f"{ANALYSIS_PROMPT}\n\n"
                "반환할 JSON 객체는 다음 JSON Schema를 정확히 따라야 합니다:\n"
                f"{json.dumps(PRODUCT_ANALYSIS_SCHEMA, ensure_ascii=False)}\n\n"
                f"{_analysis_user_text(ocr_texts, images)}"
            )
            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": prompt_text,
                }
            ]
            content.extend(
                {
                    "type": "image_url",
                    "image_url": {"url": image.data_url},
                }
                for image in images
            )
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
            }
            used_fallback = False
            try:
                response = self._request_completion(payload)
            except VisionError as primary_error:
                if (
                    self.model == self.fallback_model
                    or not self._is_endpoint_unavailable(primary_error)
                ):
                    raise
                fallback_payload = dict(payload)
                fallback_payload["model"] = self.fallback_model
                try:
                    response = self._request_completion(fallback_payload)
                except VisionError as fallback_error:
                    raise VisionError(
                        "OpenRouter 모델 자동 전환 실패: "
                        f"{self.model} ({primary_error}) -> "
                        f"{self.fallback_model} ({fallback_error})"
                    ) from fallback_error
                used_fallback = True
                diagnostic_model = self.fallback_model
            raw_response = response
            try:
                raw_text = response["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise VisionError(
                    "OpenRouter 응답에서 JSON 텍스트를 찾지 못했습니다."
                ) from exc
            if isinstance(raw_text, Sequence) and not isinstance(raw_text, str):
                raw_text = "".join(
                    str(part.get("text", ""))
                    for part in raw_text
                    if isinstance(part, Mapping)
                )
            parsed = VisionProductResult.from_json(str(raw_text))
            if used_fallback:
                self.last_failover_message = (
                    "[모델 자동 전환] 1차 모델 실패 -> "
                    "openai/gpt-4o-mini로 성공적 분석 완료"
                )
            diagnostics.log_vision_call(
                product_id,
                len(images),
                diagnostic_model,
                raw_response,
                round(time.perf_counter() - started_at, 6),
                "",
            )
            return asdict(parsed)
        except Exception as exc:
            diagnostics.log_vision_call(
                product_id,
                len(images),
                diagnostic_model,
                raw_response,
                round(time.perf_counter() - started_at, 6),
                f"{type(exc).__name__}: {exc}",
            )
            diagnostics.log_system_error("core.vision.openrouter", traceback.format_exc())
            raise


class GeminiVisionProvider(_HTTPVisionProvider):
    name = "gemini"

    def analyze(
        self, images: Sequence[PreparedImage], ocr_texts: Sequence[str]
    ) -> Mapping[str, Any]:
        parts: list[dict[str, Any]] = [
            {
                "text": _analysis_user_text(ocr_texts, images)
            }
        ]
        parts.extend(
            {
                "inlineData": {
                    "mimeType": image.mime_type,
                    "data": base64.b64encode(image.data).decode("ascii"),
                }
            }
            for image in images
        )
        payload = {
            "systemInstruction": {"parts": [{"text": ANALYSIS_PROMPT}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": _gemini_schema(PRODUCT_ANALYSIS_SCHEMA),
                "temperature": 0.1,
                "maxOutputTokens": 1_800,
            },
        }
        endpoint = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(self.model, safe='')}:generateContent"
        )
        response = self._request(endpoint, {"x-goog-api-key": self._api_key}, payload)
        try:
            raw_text = response["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionError("Gemini 응답에서 JSON 텍스트를 찾지 못했습니다.") from exc
        return asdict(VisionProductResult.from_json(str(raw_text)))


def create_provider(
    config: VisionConfig,
    *,
    transport: Transport | None = None,
    cancel_token: Any = None,
) -> VisionProvider | None:
    if config.provider == "local":
        return None
    api_key = config.resolved_api_key()
    if not api_key:
        if config.provider == "openrouter" and config.resolved_model() == "auto":
            raise VisionError("OpenRouter API 키가 필요합니다. AI 설정에서 입력해 주세요.")
        return None
    if config.provider == "openrouter":
        if config.resolved_model() == "auto":
            from core.ai_routing import RoutedOpenRouterProvider
            return RoutedOpenRouterProvider(
                api_key, timeout=config.request_timeout_seconds,
                max_retries=min(1, config.max_retries), transport=transport,
                cancel_token=cancel_token,
            )
        return OpenRouterVisionProvider(
            api_key,
            config.resolved_model(),
            timeout=config.request_timeout_seconds,
            max_retries=config.max_retries,
            transport=transport,
            cancel_token=cancel_token,
        )
    if config.provider == "openai":
        return OpenAIVisionProvider(
            api_key,
            config.resolved_model(),
            timeout=config.request_timeout_seconds,
            max_retries=config.max_retries,
            transport=transport,
            cancel_token=cancel_token,
        )
    if config.provider == "gemini":
        return GeminiVisionProvider(
            api_key,
            config.resolved_model(),
            timeout=config.request_timeout_seconds,
            max_retries=config.max_retries,
            transport=transport,
            cancel_token=cancel_token,
        )
    raise ValueError(f"지원하지 않는 Vision 공급자입니다: {config.provider}")


ModelsTransport = Callable[
    [str, Mapping[str, str], float], Mapping[str, Any]
]


def _get_json(
    url: str, headers: Mapping[str, str], timeout: float
) -> Mapping[str, Any]:
    request = Request(url, headers=dict(headers), method="GET")
    with urlopen(request, timeout=timeout) as response:
        decoded = json.loads(response.read().decode("utf-8"))
    if not isinstance(decoded, Mapping):
        raise VisionError("OpenRouter 모델 응답 형식이 올바르지 않습니다.")
    return decoded


def test_openrouter_connection(
    api_key: str,
    *,
    timeout: float = 10.0,
    transport: ModelsTransport | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> str:
    """Validate an OpenRouter key with the lightweight models endpoint."""

    key = api_key.strip()
    if not key:
        raise ValueError("OpenRouter API 키를 입력해 주세요.")
    if progress_callback:
        progress_callback(20)
    try:
        response = (transport or _get_json)(
            "https://openrouter.ai/api/v1/models",
            {"Authorization": f"Bearer {key}"},
            timeout,
        )
    except HTTPError as exc:
        if exc.code in {401, 403}:
            raise VisionError("OpenRouter API 키 인증에 실패했습니다.") from exc
        raise VisionError(f"OpenRouter 연동 테스트 HTTP 오류: {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise VisionError("OpenRouter 연동 테스트 네트워크 오류입니다.") from exc
    models = response.get("data")
    if not isinstance(models, list):
        raise VisionError("OpenRouter 모델 목록을 확인하지 못했습니다.")
    if progress_callback:
        progress_callback(100)
    return f"OpenRouter 연동 성공 · 사용 가능한 모델 {len(models)}개 확인"


def _gemini_schema(value: Any) -> Any:
    """Convert nullable JSON Schema unions to Gemini's OpenAPI-style schema."""

    if isinstance(value, list):
        return [_gemini_schema(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    converted = {key: _gemini_schema(item) for key, item in value.items()}
    schema_type = converted.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        non_null = [item for item in schema_type if item != "null"]
        if len(non_null) == 1:
            converted["type"] = str(non_null[0]).upper()
            converted["nullable"] = True
    elif isinstance(schema_type, str):
        converted["type"] = schema_type.upper()
    return converted


def _image_role(product: ProductItem, path: str) -> str:
    record = next((image for image in product.images if image.path == path), None)
    return normalize_image_type(record.image_type).value.casefold() if record else "unknown"


def _compress_image(
    path: str,
    role: str,
    max_dimension: int,
    quality: int,
    rotation_degrees: int = 0,
    rotation_confidence: float = 0.0,
) -> PreparedImage:
    try:
        with Image.open(path) as source:
            source.draft("RGB", (max_dimension, max_dimension))
            image = ImageOps.exif_transpose(source).convert("RGB")
            rotation = int(rotation_degrees or 0) % 360
            if rotation in {90, 180, 270} and float(rotation_confidence or 0.0) >= 0.88:
                image = image.rotate(-rotation, expand=True)
            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(
                output,
                format="JPEG",
                quality=max(40, min(quality, 95)),
                optimize=True,
            )
            width, height = image.size
    except (OSError, UnidentifiedImageError) as exc:
        raise VisionError(
            f"Vision용 이미지를 읽을 수 없습니다: {Path(path).name}"
        ) from exc
    return PreparedImage(path, role, "image/jpeg", output.getvalue(), width, height)


def prepare_vision_images(
    product: ProductItem,
    *,
    max_dimension: int = 512,
    quality: int = 78,
) -> list[PreparedImage]:
    """Use front/back/brand label/care label; detail images are loaded on demand."""
    representative = product.main_image or product.representative_image
    selected = [representative]
    for image_type in (ImageType.BACK, ImageType.TAG, ImageType.CARE_LABEL):
        candidate = next((image.path for image in product.images if image.image_type == image_type and image.path not in selected), "")
        if candidate:
            selected.append(candidate)
    selected = list(dict.fromkeys(path for path in selected if path))[:4]
    prepared: list[PreparedImage] = []
    for path in selected:
        role = "representative_image" if path == representative else _image_role(product, path)
        is_label = role in {"tag", "care_label"}
        record = next((image for image in product.images if image.path == path), None)
        rotation_degrees = int(getattr(record, "rotation_degrees", 0) or 0)
        rotation_confidence = float(
            getattr(record, "rotation_confidence", 0.0) or 0.0
        )
        arguments = (
            path,
            role,
            1_024 if is_label else min(512, max(1, int(max_dimension))),
            92 if is_label else quality,
        )
        if rotation_degrees and rotation_confidence >= 0.88:
            prepared.append(
                _compress_image(
                    *arguments,
                    rotation_degrees=rotation_degrees,
                    rotation_confidence=rotation_confidence,
                )
            )
        else:
            prepared.append(_compress_image(*arguments))
    return prepared


def prepare_condition_images(product: ProductItem) -> list[PreparedImage]:
    """Inspect original surfaces, including detail/defect and uncertain roles."""
    selected = [image for image in product.images if image.image_type not in {ImageType.TAG, ImageType.CARE_LABEL}]
    if not selected:
        selected = list(product.images)
    return [_compress_image(image.path, image.image_type.value.casefold(), 768, 85,
                            image.rotation_degrees, image.rotation_confidence) for image in selected]


def prepare_detail_images(product: ProductItem, *, limit: int = 2) -> list[PreparedImage]:
    """Compress supplemental photos only if the identity reader needs them."""
    selected = [image for image in product.images if image.image_type in {ImageType.UPPER, ImageType.DETAIL}
                and image.path != product.main_image][:limit]
    return [_compress_image(image.path, image.image_type.value.casefold(), 512, 82,
                            image.rotation_degrees, image.rotation_confidence) for image in selected]


class VisionAnalyzer:
    _cache_lock = threading.RLock()
    _session_cache: ClassVar[OrderedDict[str, dict[str, Any]]] = OrderedDict()
    _cache_limit: ClassVar[int] = 256

    def __init__(
        self,
        knowledge_base: KnowledgeBase,
        provider: VisionProvider | None = None,
        *,
        ocr_extractor: OCRExtractor | None = None,
        config: VisionConfig | None = None,
        cancel_token: Any = None,
    ) -> None:
        self.knowledge_base = knowledge_base
        self.config = config or VisionConfig.from_environment()
        self.provider = (
            provider
            if provider is not None
            else create_provider(self.config, cancel_token=cancel_token)
        )
        diagnostics.set_ai_model(
            getattr(self.provider, "model", "") or self.config.resolved_model()
        )
        self.ocr_extractor = ocr_extractor or EasyOCRExtractor(
            gpu=self.config.easyocr_gpu
        )

    @classmethod
    def from_config(
        cls,
        knowledge_base: KnowledgeBase,
        config: VisionConfig,
        *,
        cancel_token: Any = None,
    ) -> VisionAnalyzer:
        return cls(knowledge_base, config=config, cancel_token=cancel_token)

    @staticmethod
    def _local_text_hints(image_paths: Sequence[str]) -> list[str]:
        hints: list[str] = []
        for path_string in image_paths:
            path = Path(path_string)
            hints.extend((path.stem, path.parent.name))
            sidecar = path.with_suffix(".txt")
            if sidecar.is_file():
                try:
                    hints.append(sidecar.read_text(encoding="utf-8")[:4_000])
                except (OSError, UnicodeError):
                    pass
        return list(dict.fromkeys(hint.strip() for hint in hints if hint.strip()))

    @staticmethod
    def _style_code(texts: Sequence[str]) -> str:
        joined = " ".join(texts)
        candidates = re.findall(
            r"(?<![A-Z0-9])[A-Z]{1,5}[- ]?\d{3,10}(?!\d)", joined.upper()
        )
        for candidate in candidates:
            normalized = candidate.replace(" ", "-")
            if re.fullmatch(
                r"(?:XXS|XS|S|M|L|XL|XXL|XXXL)-(?:85|90|95|100|105|110|115)", normalized
            ):
                continue
            prefix, _, number = normalized.partition("-")
            if prefix in {"IMG", "DSC", "DSCN", "PXL"}:
                continue
            if len(number) == 8 and number.startswith("20"):
                continue
            return normalized
        return ""

    @staticmethod
    def _size(texts: Sequence[str]) -> str:
        joined = " ".join(texts).upper()
        joined = re.sub(r"(?<!\d)\d{2,3}\s*[-–]\s*(?:\d{2,3}\s*[-–]\s*)?1[4-9]\d(?!\d)", " ", joined)
        explicit = re.search(r"(?:SIZE|사이즈|호칭)\s*[:：]?\s*(XXS|XS|S|M|L|XL|2XL|3XL|\d{1,3})(?![A-Z0-9-])", joined)
        if explicit:
            paired = re.match(r"\s+(85|90|95|100|105|110|115)(?!\d)", joined[explicit.end():])
            if paired and not explicit.group(1).isdigit():
                return f"{explicit.group(1)} ({paired.group(1)})"
            return explicit.group(1)
        alpha = re.search(
            r"(?:SIZE\s*[:：]?\s*)?(?<![A-Z0-9])(XXS|XS|S|M|L|XL|2XL|XXL|3XL|XXXL)(?![A-Z0-9])",
            joined,
        )
        korean = re.search(
            r"(?:SIZE\s*[:：]?\s*)?(?<!\d)(44|55|66|77|88|85|90|95|100|105|110|115)(?!\d)",
            joined,
        )
        waist = re.search(
            r"(?<!\d)(?:W|WAIST\s*)?(2[4-9]|3\d|4[0-4])(?:\s*INCH)?(?!\d)",
            joined,
        )
        if alpha and korean:
            return f"{alpha.group(1)} ({korean.group(1)})"
        if alpha:
            return alpha.group(1)
        if korean:
            return korean.group(1)
        if waist:
            return waist.group(1)
        return ""

    @staticmethod
    def _material(texts: Sequence[str]) -> str:
        joined = " ".join(texts).upper()
        terms = {
            "COTTON": "면",
            "면": "면",
            "POLYESTER": "폴리에스터",
            "WOOL": "울",
            "NYLON": "나일론",
            "LINEN": "린넨",
            "RAYON": "레이온",
            "SILK": "실크",
        }
        return ", ".join(
            dict.fromkeys(label for term, label in terms.items() if term in joined)
        )

    @staticmethod
    def _category(texts: Sequence[str], current: str) -> str:
        if current and current != "기타":
            return current
        joined = " ".join(texts).casefold()
        categories = (
            (("sweatshirt", "맨투맨", "sweat"), "상의 > 맨투맨/스웨트셔츠"),
            (("hoodie", "후드"), "상의 > 후드티"),
            (("jacket", "재킷", "자켓"), "아우터 > 재킷"),
            (("coat", "코트"), "아우터 > 코트"),
            (("denim", "jean", "청바지"), "하의 > 데님/청바지"),
            (("pants", "trouser", "바지"), "하의 > 팬츠"),
            (("dress", "원피스"), "원피스"),
            (("shirt", "셔츠"), "상의 > 셔츠"),
        )
        return next(
            (
                category
                for terms, category in categories
                if any(term in joined for term in terms)
            ),
            "기타",
        )

    @staticmethod
    def _gender_target(texts: Sequence[str], current: object = "MEN") -> str:
        """Best-effort OCR fallback; the multimodal provider remains authoritative."""

        joined = " ".join(str(text) for text in texts)
        size_match = re.search(r"(?:SIZE|사이즈|호칭)\s*[:：]?\s*(2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|\d{2,3})", joined, re.I)
        size = size_match.group(1) if size_match else ""
        target, _ = enforce_audience_guardrail(
            current, "", brand=joined, size=size, evidence=texts,
        )
        return target

    @classmethod
    def _cache_key(
        cls,
        provider: VisionProvider,
        images: Sequence[PreparedImage],
        ocr_texts: Sequence[str],
    ) -> str:
        digest = hashlib.sha256(f"catalog-v4|{provider.name}|{provider.model}".encode())
        for image in images:
            digest.update(json.dumps([image.role, len(image.data)]).encode())
            digest.update(image.data)
        digest.update("\n".join(ocr_texts).encode("utf-8"))
        return digest.hexdigest()

    @classmethod
    def _cached(cls, key: str) -> dict[str, Any] | None:
        with cls._cache_lock:
            cached = cls._session_cache.get(key)
            if cached is not None:
                cls._session_cache.move_to_end(key)
                return copy.deepcopy(cached)
        return None

    @classmethod
    def _remember(cls, key: str, value: Mapping[str, Any]) -> None:
        with cls._cache_lock:
            cls._session_cache[key] = copy.deepcopy(dict(value))
            cls._session_cache.move_to_end(key)
            while len(cls._session_cache) > cls._cache_limit:
                cls._session_cache.popitem(last=False)

    def analyze_product(
        self,
        product: ProductItem,
        *,
        progress_callback: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        progress = progress_callback or (lambda _value: None)
        local_hints = self._local_text_hints(product.image_paths)
        ocr_texts = (
            self.ocr_extractor.extract(product) if self.config.enable_easyocr else []
        )
        all_texts = list(dict.fromkeys([*ocr_texts, *product.ocr_texts, *local_hints]))
        label_texts = list(dict.fromkeys([*ocr_texts, *product.ocr_texts]))
        progress(25)

        brand_match = self.knowledge_base.match_brand(all_texts)
        brand = canonical_brand(
            product.brand or (brand_match or {}).get("canonical_brand", ""),
            all_texts,
        )
        category = self._category(
            all_texts,
            product.category
            if product.category != "기타"
            else (brand_match or {}).get("category_default", "기타"),
        )
        gender_target = self._gender_target(label_texts or all_texts, product.gender_target)
        # A dataclass-level ``Free`` is a safe UI default, not stronger evidence
        # than an actual size recovered from the current product's label OCR.
        size = self._size(label_texts or local_hints) or product.size or "Free"
        material = product.material or self._material(label_texts)
        style_code = product.style_code or self._style_code(all_texts)
        progress(40)

        cached_product = None
        if brand and style_code:
            cached_product = self.knowledge_base.get_cached_product(
                brand, category, style_code
            )
        if cached_product and self.provider is None:
            progress(100)
            return {
                "brand": brand,
                "gender_target": gender_target,
                "category": category,
                "size": size,
                "material": material,
                "style_code": style_code,
                "title": cached_product["title_template"],
                "confirmed_price_reference": cached_product["confirmed_price"]
                or cached_product["avg_price"],
                "description": cached_product["description"],
                "hashtags": cached_product["hashtags"],
                "search_keywords": [cached_product["title_template"]],
                "clean_search_query": build_clean_query(
                    [cached_product["title_template"]],
                    brand=brand,
                    category=category,
                    gender_target=gender_target,
                ),
                "ocr_texts": all_texts,
                "analysis_source": "로컬 OCR + 상품 이력",
            }

        if self.provider is not None:
            images = prepare_vision_images(
                product,
                max_dimension=self.config.max_image_dimension,
                quality=self.config.jpeg_quality,
            )
            if not images:
                raise VisionError("Vision API에 전달할 수 있는 이미지가 없습니다.")
            progress(60)
            cache_context = list(all_texts)
            user_saved_reference = {
                field_name: getattr(product, field_name)
                for field_name in product.manual_fields
                if hasattr(product, field_name)
                and getattr(product, field_name) not in (None, "", [], {})
            }
            if user_saved_reference:
                cache_context.append(
                    "user-saved-reference:"
                    + json.dumps(user_saved_reference, ensure_ascii=False, sort_keys=True)
                )
            if getattr(self.provider, "supports_optional_details", False):
                cache_context.append("optional-detail-files:" + "|".join(
                    f"{image.path}:{Path(image.path).stat().st_size}:{Path(image.path).stat().st_mtime_ns}"
                    + f":{image.image_type.value}:{image.rotation_degrees}:{image.rotation_confidence}"
                    for image in product.images if Path(image.path).is_file()))
            cache_key = self._cache_key(self.provider, images, cache_context)
            provider_result = self._cached(cache_key) or self.knowledge_base.get_vision_result(cache_key)
            cache_hit = provider_result is not None
            if provider_result is None:
                diagnostic_token = _diagnostic_product_id.set(product.id)
                try:
                    if getattr(self.provider, "supports_optional_details", False):
                        kwargs = {"detail_loader": lambda: prepare_detail_images(product)}
                        kwargs["user_saved_reference"] = user_saved_reference
                        if hasattr(self.provider, "analyze_condition"):
                            kwargs["condition_loader"] = lambda: prepare_condition_images(product)
                        provider_result = dict(self.provider.analyze(images, all_texts, **kwargs))
                    else:
                        provider_result = dict(self.provider.analyze(images, all_texts))
                finally:
                    _diagnostic_product_id.reset(diagnostic_token)
                validated = VisionProductResult.from_mapping(provider_result)
                provider_source = str(
                    getattr(self.provider, "last_failover_message", "") or ""
                ).strip() or f"{self.provider.name}:{self.provider.model}"
                provider_result = validated.to_updates(
                    all_texts, provider_source
                )
                extracted_color = str(getattr(self.provider, "last_color", "") or "").strip()
                if extracted_color and not provider_result.get("color"):
                    provider_result["color"] = extracted_color
            local_defaults = {
                "brand": brand,
                "gender_target": gender_target,
                "category": category,
                "size": size,
                "material": material,
                "style_code": style_code,
            }
            for field_name, local_value in local_defaults.items():
                if not getattr(self.provider, "allow_local_identity", True) and field_name in {"brand", "size", "category", "gender_target"}:
                    continue
                provider_value = provider_result.get(field_name)
                local_size_overrides_free = (
                    field_name == "size"
                    and provider_value == "Free"
                    and local_value != "Free"
                )
                if local_value and (not provider_value or local_size_overrides_free):
                    provider_result[field_name] = local_value
            if not cache_hit:
                provider_result["ocr_texts"] = [*all_texts, *getattr(self.provider, "last_evidence", [])]
                self._remember(cache_key, provider_result)
                if provider_result.get("brand") and provider_result.get("size") not in {"", "확인 필요", None}:
                    self.knowledge_base.cache_vision_result(cache_key, provider_result)
            if cache_hit:
                provider_result["analysis_source"] += " (세션 캐시)"
            progress(100)
            return provider_result

        base_name = (
            Path(product.image_paths[0]).stem if product.image_paths else "중고 의류"
        )
        clean_name = re.sub(r"[_-]+", " ", base_name).strip()
        title = " ".join(part for part in (brand, clean_name, size) if part).strip()
        clean_search_query = build_clean_query(
            [title], brand=brand, category=category, gender_target=gender_target
        )
        progress(100)
        return {
            "brand": brand,
            "gender_target": gender_target,
            "category": category,
            "size": size,
            "material": material,
            "style_code": style_code,
            "title": title or "중고 의류",
            "color": product.color,
            "estimated_measurements": {},
            "condition_notes": "",
            "features": [],
            "clean_search_query": clean_search_query,
            "search_keywords": [title] if title else [],
            "hashtags": sanitize_hashtags([], (brand, category, size)),
            "ai_suggested_price": 0,
            "ocr_texts": all_texts,
            "analysis_source": "로컬 OCR/규칙(API 공급자 미설정)",
        }


def analyze_products_parallel(
    analyzer: VisionAnalyzer,
    products: Sequence[ProductItem],
    *,
    max_workers: int = 8,
    progress_callback: Callable[[int], None] | None = None,
) -> list[dict[str, Any]]:
    """Analyze a batch concurrently while preserving input order."""

    if not products:
        return []
    results: list[dict[str, Any] | None] = [None] * len(products)
    completed = 0
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 16))) as pool:
        futures = {
            pool.submit(analyzer.analyze_product, product): index
            for index, product in enumerate(products)
        }
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            completed += 1
            if progress_callback:
                progress_callback(int(completed / len(products) * 100))
    return [result for result in results if result is not None]


__all__ = [
    "ANALYSIS_PROMPT",
    "PRODUCT_ANALYSIS_SCHEMA",
    "EasyOCRExtractor",
    "GeminiVisionProvider",
    "OCRExtractor",
    "OpenAIVisionProvider",
    "OpenRouterVisionProvider",
    "PreparedImage",
    "VisionAnalyzer",
    "VisionConfig",
    "VisionError",
    "VisionProductResult",
    "VisionProvider",
    "VisionSchemaError",
    "analyze_products_parallel",
    "app_config_path",
    "create_provider",
    "load_openrouter_settings",
    "normalize_openrouter_model",
    "prepare_vision_images",
    "save_vision_config",
    "test_openrouter_connection",
]
