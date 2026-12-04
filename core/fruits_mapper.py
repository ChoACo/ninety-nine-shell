"""Translate grouped Bunjang products into the captured FruitsFamily form options."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping

from core.catalog_normalization import canonical_brand
from core.models import ProductItem, SHOT_TYPE_PRIORITY, normalize_image_type

_ROOT = Path(__file__).resolve().parent.parent
_DYNAMIC_DOM_PATH = _ROOT / "fruits_dynamic_dom.json"

# These labels and RGB values are copied from the static upload DOM snapshot.
FRUITS_COLORS: dict[int, tuple[str, tuple[int, int, int] | None]] = {
    1: ("블랙", (0, 0, 0)), 2: ("화이트", (255, 255, 255)),
    3: ("베이지", (248, 235, 203)), 4: ("브라운", (174, 105, 41)),
    5: ("레드", (255, 67, 51)), 6: ("핑크", (255, 0, 255)),
    7: ("그레이", (134, 134, 134)), 8: ("그린", (32, 206, 102)),
    9: ("블루", (0, 71, 255)), 10: ("네이비", (40, 57, 146)),
    11: ("옐로우", (255, 193, 7)), 12: ("퍼플", (102, 0, 128)),
    13: ("오렌지", (255, 132, 63)), 14: ("카키", (125, 123, 82)),
    15: ("민트", (132, 238, 206)), 16: ("라벤더", (231, 214, 242)),
    17: ("와인", (193, 13, 121)), 18: ("스카이 블루", (24, 160, 251)),
    19: ("아이보리", (247, 244, 238)), 20: ("차콜", (59, 72, 81)),
    21: ("골드", None), 22: ("실버", None),
}
_COLOR_ALIASES = {
    1: ("black", "검정", "검은색", "흑청", "오프블랙"), 2: ("white", "흰색", "오프화이트", "백색"),
    3: ("beige", "크림", "cream", "오트밀", "샌드베이지", "에크루"), 4: ("brown", "브라운", "카멜", "모카", "코코아", "밤색"),
    5: ("red", "빨강"), 6: ("pink", "핑크"), 7: ("gray", "grey", "회색", "멜란지", "애쉬그레이", "라이트그레이"),
    8: ("green", "초록", "포레스트", "세이지", "딥그린"), 9: ("blue", "파랑", "중청", "진청", "코발트", "로얄블루"), 10: ("navy", "남색", "인디고", "곤색", "다크네이비", "미드나잇"),
    11: ("yellow", "노랑", "머스타드", "버터", "레몬"), 12: ("purple", "보라"), 13: ("orange", "주황", "코랄", "살몬", "테라코타", "피치"),
    14: ("khaki", "올리브", "국방색", "아미그린"), 15: ("mint", "청록", "터쿼이즈", "아쿠아", "틸"), 16: ("lavender", "연보라", "라일락"), 17: ("wine", "버건디", "마룬", "자주", "보르도"),
    18: ("sky blue", "스카이블루", "소라", "하늘색", "라이트블루", "연청"), 19: ("ivory", "미색", "내추럴"), 20: ("charcoal", "차콜그레이", "다크그레이", "먹색", "진회색"),
    21: ("gold",), 22: ("silver",),
}
_SIZE_OPTIONS = frozenset({"OS", "1", "2", "3", "4", "5", "XXS", "XS", "S", "M",
                           "L", "XL", "XXL", "3XL", "4XL"})
_SIZE_ALIASES = {"FREE": "OS", "F": "OS", "프리": "OS", "프리사이즈": "OS",
                 "ONE SIZE": "OS", "2XS": "XXS", "XXL": "XXL", "2XL": "XXL"}

# Source category wording -> a form category/subcategory that exists in the DOM.
_CATEGORY_RULES = (
    (("패딩", "다운"), "아우터", "패딩"),
    (("코트",), "아우터", "코트"),
    (("자켓", "재킷", "점퍼", "바람막이", "블레이저", "플리스", "가죽", "아우터", "져지"), "아우터", None),
    (("후드",), "상의", "후드티"),
    (("맨투맨",), "상의", "맨투맨"),
    (("니트", "스웨터"), "상의", "니트"),
    (("셔츠", "블라우스"), "상의", None),
    (("가디건",), "상의", "가디건"),
    (("티셔츠", "티", "상의"), "상의", None),
    (("데님", "청바지", "슬랙스", "트레이닝", "팬츠", "바지", "반바지", "하의"), "하의", None),
    (("치마", "스커트"), "치마", None),
    (("원피스", "드레스"), "원피스", None),
    (("신발", "운동화", "스니커", "부츠", "구두"), "신발", None),
    (("가방", "백팩"), "가방", None),
    (("모자", "캡", "비니"), "모자", None),
    (("잡화", "액세서리", "악세사리", "안경", "지갑", "벨트", "머플러"), "액세서리", None),
    (("주얼리", "목걸이", "반지", "팔찌", "귀걸이", "시계"), "주얼리", None),
    (("향수",), "향수", None),
    (("라이프", "가구", "카메라", "책", "소품"), "라이프", None),
    (("굿즈", "피규어"), "굿즈", None),
)
_SUBCATEGORY_MATCHES = {
    "바람막이": "바람막이", "자켓": "자켓", "재킷": "자켓", "점퍼": "후드집업",
    "코트": "코트", "패딩": "패딩", "후드": "후드티", "맨투맨": "맨투맨",
    "니트": "니트", "스웨터": "니트", "셔츠": "셔츠", "블라우스": "블라우스",
    "가디건": "가디건", "반팔": "반팔 티셔츠", "긴팔": "긴팔 티셔츠",
    "데님": "데님팬츠", "청바지": "데님팬츠", "슬랙스": "슬랙스", "반바지": "반바지",
    "트레이닝": "트랙팬츠", "조거": "조거팬츠", "스니커": "스니커즈", "운동화": "스니커즈",
    "캡": "캡", "비니": "비니", "백팩": "백팩",
}
_MEASUREMENT_ALIASES = {
    "shoulder": ("shoulder", "shoulder_width", "어깨", "어깨너비"),
    "chest": ("chest", "chest_width", "가슴", "가슴단면"),
    "sleeve": ("sleeve", "sleeve_length", "소매", "소매길이"),
    "length": ("length", "총장", "기장"),
    "waist": ("waist", "허리", "허리단면"),
    "hip": ("hip", "hips", "엉덩이", "엉덩이단면"),
    "thigh": ("thigh", "허벅지", "허벅지단면"),
    "rise": ("rise", "밑위"), "hem": ("hem", "밑단", "밑단단면"),
}


def _dynamic_options() -> dict[str, Any]:
    try:
        bundled = getattr(sys, "_MEIPASS", None)
        paths = ([Path(bundled) / "fruits_dynamic_dom.json"] if bundled else []) + [_DYNAMIC_DOM_PATH]
        data = json.loads(next(path for path in paths if path.is_file()).read_text(encoding="utf-8"))
        return data.get("genders", {})
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_fruits_photos(product: ProductItem, studio_images: Mapping[str, str] | None = None) -> list[str]:
    """Order the front photo first, then shot priority; prefer existing studio paths."""
    mapping = studio_images or {}
    images = [image for image in product.images if image.path]
    main = product.main_image
    ordered = sorted(enumerate(images), key=lambda pair: (
        0 if pair[1].path == main else 1,
        SHOT_TYPE_PRIORITY.get(normalize_image_type(pair[1].image_type).value, 99),
        pair[0],
    ))
    resolved: list[str] = []
    seen: set[str] = set()
    for _, image in ordered:
        original = str(Path(image.path).expanduser().resolve())
        candidate = mapping.get(image.path) or mapping.get(original) or original
        candidate_path = Path(candidate).expanduser()
        if not candidate_path.is_file():
            candidate_path = Path(original)
        photo = str(candidate_path.resolve())
        if photo not in seen:
            resolved.append(photo)
            seen.add(photo)
        if len(resolved) == 10:
            break
    return resolved


def _gender(product: ProductItem) -> tuple[str, list[str]]:
    value = str(product.gender_target or "").upper().strip()
    if value == "KIDS":
        return "", ["후루츠패밀리 폼에 아동 성별 옵션이 없어 수동 확인이 필요합니다."]
    text = " ".join(str(v or "") for v in (product.category, product.title, product.seo_title)).casefold()
    if value == "WOMEN" or (value == "UNISEX" and any(k in text for k in ("원피스", "스커트", "치마", "블라우스"))):
        return "여성", []
    if value in {"MEN", "UNISEX"}:
        return "남성", []
    return "", ["성별 값을 후루츠패밀리 옵션으로 확정할 수 없습니다."]


def _category(product: ProductItem, gender: str) -> tuple[str, str, list[str]]:
    primary = str(product.category or "").strip()
    fallbacks = [str(v or "").strip() for v in (
        product.title, product.seo_title, product.search_keywords, product.hashtags, product.description
    ) if str(v or "").strip()]
    useful_primary = primary.casefold() not in {"", "기타", "미분류", "unknown"}
    search_texts = [primary] + fallbacks if useful_primary else fallbacks
    lowered = " ".join(search_texts).casefold()
    # A valid primary top-level category is authoritative; secondary copy may only
    # refine its subcategory and cannot redirect the product to a styling item.
    locked_category = next((cat for cat in ("아우터", "상의", "하의", "원피스", "치마", "가방", "모자", "액세서리", "주얼리", "신발", "향수", "라이프", "굿즈") if cat in primary), None) if useful_primary else None
    selected: tuple[str, str | None] | None = None
    rules = (
        (("후드집업", "후드 집업"), "아우터", "후드집업"),
        (("청자켓", "데님자켓", "트러커"), "아우터", "데님자켓"),
        (("가죽자켓", "레더자켓", "라이더자켓", "무스탕"), "아우터", "가죽자켓"),
        (("블레이저", "테일러드"), "아우터", "블레이저"),
        (("플리스", "후리스", "보아", "셰르파", "쉐르파"), "아우터", "플리스"),
        (("블루종", "봄버", "항공점퍼", "스타디움"), "아우터", "봄버/블루종"),
        (("조끼", "베스트"), "아우터", "베스트"),
        (("셋업", "수트", "정장"), "아우터", "셋업"),
        (("져지", "트랙탑"), "아우터", "져지 "),
        (("패딩", "다운"), "아우터", "패딩"), (("코트",), "아우터", "코트"),
        (("자켓", "재킷", "점퍼", "바람막이", "아우터"), "아우터", None),
        (("후드티",), "상의", "후드티"), (("맨투맨", "스웨트셔츠"), "상의", "맨투맨"),
        (("후드",), "상의", "후드티"),
        (("니트", "스웨터"), "상의", "니트"), (("블라우스",), "상의", "블라우스"),
        (("셔츠", "남방"), "상의", "셔츠"), (("가디건",), "상의", "가디건"),
        (("슬리브리스", "민소매", "나시"), "상의", "민소매 티셔츠"),
        (("긴팔", "롱슬리브"), "상의", "긴팔 티셔츠"),
        (("반팔", "티셔츠", "상의", "티"), "상의", "반팔 티셔츠"),
        (("점프수트", "오버롤"), "하의", "점프수트"),
        (("레깅스",), "하의", "레깅스"), (("데님팬츠", "청바지", "데님"), "하의", "데님팬츠"),
        (("면바지", "코튼", "치노"), "하의", "코튼팬츠"), (("카고",), "하의", "카고팬츠"),
        (("스웨트팬츠", "스웻팬츠"), "하의", "스웨트팬츠"),
        (("트레이닝", "트랙팬츠"), "하의", "트랙팬츠"), (("조거",), "하의", "조거팬츠"),
        (("슬랙스",), "하의", "슬랙스"), (("반바지", "쇼츠"), "하의", "반바지"),
        (("롱원피스", "롱 원피스", "맥시원피스", "맥시 원피스"), "원피스", "롱 원피스"),
        (("미니원피스", "미니 원피스"), "원피스", "미니 원피스"), (("원피스", "드레스"), "원피스", "미디 원피스"),
        (("롱스커트", "롱 스커트", "맥시스커트"), "치마", "롱 스커트"),
        (("미니스커트", "미니 스커트"), "치마", "미니 스커트"), (("스커트", "치마"), "치마", "미디 스커트"),
        (("백팩",), "가방", "백팩"), (("크로스백",), "가방", "크로스백"),
        (("숄더백",), "가방", "숄더백"), (("토트백", "에코백"), "가방", "토트백"),
        (("클러치",), "가방", "클러치"), (("모자", "볼캡", "야구모자", "스냅백", "캡"), "모자", "캡"),
        (("비니",), "모자", "비니"), (("버킷햇", "벙거지", "버킷"), "모자", "버킷"),
        (("머플러", "목도리", "장갑", "스카프", "넥워머", "숄"), "액세서리", "머플러/장갑/스카프"),
        (("벨트", "밸트"), "액세서리", "벨트"), (("지갑",), "액세서리", "지갑"),
        (("선글라스",), "액세서리", "선글라스"), (("안경",), "액세서리", "안경"),
        (("양말",), "액세서리", "양말"), (("키링", "키케이스"), "액세서리", "키링"),
        (("넥타이",), "액세서리", "기타(액세서리)"),
        (("스니커", "운동화"), "신발", "스니커즈"),
        (("부츠", "워커"), "신발", "부츠"),
        (("구두", "로퍼"), "신발", "구두/로퍼"),
        (("플랫", "단화"), "신발", "플랫 슈즈"),
        (("힐", "펌프스"), "신발", "힐/펌프스"),
        (("샌들", "슬리퍼"), "신발", "샌들/슬리퍼"),
        (("신발",), "신발", None),
        (("목걸이",), "주얼리", "목걸이"), (("반지",), "주얼리", "반지"),
        (("팔찌",), "주얼리", "팔찌"), (("귀걸이", "피어싱"), "주얼리", "귀걸이"),
        (("시계",), "주얼리", "시계"),
        (("주얼리", "쥬얼리"), "주얼리", None),
        (("향수",), "향수", None), (("라이프", "가구", "카메라", "책", "소품"), "라이프", None),
        (("굿즈", "피규어"), "굿즈", None),
    )
    for words, category, subcategory in rules:
        if locked_category and category != locked_category:
            continue
        if any(word.casefold() in lowered for word in words):
            selected = category, subcategory
            break
    if selected is None and locked_category:
        selected = (locked_category, None)
    reasons: list[str] = []
    options = _dynamic_options().get(gender, {})
    if selected is None:
        reasons.append("카테고리를 후루츠패밀리 옵션으로 확정할 수 없습니다.")
        return "", "", reasons
    category, intended_subcategory = selected
    category_options = options.get(category)
    if not isinstance(category_options, dict):
        reasons.append("선택한 성별/카테고리 조합이 캡처된 동적 옵션에 없습니다.")
        return "", "", reasons
    valid_subcategories = category_options.get("subCategories", [])
    chosen = intended_subcategory
    if chosen is None:
        chosen = next((value for words, cat, value in rules if cat == category and value in valid_subcategories
                       and any(word.casefold() in lowered for word in words)), None)
    if chosen not in valid_subcategories:
        fallback = f"기타({category})"
        if fallback in valid_subcategories:
            chosen = fallback
        else:
            chosen = ""
        reasons.append("세부 카테고리를 특정하지 못해 기타 옵션을 사용합니다." if chosen else
                       "세부 카테고리를 캡처된 옵션에서 찾을 수 없습니다.")
    return category, chosen, reasons


def _size(value: object, *, category: str = "", gender: str = "", fallback_texts=()) -> tuple[str, list[str]]:
    raw = re.sub(r"\s+", " ", str(value or "").strip())
    fallback_texts = [str(t or "") for t in fallback_texts]
    category_key = category.casefold()
    accessory = any(term in category_key for term in ("가방", "모자", "액세서리", "악세사리", "주얼리", "향수", "라이프", "굿즈"))
    accessory_unknown = accessory and raw.casefold() in {"", "free", "f", "기타", "확인 필요", "확인바람", "미확인", "미상"}
    unspecified = raw.casefold() in {"", "free", "f", "기타", "확인 필요", "확인바람", "미확인", "미상"}
    candidates = []
    if unspecified:
        for text in fallback_texts:
            match = re.match(r"^\s*\[([^\]]+)\]", text)
            if match:
                candidates.append(match.group(1))
    candidates.append(raw)
    for candidate in candidates:
        upper = candidate.upper().strip()
        if upper in _SIZE_OPTIONS:
            return upper, []
        # Prefer an alphabetic token in compound labels (e.g. L (100), 95(M)).
        alpha = re.search(r"(?<![A-Z0-9])(4XL|XXXXL|3XL|XXXL|2XL|XXL|2XS|XXS|XS|XL|S|M|L|OS|FREE|F|ONE\s*SIZE|ONESIZE|프리사이즈|프리)(?![A-Z0-9])", upper)
        if alpha:
            token = alpha.group(1)
            mapped = _SIZE_ALIASES.get(token, "OS" if token in {"FREE", "F", "ONE SIZE", "ONESIZE", "프리사이즈", "프리"} else "XXL" if token in {"2XL", "XXL"} else "3XL" if token in {"XXXL"} else "4XL" if token in {"XXXXL"} else "XXS" if token == "2XS" else token)
            if mapped in _SIZE_OPTIONS:
                return mapped, []
        numeric_match = re.search(r"(?<!\d)(\d{2,3})(?!\d)", upper)
        prefixed = bool(re.search(r"\b(?:EU|IT|FR)\s*\d{2}\b", upper))
        if numeric_match:
            number = int(numeric_match.group(1))
            is_bottom = any(term in category_key for term in ("하의", "치마", "팬츠", "바지", "스커트"))
            is_women = gender == "여성" or any(term in category_key for term in ("여성", "원피스", "치마", "스커트", "블라우스"))
            eu_map = {44: "XS", 46: "S", 48: "M", 50: "L", 52: "XL", 54: "XXL", 56: "3XL"}
            if prefixed or (not is_bottom and 44 <= number <= 56):
                if number in eu_map:
                    return ("XS" if number == 44 and is_women else eu_map[number]), []
            if is_bottom and re.search(r"(?:INCH|인치|[\"″])", upper):
                ranges = ({(23,24):"XS",(25,26):"S",(27,28):"M",(29,30):"L",(31,32):"XL"} if is_women else
                          {(27,28):"S",(29,30):"M",(31,32):"L",(33,34):"XL",(35,36):"XXL",(37,38):"3XL"})
                found = next((v for (a,b),v in ranges.items() if a <= number <= b), None)
                if found:
                    return found, []
            if is_women and number in {44,55,66,77,88}:
                return {44:"XS",55:"S",66:"M",77:"L",88:"XL"}[number], []
            if number in {85,90,95,100,105,110,115,120}:
                return {85:"S",90:"S",95:"M",100:"L",105:"XL",110:"XXL",115:"3XL",120:"4XL"}[number], []
            if 24 <= number <= 44 and is_bottom:
                return _size(str(number) + '"', category=category, gender=gender)
    if accessory_unknown:
        return "OS", []
    return "", [f"사이즈({raw or '미입력'})가 캡처된 사이즈 옵션과 일치하지 않습니다."]


def _condition(value: object) -> tuple[str, list[str]]:
    raw = str(value or "").strip()
    mapping = {
        "새상품": "새상품", "미사용": "새상품", "사용감 없음": "아주 좋은 상태",
        "거의 새것": "아주 좋은 상태", "사용감 적음": "약간의 사용감", "중고": "약간의 사용감",
        "사용감 많음": "사용감 있음",
    }
    if raw in mapping:
        return mapping[raw], []
    return "", ["상품 상태가 비어 있거나 확인 필요 상태여서 선택을 중단했습니다."]


def _color_id(product: ProductItem) -> tuple[int | None, list[str]]:
    sources = [str(v or "") for v in (product.color, product.seo_title, product.title, product.description) if str(v or "").strip()]
    # Match longer labels first (e.g. 스카이 블루 before 블루).
    aliases = [(alias.casefold(), color_id) for color_id, (label, _) in FRUITS_COLORS.items()
               for alias in (label, *_COLOR_ALIASES[color_id])]
    brand = str(product.brand or "")
    masked_terms = (brand, "블루종", "그린택", "레드탭", "청바지")
    for source in sources:
        raw = source.casefold()
        for term in sorted((x for x in masked_terms if x), key=len, reverse=True):
            raw = raw.replace(term.casefold(), " " * len(term))
        for alias, color_id in sorted(aliases, key=lambda item: len(item[0]), reverse=True):
            if alias and alias in raw:
                return color_id, []
    rgb = product.dominant_color
    if rgb is not None:
        available = [(color_id, color_rgb) for color_id, (_, color_rgb) in FRUITS_COLORS.items()
                     if color_rgb is not None]
        nearest, distance = min(available, key=lambda item: sum((a - b) ** 2 for a, b in zip(rgb, item[1])))
        # No arbitrary nearest-color decision when the image has no close match.
        if distance ** 0.5 <= 110:
            return nearest, []
    return None, ["색상을 폼의 1~22 옵션으로 확정할 수 없습니다."]


def _brand_candidates(value: object) -> tuple[list[str], str, list[str]]:
    raw = str(value or "").strip()
    if not raw:
        return [], "", []
    canonical = canonical_brand(raw)
    parts = [part.strip() for part in canonical.split("/") if part.strip()]
    english = next((part for part in parts if re.search(r"[A-Za-z]", part)), "")
    candidates = list(dict.fromkeys([english, *parts, canonical, raw]))
    # The snapshots contain a brand text input and hidden id fields, but no captured result/modal options.
    return candidates, english or canonical, ["브랜드 검색 결과/brand_id 옵션이 캡처되지 않아 선택 여부를 확인해야 합니다."]


def _measurements(values: Mapping[str, Any] | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    aliases = {alias.casefold(): key for key, names in _MEASUREMENT_ALIASES.items() for alias in names}
    for key, value in (values or {}).items():
        if value is None or str(value).strip() == "":
            continue
        semantic = aliases.get(str(key).strip().casefold(), str(key).strip())
        result[semantic] = value
    return result


def map_product_to_fruits(product: ProductItem, studio_images: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return form-ready values and explicit review flags; no unconfirmed option is guessed."""
    review_reasons: list[str] = []
    gender, reasons = _gender(product)
    review_reasons.extend(reasons)
    category, subcategory, reasons = _category(product, gender) if gender else ("", "", [])
    review_reasons.extend(reasons)
    size, reasons = _size(product.size, category=category, gender=gender,
                          fallback_texts=(product.title, product.seo_title))
    review_reasons.extend(reasons)
    condition, reasons = _condition(product.condition)
    review_reasons.extend(reasons)
    color_id, reasons = _color_id(product)
    review_reasons.extend(reasons)
    brand_candidates, brand_query, reasons = _brand_candidates(product.brand)
    review_reasons.extend(reasons)
    raw_title = str(product.title or product.seo_title or "").strip()
    raw_description = str(product.description or "")
    title = raw_title[:80]
    description = raw_description[:2500]
    if len(raw_title) > 80:
        review_reasons.append("제목이 80자를 넘어 뒷부분을 잘랐습니다. 등록 전 확인해 주세요.")
    if len(raw_description) > 2500:
        review_reasons.append("설명이 2500자를 넘어 뒷부분을 잘랐습니다. 등록 전 확인해 주세요.")
    if not title:
        review_reasons.append("상품 제목을 입력해야 합니다.")
    photos = resolve_fruits_photos(product, studio_images)
    if len(product.image_paths) > 10:
        review_reasons.append("후루츠패밀리 사진은 최대 10장까지 첨부할 수 있습니다.")
    if not photos:
        review_reasons.append("등록할 사진이 없습니다.")
    return {
        "product_id": product.id, "photos": photos, "title": title, "description": description,
        "gender": gender, "category": category, "subcategory": subcategory, "size": size,
        "condition": condition, "color_id": color_id, "brand_candidates": brand_candidates,
        "brand_search_query": brand_query, "brand_id": "",
        "measurements": _measurements(product.estimated_measurements),
        "price": int(product.sale_price or product.recommended_price or 0),
        "shipping_fee": 0, "shipping_fee_island": 0, "fee_assigned": "SELLER",
        "is_negotiable": False, "review_required": bool(review_reasons),
        "review_reasons": list(dict.fromkeys(review_reasons)),
    }


fruits_product_spec = map_product_to_fruits


__all__ = ["FRUITS_COLORS", "fruits_product_spec", "map_product_to_fruits", "resolve_fruits_photos"]
