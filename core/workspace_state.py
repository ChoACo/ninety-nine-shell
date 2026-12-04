from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from core.grouping import GroupingSession
from core.models import ProductImage, ProductItem
from core.vision_classifier import ShotClassification, ShotType

WORKSPACE_STATE_VERSION = 1


def default_workspace_state_path() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "NinetyNineSeller" / "workspace" / "last-session.json"


@dataclass(slots=True)
class WorkspaceState:
    folder: str
    products: list[ProductItem]
    grouping_session: GroupingSession | None = None
    selected_product_id: str = ""
    studio_enabled: bool = True


def _datetime_text(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


def _image_payload(image: ProductImage) -> dict[str, Any]:
    return {
        "path": image.path,
        "image_type": image.image_type.value,
        "captured_at": _datetime_text(image.captured_at),
        "timestamp_source": image.timestamp_source,
        "text_density": image.text_density,
        "label_confidence": image.label_confidence,
        "rotation_degrees": image.rotation_degrees,
        "rotation_confidence": image.rotation_confidence,
    }


def _product_payload(product: ProductItem) -> dict[str, Any]:
    fields = {
        "id": product.id,
        "representative_image": product.representative_image,
        "title": product.title,
        "brand": product.brand,
        "size": product.size,
        "category": product.category,
        "gender_target": product.gender_target,
        "color": product.color,
        "dominant_color": list(product.dominant_color) if product.dominant_color else None,
        "material": product.material,
        "vintage_era": product.vintage_era,
        "condition": product.condition,
        "condition_notes": product.condition_notes,
        "estimated_measurements": product.estimated_measurements,
        "features": product.features,
        "clean_search_query": product.clean_search_query,
        "search_keywords": product.search_keywords,
        "recommended_price": product.recommended_price,
        "sale_price": product.sale_price,
        "ai_suggested_price": product.ai_suggested_price,
        "market_price_min": product.market_price_min,
        "market_price_max": product.market_price_max,
        "pricing_details": product.pricing_details,
        "description": product.description,
        "seo_title": product.seo_title,
        "hashtags": product.hashtags,
        "style_code": product.style_code,
        "ocr_texts": product.ocr_texts,
        "analysis_source": product.analysis_source,
        "exchange_allowed": product.exchange_allowed,
        "shipping_fee_included": product.shipping_fee_included,
        "direct_deal": product.direct_deal,
        "direct_deal_region_id": product.direct_deal_region_id,
        "direct_deal_place": product.direct_deal_place,
        "quantity": product.quantity,
        "manual_fields": sorted(product.manual_fields),
    }
    return {"fields": fields, "images": [_image_payload(image) for image in product.images]}


def _classification_payload(classification: ShotClassification) -> dict[str, Any]:
    return {
        "image_path": classification.image_path,
        "shot_type": classification.shot_type.value,
        "confidence": classification.confidence,
        "image_hash": classification.image_hash,
        "source": classification.source,
        "model": classification.model,
        "rotation_degrees": classification.rotation_degrees,
        "rotation_confidence": classification.rotation_confidence,
    }


def _session_payload(session: GroupingSession | None) -> dict[str, Any] | None:
    if session is None:
        return None
    return {
        "folder": session.folder,
        "classifications": [
            _classification_payload(item) for item in session.classifications
        ],
        "cut_after_indices": sorted(session.cut_after_indices),
        "boundary_sources": {
            str(index): source for index, source in session.boundary_sources.items()
        },
    }


def save_workspace_state(
    state: WorkspaceState,
    path: str | Path | None = None,
) -> Path:
    """Atomically persist local work; API keys and provider credentials are excluded."""

    target = Path(path) if path is not None else default_workspace_state_path()
    target = target.expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": WORKSPACE_STATE_VERSION,
        "folder": str(Path(state.folder).resolve()) if state.folder else "",
        "selected_product_id": state.selected_product_id,
        "studio_enabled": bool(state.studio_enabled),
        "products": [_product_payload(product) for product in state.products],
        "grouping_session": _session_payload(state.grouping_session),
    }
    temporary = target.with_suffix(target.suffix + ".tmp")
    backup = target.with_suffix(target.suffix + ".bak")
    backup_temporary = backup.with_suffix(backup.suffix + ".tmp")
    if target.is_file():
        if _load_workspace_candidate(target) is not None:
            shutil.copy2(target, backup_temporary)
            os.replace(backup_temporary, backup)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    return target


