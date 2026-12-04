from __future__ import annotations

import os
import re
import sys
import zipfile
from collections.abc import Callable, Iterable
from copy import copy
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree as ET

from core.image_studio import is_studio_derivative_path
from core.catalog_categories import (BUNJANG_CATEGORY_PATH_INDEX, BUNJANG_LEAVES_BY_ID,
    KIDS_CATEGORY_ID_MAP, accessory_category, kids_category, template_size_options)
from core.catalog_normalization import is_size_exempt_category, normalize_size
from core.models import (
    SHOT_TYPE_PRIORITY,
    GenderTarget,
    ImageType,
    ProductItem,
    normalize_gender_target,
    normalize_image_type,
)

OFFICIAL_COLUMN_COUNT = 35  # A:AI
HEADER_ROW_COUNT = 5
DATA_START_ROW = 6
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SHARED_STRINGS_REL_TYPE = f"{_OFFICE_REL_NS}/sharedStrings"
_SHARED_STRINGS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)

# 번개장터 남성의류 카테고리 ID. AI가 반환하는 계층형 카테고리는
# ``resolve_category_id``에서 이 표의 가장 가까운 세부 품목으로 정규화한다.
CATEGORY_ID_MAP: dict[str, int] = {
    "남성의류 패딩/다운": 320300300,
    "남성의류 코트": 320300100,
    "남성의류 자켓": 320300400,
    "남성의류 점퍼/바람막이": 320300200,
    "남성의류 가디건": 320300600,
    "남성의류 조끼/베스트": 320300500,
    "남성의류 후드/집업": 320210600,
    "남성의류 맨투맨": 320210500,
    "남성의류 니트/스웨터": 320210700,
    "남성의류 셔츠/남방": 320210400,
    "남성의류 반팔 티셔츠": 320210100,
    "남성의류 긴팔 티셔츠": 320210200,
    "남성의류 민소매 티셔츠": 320210300,
    "남성의류 면바지": 320120100,
    "남성의류 데님/청바지": 320120600,
    "남성의류 슬랙스/팬츠": 320120200,
    "남성의류 트레이닝/조거": 320120300,
    "남성의류 반바지": 320120700,
    "남성의류 기타 바지": 320120999,
    "남성의류 점프수트": 320400,
    "남성의류 정장/셋업": 320500100,
    "남성의류 트레이닝 셋업": 320500200,
    "기타/미분류": 320500999,
}

WOMEN_CATEGORY_ID_MAP: dict[str, int] = {
    "여성의류 패딩/다운": 310300200,
    "여성의류 코트": 310300300,
    "여성의류 자켓": 310300400,
    "여성의류 점퍼/바람막이": 310300100,
    "여성의류 가디건": 310300600,
    "여성의류 후드/집업": 310260700,
    "여성의류 맨투맨": 310260600,
    "여성의류 니트/스웨터": 310260800,
    "여성의류 셔츠/남방": 310260400,
    "여성의류 반팔 티셔츠": 310260100,
    "여성의류 긴팔 티셔츠": 310260200,
    "여성의류 민소매 티셔츠": 310260300,
    "여성의류 데님/청바지": 310150080,
    "여성의류 면바지": 310150030,
    "여성의류 레깅스": 310150070,
    "여성의류 슬랙스/팬츠": 310150010,
    "여성의류 트레이닝/조거": 310150040,
    "여성의류 반바지": 310150090,
    "여성의류 기타 바지": 310150999,
    "여성의류 롱 원피스": 310120030,
    "여성의류 미디 원피스": 310120110,
    "여성의류 미니 원피스": 310120020,
    "여성의류 롱 스커트": 310130030,
    "여성의류 미디 스커트": 310130080,
    "여성의류 미니 스커트": 310130040,
    "여성의류 조끼/베스트": 310300500,
    "여성의류 블라우스": 310260500,
    "여성의류 점프수트": 310250,
    "여성의류 정장/셋업": 310400100,
    "여성의류 트레이닝 셋업": 310400200,
    "여성의류 기타/미분류": 310400999,
}

# 500118006 is maternity/nursing wear, never a general kids category.

