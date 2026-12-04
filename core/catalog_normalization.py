from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from core.models import ProductItem


_GARMENT_CORE_NOUNS = (
    "원피스", "드레스", "스커트", "치마", "블라우스", "셔츠", "남방", "코트", "패딩",
    "다운", "자켓", "재킷", "블레이저", "점퍼", "바람막이", "가디건", "카디건",
    "후드티", "후드집업", "맨투맨", "스웨터", "티셔츠", "반팔", "긴팔", "바지",
    "팬츠", "슬랙스", "청바지", "조거", "레깅스", "반바지", "쇼츠", "우주복",
    "바디수트", "롬퍼", "조끼", "점프수트", "오버롤", "셋업", "정장", "수트",
    "트레이닝복", "민소매", "나시",
)
_SIZE_EXEMPT_TERMS = (
    "가방", "백팩", "크로스백", "숄더백", "토트백", "클러치", "지갑", "캐리어", "보스턴백",
    "모자", "볼캡", "비니", "버킷햇", "목도리", "머플러", "넥워머", "스카프", "숄",
    "넥타이", "벨트", "밸트", "장갑", "안경", "선글라스", "시계", "주얼리", "쥬얼리",
    "목걸이", "반지", "팔찌", "귀걸이", "피어싱", "브로치", "양말", "스타킹", "우산",
    "양산", "키링", "키케이스", "액세서리", "악세사리", "패션잡화",
)
_UNKNOWN_SIZE_VALUES = {"", "확인 필요", "확인바람", "미확인", "미상", "기타", "free", "one size", "onesize"}


def is_size_exempt_category(category: object, *, category_id: int | None = None) -> bool:
    if category_id is not None:
        try:
            code = int(category_id)
            if str(code).startswith(("430", "400", "421", "422")) or 500116002 <= code <= 500116006:
                return True
        except (TypeError, ValueError):
            pass
    text = str(category or "").casefold()
    if any(term.casefold() in text for term in _GARMENT_CORE_NOUNS) or any(
        term in text for term in ("신발", "운동화", "스니커", "부츠", "구두", "샌들", "로퍼")
    ):
        return False
    return any(term.casefold() in text for term in _SIZE_EXEMPT_TERMS)


_AUDIENCE_PREFIX_RE = re.compile(r"^(?:여주니어|남주니어|주니어|베이비|여아|남아|키즈|아동|유아)\s*", re.I)
_KIDS_MASK_RE = re.compile(
    r"\b(?:KID\s*(?:MOHAIR|SKIN|LEATHER)|BABY\s*(?:ALPACA|CASHMERE|LAMBSWOOL)|BOYFRIEND|GIRLFRIEND)\b|"
    r"키드\s*(?:모헤어|스킨)|베이비\s*(?:알파카|캐시미어)|보이프렌드", re.I
)
_ADULT_BRANDS = (
    "우영미", "wooyoungmi", "마르지엘라", "메종마르지엘라", "maison margiela", "솔리드옴므",
    "solid homme", "시스템옴므", "system homme", "타임옴므", "time homme", "아크네스튜디오",
    "acne studios", "아워레가시", "our legacy", "스톤아일랜드", "stone island", "릭오웬스",
    "rick owens", "준지", "juun.j", "아미", "ami", "아페쎄", "a.p.c.", "메종키츠네",
    "maison kitsune", "톰브라운", "thom browne", "슈프림", "supreme", "스투시", "stussy",
    "팔라스", "palace", "엔지니어드가먼츠", "니들스", "비즈빔",
)