def _image_from_payload(payload: Mapping[str, Any]) -> ProductImage | None:
    image_path = str(payload.get("path") or "").strip()
    # An unplugged disk or moved photo must not erase saved product edits.
    if not image_path:
        return None
    captured_raw = str(payload.get("captured_at") or "").strip()
    try:
        captured_at = datetime.fromisoformat(captured_raw) if captured_raw else None
    except ValueError:
        captured_at = None
    return ProductImage(
        path=image_path,
        image_type=str(payload.get("image_type") or "ETC"),
        captured_at=captured_at,
        timestamp_source=str(payload.get("timestamp_source") or "unknown"),
        text_density=float(payload.get("text_density") or 0.0),
        label_confidence=float(payload.get("label_confidence") or 0.0),
        rotation_degrees=int(payload.get("rotation_degrees") or 0),
        rotation_confidence=float(payload.get("rotation_confidence") or 0.0),
    )


def _product_from_payload(payload: Mapping[str, Any]) -> ProductItem | None:
    fields_raw = payload.get("fields")
    fields = dict(fields_raw) if isinstance(fields_raw, Mapping) else {}
    images_raw = payload.get("images")
    images = [
        image
        for raw in (images_raw if isinstance(images_raw, list) else [])
        if isinstance(raw, Mapping) and (image := _image_from_payload(raw)) is not None
    ]
    if not images:
        return None
    fields.pop("image_paths", None)
    fields.pop("_image_records", None)
    valid_names = set(ProductItem.__dataclass_fields__) - {"image_paths", "_image_records"}
    kwargs = {key: value for key, value in fields.items() if key in valid_names}
    product = ProductItem(image_paths=[], **kwargs)
    product.set_images(images)
    representative = str(fields.get("representative_image") or "")
    if representative in product.image_paths:
        product.representative_image = representative
    return product


def _decode_workspace_candidate(target: Path) -> WorkspaceState | None:
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping) or payload.get("version") != WORKSPACE_STATE_VERSION:
        return None
    products = [
        product
        for raw in payload.get("products", [])
        if isinstance(raw, Mapping) and (product := _product_from_payload(raw)) is not None
    ]
    folder = str(payload.get("folder") or "")
    session_payload = payload.get("grouping_session")
    session: GroupingSession | None = None
    if isinstance(session_payload, Mapping):
        classifications = []
        for raw in session_payload.get("classifications", []):
            if not isinstance(raw, Mapping):
                continue
            image_path = str(raw.get("image_path") or "")
            if not image_path:
                continue
            try:
                shot_type = ShotType(str(raw.get("shot_type") or "ETC"))
            except ValueError:
                shot_type = ShotType.ETC
            classifications.append(
                ShotClassification(
                    image_path=image_path,
                    shot_type=shot_type,
                    confidence=float(raw.get("confidence") or 0.0),
                    image_hash=str(raw.get("image_hash") or ""),
                    source=str(raw.get("source") or "restored_workspace"),
                    model=str(raw.get("model") or ""),
                    rotation_degrees=int(raw.get("rotation_degrees") or 0),
                    rotation_confidence=float(raw.get("rotation_confidence") or 0.0),
                )
            )
        session = GroupingSession(
            folder=str(session_payload.get("folder") or folder),
            classifications=classifications,
            cut_after_indices={
                int(index) for index in session_payload.get("cut_after_indices", [])
            },
            boundary_sources={
                int(index): str(source)
                for index, source in dict(
                    session_payload.get("boundary_sources") or {}
                ).items()
            },
            products=products,
        )
    if not products and not (folder and Path(folder).is_dir()):
        return None
    return WorkspaceState(
        folder=folder,
        products=products,
        grouping_session=session,
        selected_product_id=str(payload.get("selected_product_id") or ""),
        studio_enabled=bool(payload.get("studio_enabled", True)),
    )


def _load_workspace_candidate(target: Path) -> WorkspaceState | None:
    try:
        return _decode_workspace_candidate(target)
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, OverflowError):
        # Treat malformed field types like malformed JSON: try the intact backup.
        return None


def load_workspace_state(path: str | Path | None = None) -> WorkspaceState | None:
    target = Path(path) if path is not None else default_workspace_state_path()
    target = target.expanduser().resolve()
    state = _load_workspace_candidate(target)
    if state is not None:
        return state
    backup = target.with_suffix(target.suffix + ".bak")
    return _load_workspace_candidate(backup)


__all__ = [
    "WORKSPACE_STATE_VERSION",
    "WorkspaceState",
    "default_workspace_state_path",
    "load_workspace_state",
    "save_workspace_state",
]