CATEGORY_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("패딩", "다운"), CATEGORY_ID_MAP["남성의류 패딩/다운"]),
    (("코트",), CATEGORY_ID_MAP["남성의류 코트"]),
    (("자켓", "재킷", "블레이저"), CATEGORY_ID_MAP["남성의류 자켓"]),
    (("점퍼", "바람막이", "윈드브레이커"), CATEGORY_ID_MAP["남성의류 점퍼/바람막이"]),
    (("가디건", "카디건"), CATEGORY_ID_MAP["남성의류 가디건"]),
    (("후드", "집업"), CATEGORY_ID_MAP["남성의류 후드/집업"]),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), CATEGORY_ID_MAP["남성의류 맨투맨"]),
    (("니트", "스웨터"), CATEGORY_ID_MAP["남성의류 니트/스웨터"]),
    (("반팔", "숏슬리브"), CATEGORY_ID_MAP["남성의류 반팔 티셔츠"]),
    (("긴팔", "롱슬리브"), CATEGORY_ID_MAP["남성의류 긴팔 티셔츠"]),
    (("셔츠", "남방"), CATEGORY_ID_MAP["남성의류 셔츠/남방"]),
    (("데님", "청바지", "진팬츠"), CATEGORY_ID_MAP["남성의류 데님/청바지"]),
    (("트레이닝", "조거", "스웻팬츠"), CATEGORY_ID_MAP["남성의류 트레이닝/조거"]),
    (("반바지", "쇼츠"), CATEGORY_ID_MAP["남성의류 반바지"]),
    (("슬랙스", "팬츠", "바지"), CATEGORY_ID_MAP["남성의류 슬랙스/팬츠"]),
)

WOMEN_CATEGORY_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("패딩", "다운"), WOMEN_CATEGORY_ID_MAP["여성의류 패딩/다운"]),
    (("코트",), WOMEN_CATEGORY_ID_MAP["여성의류 코트"]),
    (("자켓", "재킷", "블레이저"), WOMEN_CATEGORY_ID_MAP["여성의류 자켓"]),
    (("점퍼", "바람막이", "윈드브레이커"), WOMEN_CATEGORY_ID_MAP["여성의류 점퍼/바람막이"]),
    (("가디건", "카디건"), WOMEN_CATEGORY_ID_MAP["여성의류 가디건"]),
    (("후드", "집업"), WOMEN_CATEGORY_ID_MAP["여성의류 후드/집업"]),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), WOMEN_CATEGORY_ID_MAP["여성의류 맨투맨"]),
    (("니트", "스웨터"), WOMEN_CATEGORY_ID_MAP["여성의류 니트/스웨터"]),
    (("반팔", "숏슬리브"), WOMEN_CATEGORY_ID_MAP["여성의류 반팔 티셔츠"]),
    (("긴팔", "롱슬리브"), WOMEN_CATEGORY_ID_MAP["여성의류 긴팔 티셔츠"]),
    (("셔츠", "남방", "블라우스"), WOMEN_CATEGORY_ID_MAP["여성의류 셔츠/남방"]),
    (("데님", "청바지", "진팬츠"), WOMEN_CATEGORY_ID_MAP["여성의류 데님/청바지"]),
    (("트레이닝", "조거", "스웻팬츠"), WOMEN_CATEGORY_ID_MAP["여성의류 트레이닝/조거"]),
    (("반바지", "쇼츠"), WOMEN_CATEGORY_ID_MAP["여성의류 반바지"]),
    (("슬랙스", "팬츠", "바지"), WOMEN_CATEGORY_ID_MAP["여성의류 슬랙스/팬츠"]),
    (("롱원피스", "롱 원피스"), WOMEN_CATEGORY_ID_MAP["여성의류 롱 원피스"]),
    (("미니원피스", "미니 원피스"), WOMEN_CATEGORY_ID_MAP["여성의류 미니 원피스"]),
    (("원피스",), WOMEN_CATEGORY_ID_MAP["여성의류 미디 원피스"]),
    (("롱스커트", "롱 스커트"), WOMEN_CATEGORY_ID_MAP["여성의류 롱 스커트"]),
    (("미니스커트", "미니 스커트"), WOMEN_CATEGORY_ID_MAP["여성의류 미니 스커트"]),
    (("스커트", "치마"), WOMEN_CATEGORY_ID_MAP["여성의류 미디 스커트"]),
)