def enforce_audience_guardrail(
    gender_target: object, category: object, *, brand: object = "", size: object = "",
    evidence: Iterable[object] = (), measurements: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Correct unsupported KIDS classifications while preserving explicit label evidence."""
    target = str(getattr(gender_target, "value", gender_target) or "MEN").upper().strip()
    category_text = str(category or "").strip()
    evidence_text = " ".join(str(item or "") for item in evidence)
    combined = _KIDS_MASK_RE.sub(" ", f"{brand} {size} {evidence_text}").upper()
    explicit_kids = bool(re.search(
        r"\b(?:KIDS?|JUNIOR|BABY|TODDLER|INFANT|BOYS?|GIRLS?|YOUTH)\b|"
        r"남아|여아|유아|베이비|주니어|아동|키즈|신생아|"
        r"\b\d{1,2}\s*(?:개월|세|MONTHS?|MOS?|YEARS?|YRS?)\b|"
        r"\b(?:12M|18M|24M|[2-6]T|\d{1,2}-\d{1,2}Y)\b|"
        r"\b(?:S|M|L|XL)\s*\(\s*(?:7|8|10|12|14|16|18|20)(?:\s*[-~]\s*\d{1,2})?\s*\)|"
        r"(?<!\d)(?:100|110|120|130|140|150|155)\s*CM\b|"
        r"(?<!\d)(?:120|130|140|150)(?!\d)", combined, re.I
    ))
    if explicit_kids:
        if target == "KIDS":
            return target, category_text
        # Label-level age/range is authoritative when a model chose an adult audience.
        target = "KIDS"
        return target, category_text

    adult_brand = any(term.casefold() in f"{brand} {evidence_text}".casefold() for term in _ADULT_BRANDS)
    size_text = str(size or "").strip().upper()
    women_numeric_size = size_text in {"55", "66", "77", "88"}
    adult_size = bool(re.fullmatch(r"(?:EU|IT|FR)?\s*(?:44|46|48|50|52|54|56)", size_text))
    adult_size |= bool(re.fullmatch(r"(?:85|90|95|100|105|110|115|55|66|77|88)", size_text))
    adult_size |= bool(re.fullmatch(r"(?:2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|FREE|\d{2})", size_text))
    adult_size |= bool(re.fullmatch(r"(?:24|25|26|27|28|29|30|31|32|33|34|35|36|37|38|39|40|41|42|43|44)(?:\s*(?:INCH|인치|[\"″]))?", size_text))
    adult_body = bool(re.search(r"\b(?:16\d|17\d|18\d)\s*CM\b|\b\d{2,3}-\d{2,3}-1[6-9]\d\b", combined))
    measurements = measurements or {}
    adult_measure = False
    for key, threshold in (("shoulder_cm", 41), ("chest_cm", 48), ("waist_cm", 36),
                           ("shoulder", 41), ("chest", 48), ("waist", 36)):
        try:
            adult_measure |= float(measurements.get(key) or 0) >= threshold
        except (TypeError, ValueError):
            continue
    women_explicit = bool(re.search(r"\b(?:WOMEN|WOMENS|WOMEN'S|FEMME|DONNA|LADIES|LADY|FEMALE)\b|여성|숙녀", combined, re.I))
    men_explicit = bool(re.search(r"\b(?:MENS|MEN'S|MEN|HOMME|UOMO|MALE|GENTS)\b|남성|신사", combined, re.I))
    unisex_explicit = bool(re.search(r"\bUNISEX\b|남녀공용", combined, re.I))
    women_item = any(term in category_text for term in ("원피스", "스커트", "치마", "블라우스"))
    men_brand = any(term in f"{brand} {evidence_text}".casefold() for term in ("우영미", "wooyoungmi", "솔리드옴므", "solid homme", "homme", "uomo"))
    if target != "KIDS":
        if women_explicit:
            return "WOMEN", category_text
        if unisex_explicit:
            return "UNISEX", category_text
        if men_explicit or men_brand:
            return "MEN", category_text
        if women_numeric_size:
            return "WOMEN", category_text
    if target == "KIDS" and (adult_brand or adult_size or adult_body or adult_measure or women_explicit or men_explicit or unisex_explicit or women_item):
        target = "WOMEN" if women_explicit or women_numeric_size or (women_item and not men_explicit) else "UNISEX" if unisex_explicit else "MEN"
        if men_brand:
            target = "MEN"
        category_text = _AUDIENCE_PREFIX_RE.sub("", category_text).strip() or "기타"
    elif target not in {"KIDS", "MEN", "WOMEN", "UNISEX"}:
        target = "WOMEN" if women_explicit or women_item else "MEN" if men_explicit or men_brand else "UNISEX" if unisex_explicit else "MEN"
    elif women_item and target in {"MEN", "UNISEX"} and not men_explicit:
        target = "WOMEN"
    return target, category_text

_BRAND_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("DAKS", "닥스", "다크스"), "닥스 / DAKS"),
    (("DYNAFIT", "다이나핏", "다이나피트"), "다이나핏 / DYNAFIT"),
    (("HAZZYS", "HAZZY'S", "헤지스", "헤찌스", "하찌스"), "헤지스 / HAZZYS"),
    (
        ("TOMMYHILFIGER", "TOMMY HILFIGER", "타미힐피거", "톰미힐피거"),
        "타미 힐피거 / TOMMY HILFIGER",
    ),
    (("LACOSTE", "라코스테"), "라코스테 / LACOSTE"),
    (("NEW BALANCE", "NEWBALANCE", "뉴발란스"), "뉴발란스 / NEW BALANCE"),
    (("JUSTFIT", "JUST FIT", "저스트핏"), "저스트핏 / JUSTFIT"),
)


def _brand_key(value: object) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(value or "")).casefold()


def canonical_brand(value: object, evidence: Iterable[object] = ()) -> str:
    raw = str(value or "").strip()
    # A confirmed image identity must not be replaced by a brand mentioned in
    # styling suggestions or OCR care-label text.
    sources = [raw, *raw.split("/")] if raw else [str(item or "") for item in evidence]
    for source in sources:
        compact = _brand_key(source)
        for aliases, canonical in _BRAND_ALIASES:
            if any(_brand_key(alias) == compact for alias in aliases) or compact == _brand_key(canonical):
                return canonical
    return raw


_BODY_MEASUREMENT_RE = re.compile(
    r"(?<!\d)\d{2,3}\s*[-–]\s*(?:\d{2,3}\s*[-–]\s*)?1[4-9]\d(?!\d)"
)
_THREE_PART_BODY_SIZE_RE = re.compile(
    r"(?<!\d)(\d{2,3})\s*[-–]\s*\d{2,3}\s*[-–]\s*1[4-9]\d(?!\d)"
)
_WAIST_LABEL_RE = re.compile(
    r"(?:허리\s*(?:둘레)?|waist)\s*[:：]?\s*(\d{2,3}(?:[.,]\d+)?)\s*(?:cm|센티미터)?",
    re.IGNORECASE,
)
_BOTTOM_CATEGORY_TERMS = (
    "하의", "바지", "팬츠", "슬랙스", "데님", "청바지", "레깅스",
    "반바지", "쇼츠", "trouser", "pants", "jean",
)


def _is_bottom_category(category: object) -> bool:
    text = str(category or "").casefold()
    return any(term in text for term in _BOTTOM_CATEGORY_TERMS)


def _waist_cm_to_inches(value: str | float) -> str | None:
    try:
        centimeters = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if not 50 <= centimeters <= 130:
        return None
    return str(int(centimeters / 2.54 + 0.5))


def normalize_size(
    value: object,
    *,
    evidence: Iterable[object] = (),
    current: object = "",
    category: object = "",
) -> str:
    raw = re.sub(r"\s+", " ", str(value or "").strip())
    evidence = list(evidence)
    if is_size_exempt_category(category) and raw.casefold() in _UNKNOWN_SIZE_VALUES:
        return "Free"
    evidence_text = " ".join(str(item or "") for item in evidence).upper()
    current_text = str(current or "").strip().upper()
    if _is_bottom_category(category) and not re.search(
        r"\d+(?:[.,]\d+)?\s*(?:INCH|인치|[\"″])", raw, re.IGNORECASE
    ):
        waist_match = _WAIST_LABEL_RE.search(raw)
        if waist_match:
            converted = _waist_cm_to_inches(waist_match.group(1))
            if converted:
                return converted
        cm_match = re.fullmatch(
            r"(?:SIZE\s*[:：]?\s*)?(\d{2,3}(?:[.,]\d+)?)\s*(?:CM|센티미터)",
            raw,
            re.IGNORECASE,
        )
        if cm_match:
            converted = _waist_cm_to_inches(cm_match.group(1))
            if converted:
                return converted
        plain_numeric = re.fullmatch(r"(?:SIZE\s*[:：]?\s*)?(\d{2,3})", raw, re.IGNORECASE)
        evidence_waist = _WAIST_LABEL_RE.search(evidence_text)
        inferred_body_size = next(
            (
                int((int(match.group(1)) + 2.5) // 5 * 5)
                for text in [raw, *[str(item or "") for item in evidence]]
                if (match := _THREE_PART_BODY_SIZE_RE.search(text))
            ),
            None,
        )
        explicit_cm_in_evidence = (
            re.search(rf"(?<!\d){int(plain_numeric.group(1))}(?:[.,]0+)?\s*(?:CM|센티미터)", evidence_text)
            if plain_numeric
            else None
        )
        if plain_numeric:
            number = int(plain_numeric.group(1))
            if evidence_waist and number == int(float(evidence_waist.group(1).replace(",", "."))):
                converted = _waist_cm_to_inches(evidence_waist.group(1))
                if converted:
                    return converted
            elif inferred_body_size is None and explicit_cm_in_evidence and 50 <= number <= 130:
                converted = _waist_cm_to_inches(number)
                if converted:
                    return converted
        elif evidence_waist and raw.casefold() in {"", "확인 필요", "미확인", "unknown"}:
            converted = _waist_cm_to_inches(evidence_waist.group(1))
            if converted:
                return converted
    # Body measurements (bust-waist-height) are not retail sizes. Prefer an
    # explicitly labelled size anywhere on the labels, regardless of order.
    body = r"(?<!\d)\d{2,3}\s*[-–]\s*(?:\d{2,3}\s*[-–]\s*)?1[4-9]\d(?!\d)"
    body_texts = [text for text in [raw, *[str(item or "") for item in evidence]] if re.search(body, text)]
    if body_texts:
        candidates = re.sub(body, " ", raw.upper() + " " + evidence_text)
        explicit = re.search(
            r"(?:SIZE|사이즈|호칭)\s*[:：]?\s*(2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|\d{1,3})(?![A-Z0-9-])",
            candidates,
        )
        standalone = re.fullmatch(r"\s*(2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|44|55|66|77|88|90|95|100|105|110)\s*", re.sub(body, "", raw.upper()).strip(" /(),"))
        if explicit or standalone:
            return (explicit or standalone).group(1)
        for item in evidence:
            for line in str(item or "").splitlines():
                match = re.fullmatch(r"\s*(XXS|XS|S|M|L|XL|2XL|3XL|44|55|66|77|88|90|95|100|105|110)\s*", line.upper())
                if match:
                    return match.group(1)
        for body_text in body_texts:
            body_size = _THREE_PART_BODY_SIZE_RE.search(body_text)
            if body_size:
                circumference = int(body_size.group(1))
                if 60 <= circumference <= 130:
                    return str(int((circumference + 2.5) // 5 * 5))
        return "확인 필요"
    if not raw or raw.casefold() in {
        "free", "f", "프리", "프리사이즈", "free size", "freesize",
        "one size", "onesize", "무관", "unknown", "none",
    }:
        return "Free"
    upper = raw.upper().replace("２", "2")
    if "2XL" in current_text or re.search(r"(?<![A-Z0-9])2XL(?![A-Z0-9])", evidence_text):
        if upper in {"XXL", "2XL", "2 XL"}:
            return "2XL"
    alpha = re.search(
        r"(?<![A-Z0-9])(3XL|XXXL|2XL|XXL|XL|L|M|S|XS|XXS)(?![A-Z0-9])",
        upper,
    )
    if alpha:
        token = alpha.group(1)
        return "2XL" if token == "2XL" else token
    numeric = re.fullmatch(r"(?:SIZE\s*[:：]?\s*)?(\d{1,3})(?:\s*(?:INCH|인치|[\"″]))?", upper)
    if numeric:
        number = numeric.group(1)
        if number == "2" and re.search(r"\bI\s*AM\s*I\s*2\b", evidence_text):
            independent_size = re.search(
                r"(?:SIZE|사이즈)\s*[:：]?\s*2(?:\D|$)", evidence_text
            )
            if independent_size is None:
                return "Free"
        return number
    return raw


def _merge_text_phrase(original: object, generated: object) -> str:
    fixed = str(original or "").strip()
    suggestion = str(generated or "").strip()
    if not fixed:
        return suggestion
    if not suggestion or fixed.casefold() in suggestion.casefold():
        return suggestion or fixed
    return f"{fixed} {suggestion}".strip()


def _merge_list(original: object, generated: object) -> list[str]:
    def values(source: object) -> list[str]:
        if isinstance(source, str):
            return [part for part in re.split(r"[,\s]+", source) if part]
        if isinstance(source, Iterable):
            return [str(part).strip() for part in source if str(part).strip()]
        return []

    merged: list[str] = []
    seen: set[str] = set()
    for item in [*values(original), *values(generated)]:
        key = item.lstrip("#").casefold()
        if key and key not in seen:
            merged.append(item.lstrip("#"))
            seen.add(key)
    return merged


def constrain_ai_updates(
    product: ProductItem,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Keep user edits authoritative while allowing additive AI suggestions."""

    constrained = dict(updates)
    # Regenerate descriptions as one coherent listing; merging retained stale
    # AI prose. Manually authored descriptions remain protected verbatim.
    additive_text = {"title", "seo_title"}
    additive_lists = {"hashtags", "features", "search_keywords"}
    for field_name in product.manual_fields:
        if not hasattr(product, field_name):
            continue
        current = getattr(product, field_name)
        if field_name in additive_text:
            constrained[field_name] = _merge_text_phrase(
                current, constrained.get(field_name)
            )
        elif field_name in additive_lists:
            constrained[field_name] = _merge_list(
                current, constrained.get(field_name)
            )
        else:
            constrained[field_name] = current
    evidence = [*product.ocr_texts, *(updates.get("ocr_texts") or [])]
    if "brand" not in product.manual_fields:
        constrained["brand"] = canonical_brand(
            constrained.get("brand", product.brand)
        )
    if "size" not in product.manual_fields:
        constrained["size"] = normalize_size(
            constrained.get("size") or product.size,
            evidence=evidence,
            current=product.size,
            category=constrained.get("category") or product.category,
        )
    if not {"gender_target", "category"}.intersection(product.manual_fields):
        target, category = enforce_audience_guardrail(
            constrained.get("gender_target", product.gender_target),
            constrained.get("category", product.category),
            brand=constrained.get("brand", product.brand),
            size=constrained.get("size", product.size), evidence=evidence,
            measurements=constrained.get("estimated_measurements", product.estimated_measurements),
        )
        if "gender_target" not in product.manual_fields:
            constrained["gender_target"] = target
        if "category" not in product.manual_fields:
            constrained["category"] = category
    return constrained


def synchronize_product_text(product: ProductItem) -> None:
    """Apply canonical spelling and keep the visible/exported size prefix aligned."""

    if "brand" not in product.manual_fields:
        product.brand = canonical_brand(product.brand)
    if "size" not in product.manual_fields:
        product.size = normalize_size(
            product.size,
            evidence=product.ocr_texts,
            current=product.size,
            category=product.category,
        )
    base_title = (product.title or product.seo_title).strip()
    base_title = re.sub(r"^\s*\[[^\]]*\]\s*", "", base_title).strip()
    if not base_title:
        base_title = " ".join(
            part for part in (product.brand, product.category) if part
        ).strip() or "중고 의류"
    replacements = {
        "다크스": "닥스",
        "하찌스": "헤지스",
        "헤찌스": "헤지스",
        "톰미 힐피거": "타미 힐피거",
        "톰미힐피거": "타미 힐피거",
    }
    for wrong, correct in replacements.items():
        if "title" not in product.manual_fields:
            base_title = base_title.replace(wrong, correct)
        if "description" not in product.manual_fields:
            product.description = product.description.replace(wrong, correct)
    if is_size_exempt_category(product.category) and product.size.casefold() in _UNKNOWN_SIZE_VALUES:
        title = base_title[:40].strip()
    else:
        title = f"[{product.size}] {base_title}"[:40].strip()
    product.title = title
    product.seo_title = title


DEFAULT_LUXURY_BRANDS: tuple[str, ...] = (
    "버버리", "BURBERRY",
    "구찌", "GUCCI",
    "프라다", "PRADA",
    "루이비통", "LOUIS VUITTON",
    "샤넬", "CHANEL",
    "몽클레르", "몽클레어", "MONCLER",
    "스톤아일랜드", "STONE ISLAND",
    "톰브라운", "THOM BROWNE",
    "발렌시아가", "BALENCIAGA",
    "입생로랑", "생로랑", "SAINT LAURENT", "YSL",
    "페라가모", "FERRAGAMO", "SALVATORE FERRAGAMO",
    "아르마니", "조르지오아르마니", "엠포리오아르마니", "ARMANI", "GIORGIO ARMANI", "EMPORIO ARMANI",
    "디올", "크리스찬디올", "DIOR", "CHRISTIAN DIOR",
    "에르메스", "HERMES",
    "펜디", "FENDI",
    "보테가베네타", "BOTTEGA VENETA",
    "셀린느", "CELINE",
    "로에베", "LOEWE",
    "지방시", "GIVENCHY",
    "발렌티노", "VALENTINO",
    "메종마르지엘라", "마르지엘라", "MAISON MARGIELA",
    "아크네스튜디오", "ACNE STUDIOS",
)


def is_luxury_brand(brand: object, custom_brands: Iterable[str] | None = None) -> bool:
    raw = str(brand or "").strip()
    target = _brand_key(raw)
    if not target:
        return False
    segments = {_brand_key(part) for part in re.split(r"[/()|,]+", raw) if _brand_key(part)}
    words = {_brand_key(word) for word in re.findall(r"[0-9A-Za-z]+|[가-힣]+", raw) if _brand_key(word)}
    pool = list(custom_brands) if custom_brands is not None else list(DEFAULT_LUXURY_BRANDS)
    for candidate in pool:
        key = _brand_key(candidate)
        if not key:
            continue
        if key == target or key in segments or key in words:
            return True
        if len(key) >= (2 if re.search(r"[가-힣]", key) else 5) and key in target:
            return True
    return False


__all__ = [
    "DEFAULT_LUXURY_BRANDS",
    "canonical_brand",
    "constrain_ai_updates",
    "is_luxury_brand",
    "is_size_exempt_category",
    "enforce_audience_guardrail",
    "normalize_size",
    "synchronize_product_text",
]
