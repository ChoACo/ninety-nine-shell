from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4


class ImageType(StrEnum):
    FRONT = "FRONT"
    BACK = "BACK"
    UPPER = "UPPER"
    DETAIL = "DETAIL"
    DEFECT = "DEFECT"
    TAG = "TAG"
    NECK_TAG = "TAG"  # legacy enum alias
    CARE_LABEL = "CARE_LABEL"
    ETC = "ETC"
    UNKNOWN = "UNKNOWN"


STANDARD_SHOT_TYPES = (
    "FRONT",
    "BACK",
    "UPPER",
    "DETAIL",
    "DEFECT",
    "TAG",
    "CARE_LABEL",
    "ETC",
)
SHOT_TYPE_PRIORITY = {
    "FRONT": 1,
    "BACK": 2,
    "UPPER": 3,
    "DETAIL": 4,
    "DEFECT": 5,
    "TAG": 6,
    "CARE_LABEL": 7,
    "ETC": 99,
    "UNKNOWN": 99,
}
_SHOT_TYPE_ALIASES = {
    "FRONT_FULL": "FRONT",
    "FRONT_BODY": "FRONT",
    "BACK_FULL": "BACK",
    "REAR": "BACK",
    "UPPER_BODY": "UPPER",
    "CLOSEUP": "DETAIL",
    "DETAIL_BODY": "DETAIL",
    "FLAW": "DEFECT",
    "DAMAGE": "DEFECT",
    "NECK_TAG": "TAG",
    "TAG_LABEL": "TAG",
    "LABEL": "TAG",
    "CARE": "CARE_LABEL",
    "WASH_LABEL": "CARE_LABEL",
    "WASH_TAG": "CARE_LABEL",
    "OTHER": "ETC",
}


def normalize_shot_type(value: object) -> str:
    """Normalize legacy/provider values to the shared lookbook taxonomy."""

    if isinstance(value, ImageType):
        return value.value
    raw = (
        str(value or "")
        .strip()
        .rsplit(".", 1)[-1]
        .upper()
        .replace("-", "_")
        .replace(" ", "_")
    )
    normalized = _SHOT_TYPE_ALIASES.get(raw, raw)
    return normalized if normalized in SHOT_TYPE_PRIORITY else "ETC"


def normalize_image_type(value: object) -> ImageType:
    """Return a safe enum value; unsupported provider values become ``ETC``."""

    return ImageType(normalize_shot_type(value))


class GenderTarget(StrEnum):
    """Market audience inferred from the garment, not the person in the photo."""

    MEN = "MEN"
    WOMEN = "WOMEN"
    KIDS = "KIDS"
    UNISEX = "UNISEX"


def normalize_gender_target(value: object) -> GenderTarget:
    """Normalize persisted/provider values and fail closed to the MEN market."""

    normalized = str(value or "").strip().upper()
    try:
        return GenderTarget(normalized)
    except ValueError:
        return GenderTarget.MEN


@dataclass(slots=True)
class ProductImage:
    """One image plus the lightweight evidence used during clustering."""

    path: str
    image_type: ImageType = ImageType.UNKNOWN
    captured_at: datetime | None = None
    timestamp_source: str = "unknown"
    text_density: float = 0.0
    label_confidence: float = 0.0
    rotation_degrees: int = 0
    rotation_confidence: float = 0.0

    def __post_init__(self) -> None:
        self.path = str(Path(self.path).resolve())
        self.image_type = normalize_image_type(self.image_type)
        try:
            rotation = int(self.rotation_degrees or 0) % 360
        except (TypeError, ValueError):
            rotation = 0
        self.rotation_degrees = rotation if rotation in {0, 90, 180, 270} else 0
        try:
            self.rotation_confidence = max(
                0.0, min(1.0, float(self.rotation_confidence or 0.0))
            )
        except (TypeError, ValueError):
            self.rotation_confidence = 0.0

    @property
    def is_tag(self) -> bool:
        return self.image_type in {
            ImageType.TAG,
            ImageType.NECK_TAG,
            ImageType.CARE_LABEL,
        }