BOTTOM_CATEGORY_IDS = {
    CATEGORY_ID_MAP["남성의류 데님/청바지"],
    CATEGORY_ID_MAP["남성의류 슬랙스/팬츠"],
    CATEGORY_ID_MAP["남성의류 트레이닝/조거"],
    CATEGORY_ID_MAP["남성의류 반바지"],
}

CONDITION_CODE_MAP = {
    "새상품": 1,
    "사용감 없음": 2,
    "사용감 적음": 3,
    "사용감 많음": 4,
    # 기존 저장 데이터와의 호환용 별칭이다.
    "거의 새것": 2,
    "중고": 3,
}

# 공식 양식에서 이번 앱이 쓰는 열의 위치를 명시한다. 미지정 열은 빈칸이다.
OFFICIAL_COLUMNS = {
    "title": 1,  # A
    "category_id": 2,  # B
    "top_size": 4,  # D
    "bottom_size": 5,  # E
    "condition": 23,  # W
    "description": 24,  # X
    "price": 25,  # Y
    "shipping_type": 26,  # Z
    "shipping_fee": 27,  # AA
    "convenience_shipping": 28,  # AB
    "half_shipping_fee": 29,  # AC
    "direct_trade": 30,  # AD
    "direct_trade_region_id": 31,  # AE
    "direct_trade_place": 32,  # AF
    "tags": 33,  # AG
    "images": 34,  # AH
    "quantity": 35,  # AI
}

EXPORT_HEADERS: list[str | None] = [None] * OFFICIAL_COLUMN_COUNT
for _name, _column in OFFICIAL_COLUMNS.items():
    EXPORT_HEADERS[_column - 1] = {
        "title": "상품명",
        "category_id": "카테고리 ID",
        "top_size": "상의/아우터 사이즈",
        "bottom_size": "하의 사이즈",
        "condition": "상품 상태",
        "description": "상품 설명",
        "price": "가격",
        "shipping_type": "배송비",
        "shipping_fee": "배송비 금액",
        "convenience_shipping": "편의점 택배",
        "half_shipping_fee": "반값택배비",
        "direct_trade": "직거래",
        "direct_trade_region_id": "직거래 지역 ID",
        "direct_trade_place": "직거래 희망 장소",
        "tags": "태그",
        "images": "이미지 파일명",
        "quantity": "수량",
    }[_name]


def _value(item: ProductItem | dict[str, Any], name: str, default: Any = "") -> Any:
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


_ILLEGAL_EXCEL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_text(value: object, *, max_length: int | None = None) -> str:
    """Bound text, strip XML-illegal control bytes, and block Excel formulas."""

    text = _ILLEGAL_EXCEL_CHARS_RE.sub("", str(value or "")).strip()
    dangerous = text.startswith(("=", "+", "-", "@"))
    if max_length is not None:
        budget = max(0, max_length - (1 if dangerous else 0))
        text = text[:budget]
    return f"'{text}" if dangerous else text


def resolve_category_id(
    category: object,
    gender_target: object = GenderTarget.MEN.value,
) -> int:
    original = str(category or "").strip()
    raw = re.sub(r"\s+", "", original).casefold()
    target = normalize_gender_target(gender_target)
    if re.fullmatch(r"\d{6,9}", original):
        direct = int(original)
        if direct in BUNJANG_LEAVES_BY_ID:
            return direct
    direct = BUNJANG_CATEGORY_PATH_INDEX.get(re.sub(r"[\s>/·_-]+", "", original).casefold())
    if direct in BUNJANG_LEAVES_BY_ID and (" > " in original or ">" in original):
        leaf = BUNJANG_LEAVES_BY_ID[direct]
        # A gender-specific duplicate leaf follows the requested audience.
        duplicates = [item for item in BUNJANG_LEAVES_BY_ID.values() if item.name == leaf.name]
        if len(duplicates) > 1:
            preferred = [x for x in duplicates if ("여성" in x.top_name) == (target == GenderTarget.WOMEN)]
            if preferred:
                return preferred[0].id
        return direct
    if any(term in raw for term in ("여주니어", "남주니어", "주니어", "베이비", "여아", "남아", "키즈", "아동", "유아")):
        target = GenderTarget.KIDS
    accessory = accessory_category(raw, target.value)
    if accessory is not None:
        return accessory
    if target == GenderTarget.KIDS:
        return kids_category(raw)
    if "여성" in raw or any(term in raw for term in ("원피스", "스커트", "치마")) or ("드레스" in raw and "셔츠" not in raw):
        target = GenderTarget.WOMEN
    if target == GenderTarget.WOMEN:
        if not raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 기타/미분류"]
        for name, category_id in WOMEN_CATEGORY_ID_MAP.items():
            if raw == re.sub(r"\s+", "", name).casefold():
                return category_id
        # Garment shape beats fabric/sleeve words: denim skirt, knit dress.
        shape_rules = WOMEN_CATEGORY_RULES[-6:]
        if "드레스" in raw and "셔츠" not in raw:
            raw = raw.replace("드레스", "원피스")
        if any(term in raw for term in ("면바지", "코튼", "치노", "카고")):
            return WOMEN_CATEGORY_ID_MAP["여성의류 면바지"]
        if "레깅스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 레깅스"]
        if "점프수트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 점프수트"]
        if "조끼" in raw or "베스트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 조끼/베스트"]
        if "블라우스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 블라우스"]
        for keywords, category_id in (*shape_rules, *WOMEN_CATEGORY_RULES):
            if any(keyword.casefold().replace(" ", "") in raw for keyword in keywords):
                return category_id
        if "민소매" in raw or "나시" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 민소매 티셔츠"]
        if "블라우스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 블라우스"]
        if "레깅스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 레깅스"]
        if "점프수트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 점프수트"]
        if "조끼" in raw or "베스트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 조끼/베스트"]
        return WOMEN_CATEGORY_ID_MAP["여성의류 기타/미분류"]
    if not raw:
        return CATEGORY_ID_MAP["기타/미분류"]
    for name, category_id in CATEGORY_ID_MAP.items():
        if raw == re.sub(r"\s+", "", name).casefold():
            return category_id
    if any(term in raw for term in ("면바지", "코튼", "치노", "카고")):
        return CATEGORY_ID_MAP["남성의류 면바지"]
    for keywords, category_id in CATEGORY_RULES:
        if any(keyword.casefold() in raw for keyword in keywords):
            return category_id
    if "조끼" in raw or "베스트" in raw:
        return 320300500
    if "민소매" in raw or "나시" in raw:
        return 320210300
    if "면바지" in raw or "치노" in raw or "카고" in raw:
        return 320120100
    if "점프수트" in raw:
        return 320400
    if "셋업" in raw or "정장" in raw or "수트" in raw:
        return 320500100
    return CATEGORY_ID_MAP["기타/미분류"]