@dataclass(slots=True)
class ProductItem:
    """UI-independent representation of one grouped product."""

    image_paths: list[str]
    id: str = field(default_factory=lambda: uuid4().hex)
    representative_image: str = ""
    title: str = ""
    brand: str = ""
    size: str = "Free"
    category: str = "기타"
    gender_target: str = GenderTarget.MEN.value
    color: str = ""
    dominant_color: tuple[int, int, int] | None = None
    material: str = ""
    vintage_era: str = ""
    condition: str = "중고"
    condition_notes: str = ""
    estimated_measurements: dict[str, float | None | str] = field(default_factory=dict)
    features: list[str] = field(default_factory=list)
    clean_search_query: str = ""
    search_keywords: list[str] = field(default_factory=list)
    recommended_price: int = 0
    sale_price: int = 0
    ai_suggested_price: int = 0
    market_price_min: int = 0
    market_price_max: int = 0
    pricing_details: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    seo_title: str = ""
    hashtags: list[str] = field(default_factory=list)
    style_code: str = ""
    ocr_texts: list[str] = field(default_factory=list)
    analysis_source: str = "미분석"
    exchange_allowed: bool = False
    shipping_fee_included: bool = False
    direct_deal: bool = False
    direct_deal_region_id: int | None = None
    direct_deal_place: str = ""
    quantity: int = 1
    manual_fields: set[str] = field(default_factory=set)
    _image_records: dict[str, ProductImage] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.size = str(self.size or "").strip() or "Free"
        self.manual_fields = {
            str(name).strip()
            for name in (self.manual_fields or set())
            if str(name).strip()
        }
        self.gender_target = normalize_gender_target(self.gender_target).value
        self.dominant_color = self._normalize_dominant_color(self.dominant_color)
        self.image_paths = [str(Path(path).resolve()) for path in self.image_paths]
        self._image_records = {
            str(Path(path).resolve()): record
            for path, record in self._image_records.items()
            if str(Path(path).resolve()) in self.image_paths
        }
        for image_path in self.image_paths:
            self._image_records.setdefault(image_path, ProductImage(path=image_path))
        if not self.representative_image and self.image_paths:
            self.representative_image = self.image_paths[0]

    @property
    def product_id(self) -> str:
        return self.id

    @property
    def images(self) -> list[ProductImage]:
        """Images in shooting order, including their inferred semantic type."""

        return [self._image_records[path] for path in self.image_paths]

    @property
    def main_image(self) -> str:
        front = next(
            (
                image.path
                for image in self.images
                if image.image_type == ImageType.FRONT
            ),
            "",
        )
        return front or self.representative_image

    @main_image.setter
    def main_image(self, image_path: str) -> None:
        if image_path and image_path not in self.image_paths:
            raise ValueError("대표 이미지는 상품 그룹에 포함되어야 합니다.")
        self.correct_shot_type(image_path, ImageType.FRONT)
        self.manual_fields.add("representative_image")

    @property
    def tag_images(self) -> list[ProductImage]:
        return [image for image in self.images if image.is_tag]

    @property
    def defect_images(self) -> list[ProductImage]:
        """Detail, close-up and defect evidence photos for UI/AI review."""

        return [
            image
            for image in self.images
            if image.image_type in {ImageType.DETAIL, ImageType.DEFECT}
        ]

    def set_images(self, images: list[ProductImage]) -> None:
        """Replace the ordered image collection without losing role metadata."""

        normalized: list[ProductImage] = []
        seen: set[str] = set()
        for image in images:
            image.path = str(Path(image.path).resolve())
            if image.path not in seen:
                normalized.append(image)
                seen.add(image.path)
        self.image_paths = [image.path for image in normalized]
        self._image_records = {image.path: image for image in normalized}
        if self.representative_image not in self.image_paths:
            self.representative_image = self.image_paths[0] if self.image_paths else ""

    def add_image(self, image: ProductImage, index: int | None = None) -> None:
        if image.path in self.image_paths:
            return
        images = self.images
        if index is None:
            images.append(image)
        else:
            images.insert(max(0, min(index, len(images))), image)
        self.set_images(images)

    def correct_shot_type(self, image_path: str, shot_type: object) -> list[ProductImage]:
        """Correct a role; promoting FRONT swaps the former front's role.

        Shooting order stays unchanged. Return all changed records so callers
        can persist both sides of the swap in their classification cache.
        """
        path = str(Path(image_path).resolve())
        selected = self._image_records[path]
        before = selected.image_type
        role = normalize_image_type(shot_type)
        changed = [selected]
        if role == ImageType.FRONT:
            replacement = before if before != ImageType.FRONT else ImageType.ETC
            for image in self.images:
                if image.path != path and image.image_type == ImageType.FRONT:
                    image.image_type = replacement
                    changed.append(image)
            self.representative_image = path
        selected.image_type = role
        if role != ImageType.FRONT and self.representative_image == path:
            self.representative_image = next(
                (image.path for image in self.images if image.image_type == ImageType.FRONT), path
            )
        return changed

    def remove_image(self, image_path: str) -> ProductImage:
        normalized = str(Path(image_path).resolve())
        if normalized not in self._image_records:
            raise KeyError(f"그룹에 없는 이미지입니다: {image_path}")
        removed = self._image_records[normalized]
        self.set_images([image for image in self.images if image.path != normalized])
        return removed

    @property
    def display_name(self) -> str:
        if self.title.strip():
            return self.title.strip()
        if self.image_paths:
            return Path(self.image_paths[0]).parent.name or "새 상품"
        return "새 상품"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def apply_updates(
        self,
        updates: dict[str, Any],
        *,
        preserve_manual: bool = False,
    ) -> None:
        for key, value in updates.items():
            if preserve_manual and key in self.manual_fields:
                continue
            if hasattr(self, key) and value is not None:
                if key == "size":
                    value = str(value or "").strip() or "Free"
                elif key == "gender_target":
                    value = normalize_gender_target(value).value
                elif key == "dominant_color":
                    value = self._normalize_dominant_color(value)
                setattr(self, key, value)

    def mark_manual(self, *field_names: str) -> None:
        """Remember user-authored values so later AI passes cannot discard them."""

        self.manual_fields.update(
            str(name).strip() for name in field_names if str(name).strip()
        )

    @staticmethod
    def _normalize_dominant_color(value: object) -> tuple[int, int, int] | None:
        if not isinstance(value, (list, tuple)) or len(value) != 3:
            return None
        try:
            return tuple(max(0, min(255, int(channel))) for channel in value)  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None