def _normalized_size(
    size: object,
    *,
    bottom: bool,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    raw = str(size or "").strip()
    if not raw or raw.casefold() in {"free", "f", "프리", "무관"}:
        return "Free"
    upper = raw.upper()
    target = normalize_gender_target(gender_target)
    compact_numeric = re.fullmatch(
        r"(?:SIZE\s*[:：]?\s*)?(24|26|28|30|32|34|36|38|40|42|44)",
        upper,
    )
    if compact_numeric:
        return compact_numeric.group(1)
    if target == GenderTarget.KIDS:
        match = re.search(
            r"(?<!\d)(80|85|90|95|100|105|110|115|120|130|140|150|160|170)(?!\d)",
            upper,
        )
        return match.group(1) if match else "기타"
    if target == GenderTarget.WOMEN:
        numeric = re.search(r"(?<!\d)(44|55|66|77|88)(?!\d)", upper)
        if numeric:
            return numeric.group(1)
    if bottom:
        match = re.search(r"(?<!\d)(24|26|28|30|32|34|36|38|40|42|44)(?!\d)", upper)
        return match.group(1) if match else "기타"
    for candidate in ("3XL", "2XL", "XL", "XS", "L", "M", "S"):
        if re.search(rf"(?<![A-Z0-9]){candidate}(?![A-Z0-9])", upper):
            return candidate
    if re.search(r"(?<!\d)100(?!\d)", upper):
        return "100"
    return "기타"


def _description(value: object) -> str:
    text = str(value or "").strip()
    if len(text) < 10:
        text = f"{text} 상품 상태는 사진을 확인해 주세요.".strip()
    return _safe_text(text, max_length=2_000)


def _hashtags(value: object) -> str:
    if isinstance(value, str):
        candidates = re.split(r"[,\s]+", value)
    elif isinstance(value, Iterable):
        candidates = [str(part) for part in value]
    else:
        candidates = []
    tags: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        tag = re.sub(r"\s+", "", candidate.strip().lstrip("#"))[:9]
        key = tag.casefold()
        if tag and key not in seen:
            tags.append(tag)
            seen.add(key)
        if len(tags) == 5:
            break
    return " ".join(f"#{tag}" for tag in tags)


def _image_filenames(
    product: ProductItem | dict[str, Any], *, prefer_studio_images: bool
) -> str:
    if isinstance(product, ProductItem):
        records = [
            (image.path, image.image_type)
            for image in product.images
            if image.path and (not prefer_studio_images or not is_studio_derivative_path(image.path))
        ]
        main = product.main_image
    else:
        raw_records = _value(product, "images", []) or []
        if raw_records:
            records = [
                (
                    str(r.get("path", "") if isinstance(r, dict) else getattr(r, "path", "")),
                    normalize_image_type(r.get("image_type") if isinstance(r, dict) else getattr(r, "image_type", ImageType.ETC)),
                )
                for r in raw_records
            ]
        else:
            records = [
                (str(path), ImageType.ETC)
                for path in (_value(product, "image_paths", []) or [])
            ]
        records = [
            (p, t) for p, t in records
            if p and (not prefer_studio_images or not is_studio_derivative_path(p))
        ]
        main = str(_value(product, "representative_image", "") or "")
        if not main:
            main = next((p for p, t in records if t == ImageType.FRONT), "")

    ordered_records = sorted(
        enumerate(records),
        key=lambda item: (
            0 if item[1][0] == main else 1,
            SHOT_TYPE_PRIORITY.get(normalize_image_type(item[1][1]).value, 99),
            item[0],
        ),
    )
    names = [Path(str(path)).name for _, (path, _) in ordered_records]
    return _safe_text(", ".join(dict.fromkeys(name for name in names if name)))


def _product_id(product: ProductItem | dict[str, Any]) -> str:
    return str(_value(product, "product_id") or _value(product, "id") or "")


def _official_row(
    product: ProductItem | dict[str, Any], *, prefer_studio_images: bool,
    size_options: dict[int, tuple[set[int], set[str]]] | None = None,
) -> dict[int, Any]:
    gender_target = normalize_gender_target(_value(product, "gender_target", "MEN"))
    category_id = resolve_category_id(
        _value(product, "category", "기타"), gender_target
    )
    if size_options is None:
        from openpyxl import load_workbook
        workbook = load_workbook(default_template_path(), read_only=True)
        try:
            size_options = template_size_options(workbook.active)
        finally:
            workbook.close()
    sizes: dict[int, str | None] = {4: None, 5: None, 6: None, 7: None, 8: None}
    raw_size = str(_value(product, "size") or "").strip()
    size_exempt = is_size_exempt_category(_value(product, "category", ""), category_id=category_id)
    actual_size = normalize_size(
        raw_size,
        evidence=_value(product, "ocr_texts", []) or [],
        category=_value(product, "category", ""),
    )
    unknown_size = bool(re.search(r"확인\s*(?:바람|필요|요망)|미확인|미상|^기타$", actual_size, re.I))
    if unknown_size and not size_exempt:
        actual_size = "기타"
    aliases = {
        "XXS": "2XS", "XXL": "2XL", "XXXL": "3XL",
        "FREE": "Free", "F": "Free", "프리": "Free", "ONESIZE": "Free",
    }
    candidates = [aliases.get(token.upper(), token) for token in re.split(r"[/()\s]+", actual_size) if token]
    for column, (category_ids, allowed) in size_options.items():
        if category_id in category_ids:
            sizes[column] = next((token for token in candidates if token in allowed), "기타")
    description = str(_value(product, "description") or "")
    if size_exempt:
        description = re.sub(r"(?im)^\s*(?:사이즈|표기\s*사이즈)\s*[:：].*(?:\n|$)", "", description)
        description = re.sub(r"(?i)확인\s*(?:바람|필요|요망)|미확인|미상", "", description).strip()
        if actual_size and actual_size.casefold() not in {"free", "기타"} and not unknown_size and actual_size not in description:
            description = f"표기 사이즈: {actual_size}\n{description}"
    elif actual_size and actual_size.casefold() != "free" and actual_size not in description:
        description = f"{'사이즈' if unknown_size else '표기 사이즈'}: {actual_size}\n{description}"
    title = str(_value(product, "title") or "")
    if size_exempt:
        title = re.sub(r"^\[\s*(?:기타|확인\s*(?:바람|필요|요망)|미확인|미상|Free|FREE)\s*\]\s*", "", title, flags=re.I)
    elif unknown_size:
        title = re.sub(r"^\[\s*(?:확인\s*(?:바람|필요|요망)|미확인|미상)\s*\]", "[기타]", title)
    try:
        price = max(0, int(_value(product, "sale_price", 0) or 0))
    except (TypeError, ValueError):
        price = 0
    condition = str(_value(product, "condition", "사용감 적음") or "").strip()
    if condition == "확인 필요":
        raise ValueError("상품 상태를 확인한 뒤 상태 항목을 선택해 주세요.")
    return {
        1: _safe_text(title, max_length=40),
        2: category_id,
        4: sizes[4],
        5: sizes[5],
        6: sizes[6],
        7: sizes[7],
        8: sizes[8],
        23: CONDITION_CODE_MAP.get(condition, 3),
        24: _description(description),
        25: price,
        # 번개장터 일괄등록 정책: 배송비는 구매자 부담 3,500원으로 고정한다.
        # 과거 모델의 shipping_fee_included 값과 무관하게 내보내기 계약을 유지한다.
        26: "별도",
        27: 3_500,
        28: None,
        29: None,
        # 번개장터 일괄등록 기본 정책: 직거래는 항상 비활성화한다.
        # 과거 저장 데이터에 가능/지역 ID가 남아 있어도 엑셀에는 유출하지 않는다.
        30: "불가능",
        31: None,
        32: None,
        33: _hashtags(_value(product, "hashtags", [])),
        34: _image_filenames(
            product, prefer_studio_images=prefer_studio_images
        ),
        35: 1,
    }


def _copy_row_style(sheet: Any, source_row: int, target_row: int) -> None:
    for column in range(1, OFFICIAL_COLUMN_COUNT + 1):
        source = sheet.cell(source_row, column)
        target = sheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        target.alignment = copy(source.alignment)
        target.protection = copy(source.protection)
    if sheet.row_dimensions[source_row].height:
        sheet.row_dimensions[target_row].height = sheet.row_dimensions[source_row].height


def default_template_path() -> Path:
    """Resolve the official template in source and PyInstaller one-file runs."""

    frozen_root = getattr(sys, "_MEIPASS", None)
    root = Path(frozen_root) if frozen_root else Path(__file__).resolve().parents[1]
    return root / "assets" / "bunjang_template.xlsx"


def _xlsx_xml(root: ET.Element, name: str, namespace: str) -> ET.Element | None:
    return root.find(f"{{{namespace}}}{name}")


def _shared_text(node: ET.Element) -> str:
    return "".join(
        child.text or ""
        for child in node.iter(f"{{{_SPREADSHEET_NS}}}t")
    )


def _normalize_data_strings_as_shared_strings(path: Path) -> None:
    """Mirror Excel's sharedStrings representation for product-row text.

    Bunjang's bulk importer does not reliably recognize Openpyxl's inlineStr
    cells even though Excel displays the same text. Only data rows are changed,
    so the official template's headers, formatting and validation stay intact.
    """

    ET.register_namespace("", _SPREADSHEET_NS)
    rewritten = path.with_name(f".{path.name}.{uuid4().hex}.shared.tmp")
    try:
        with zipfile.ZipFile(path, "r") as source:
            names = set(source.namelist())
            shared_name = "xl/sharedStrings.xml"
            if shared_name in names:
                shared_root = ET.fromstring(source.read(shared_name))
                shared_items = list(
                    shared_root.findall(f"{{{_SPREADSHEET_NS}}}si")
                )
            else:
                shared_root = ET.Element(f"{{{_SPREADSHEET_NS}}}sst")
                shared_items = []
            shared_indexes = {
                _shared_text(item): index for index, item in enumerate(shared_items)
            }
            replacements: dict[str, bytes] = {}
            converted = 0
            shared_reference_count = 0
            worksheet_names = sorted(
                entry
                for entry in names
                if entry.startswith("xl/worksheets/") and entry.endswith(".xml")
            )
            for name in worksheet_names:
                root = ET.fromstring(source.read(name))
                changed = False
                for cell in root.iter(f"{{{_SPREADSHEET_NS}}}c"):
                    if cell.get("t") != "inlineStr":
                        continue
                    reference = str(cell.get("r") or "")
                    row_match = re.search(r"(\d+)$", reference)
                    if not row_match or int(row_match.group(1)) < DATA_START_ROW:
                        continue
                    inline = _xlsx_xml(cell, "is", _SPREADSHEET_NS)
                    if inline is None:
                        continue
                    text = _shared_text(inline)
                    index = shared_indexes.get(text)
                    if index is None:
                        index = len(shared_items)
                        item = ET.Element(f"{{{_SPREADSHEET_NS}}}si")
                        text_node = ET.SubElement(item, f"{{{_SPREADSHEET_NS}}}t")
                        if text != text.strip():
                            text_node.set(
                                "{http://www.w3.org/XML/1998/namespace}space", "preserve"
                            )
                        text_node.text = text
                        shared_items.append(item)
                        shared_indexes[text] = index
                    cell.remove(inline)
                    cell.set("t", "s")
                    value = ET.SubElement(cell, f"{{{_SPREADSHEET_NS}}}v")
                    value.text = str(index)
                    converted += 1
                    changed = True
                shared_reference_count += sum(
                    1
                    for cell in root.iter(f"{{{_SPREADSHEET_NS}}}c")
                    if cell.get("t") == "s"
                )
                if changed:
                    replacements[name] = ET.tostring(
                        root, encoding="utf-8", xml_declaration=True
                    )
            if not converted:
                raise RuntimeError("공유 문자열로 변환할 상품 데이터가 없습니다.")

            for child in list(shared_root):
                shared_root.remove(child)
            for item in shared_items:
                shared_root.append(item)
            # OOXML ``count`` is the total number of worksheet cells that
            # reference the shared-string table. ``uniqueCount`` is the number
            # of entries in the table. Repeated product values must therefore
            # increase only ``count``.
            shared_root.set("count", str(shared_reference_count))
            shared_root.set("uniqueCount", str(len(shared_items)))
            replacements[shared_name] = ET.tostring(
                shared_root, encoding="utf-8", xml_declaration=True
            )

            content_name = "[Content_Types].xml"
            content_root = ET.fromstring(source.read(content_name))
            if not any(
                override.get("PartName") == "/xl/sharedStrings.xml"
                for override in content_root.findall(
                    f"{{{_CONTENT_TYPES_NS}}}Override"
                )
            ):
                ET.SubElement(
                    content_root,
                    f"{{{_CONTENT_TYPES_NS}}}Override",
                    {
                        "PartName": "/xl/sharedStrings.xml",
                        "ContentType": _SHARED_STRINGS_CONTENT_TYPE,
                    },
                )
            ET.register_namespace("", _CONTENT_TYPES_NS)
            replacements[content_name] = ET.tostring(
                content_root, encoding="utf-8", xml_declaration=True
            )

            rels_name = "xl/_rels/workbook.xml.rels"
            rels_root = ET.fromstring(source.read(rels_name))
            relationships = rels_root.findall(f"{{{_PACKAGE_REL_NS}}}Relationship")
            if not any(rel.get("Type") == _SHARED_STRINGS_REL_TYPE for rel in relationships):
                used_ids = {str(rel.get("Id") or "") for rel in relationships}
                suffix = 1
                while f"rId{suffix}" in used_ids:
                    suffix += 1
                ET.SubElement(
                    rels_root,
                    f"{{{_PACKAGE_REL_NS}}}Relationship",
                    {
                        "Id": f"rId{suffix}",
                        "Type": _SHARED_STRINGS_REL_TYPE,
                        "Target": "sharedStrings.xml",
                    },
                )
            ET.register_namespace("", _PACKAGE_REL_NS)
            replacements[rels_name] = ET.tostring(
                rels_root, encoding="utf-8", xml_declaration=True
            )

            with zipfile.ZipFile(rewritten, "w", compression=zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    target.writestr(info, replacements.get(info.filename, source.read(info)))
                if shared_name not in names:
                    target.writestr(shared_name, replacements[shared_name])
        os.replace(rewritten, path)
    finally:
        if rewritten.exists():
            rewritten.unlink()


def export_bunjang_excel(
    products: Iterable[ProductItem | dict[str, Any]],
    output_path: str | Path,
    *,
    selected_product_ids: Iterable[str] | None = None,
    template_path: str | Path | None = None,
    prefer_studio_images: bool = True,
    progress_callback: Callable[[int], None] | None = None,
) -> Path:
    """Write products at official A:AI positions from row 6 onward."""

    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - runtime packaging
        raise RuntimeError("엑셀 내보내기에는 openpyxl 패키지가 필요합니다.") from exc

    selected_ids = (
        {str(product_id) for product_id in selected_product_ids}
        if selected_product_ids is not None
        else None
    )
    rows = [
        product
        for product in products
        if selected_ids is None or _product_id(product) in selected_ids
    ]
    if not rows:
        raise ValueError("엑셀로 내보낼 상품이 없습니다.")
    destination = Path(output_path).expanduser().resolve()
    if destination.suffix.casefold() != ".xlsx":
        destination = destination.with_suffix(".xlsx")
    destination.parent.mkdir(parents=True, exist_ok=True)

    template = (
        Path(template_path).expanduser().resolve()
        if template_path
        else default_template_path()
    )
    if not template.is_file():
        raise FileNotFoundError(f"번개장터 공식 엑셀 템플릿을 찾을 수 없습니다: {template}")
    workbook = load_workbook(template)
    temporary = destination.with_name(f".{destination.stem}.{uuid4().hex}.tmp.xlsx")
    try:
        sheet = workbook.active
        size_options = template_size_options(sheet)
        # 공식 헤더와 예시 상품인 1~5행은 손대지 않고 기존 실제 상품 값만 지운다.
        for old_row in sheet.iter_rows(
            min_row=DATA_START_ROW,
            max_row=max(DATA_START_ROW, sheet.max_row),
            min_col=1,
            max_col=max(OFFICIAL_COLUMN_COUNT, sheet.max_column),
        ):
            for cell in old_row:
                cell.value = None

        for offset, product in enumerate(rows):
            row_number = DATA_START_ROW + offset
            if offset:
                _copy_row_style(sheet, DATA_START_ROW, row_number)
            try:
                values = _official_row(
                    product, prefer_studio_images=prefer_studio_images, size_options=size_options
                )
            except ValueError as exc:
                raise ValueError(f"상품 {offset + 1} ({_value(product, 'title', '')}): {exc}") from exc
            for column in range(1, OFFICIAL_COLUMN_COUNT + 1):
                value = values.get(column)
                sheet.cell(row_number, column).value = None if value == "" else value
            sheet.cell(row_number, OFFICIAL_COLUMNS["price"]).number_format = "#,##0"
            sheet.cell(row_number, OFFICIAL_COLUMNS["shipping_fee"]).number_format = "#,##0"
            sheet.cell(row_number, OFFICIAL_COLUMNS["quantity"]).number_format = "0"
            if progress_callback:
                progress_callback(int((offset + 1) / max(1, len(rows)) * 90))

        last_output_row = max(HEADER_ROW_COUNT, DATA_START_ROW + len(rows) - 1)
        if sheet.max_row > last_output_row:
            sheet.delete_rows(
                last_output_row + 1,
                sheet.max_row - last_output_row,
            )

        workbook.save(temporary)
        _normalize_data_strings_as_shared_strings(temporary)
        os.replace(temporary, destination)
    finally:
        workbook.close()
        if temporary.exists():
            temporary.unlink()
    if progress_callback:
        progress_callback(100)
    return destination
