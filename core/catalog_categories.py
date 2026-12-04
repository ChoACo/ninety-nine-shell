"""Bunjang leaf IDs verified against public category pages on 2026-09-23.

Source for each entry: https://m.bunjang.co.kr/categories/{id}.
Size options remain governed by the bundled official workbook, not these names.
"""
from __future__ import annotations

import re
import json
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class BunjangCategoryLeaf:
    id: int
    top_id: int
    top_name: str
    mid_id: int | None
    mid_name: str
    name: str
    path: str


def _resource_path(relative: str) -> Path:
    bundled = getattr(sys, "_MEIPASS", None)
    candidates = ([Path(bundled) / relative] if bundled else [])
    candidates.append(Path(__file__).resolve().parents[1] / relative)
    return next((path for path in candidates if path.is_file()), candidates[-1])


def _key(value: object) -> str:
    return re.sub(r"[\s>/·_-]+", "", str(value or "")).casefold()


@lru_cache(maxsize=1)
def load_bunjang_categories() -> tuple[dict[int, BunjangCategoryLeaf], dict[str, int]]:
    """Load the bundled official tree and index every official leaf/path."""
    payload = json.loads(_resource_path("core/data/bunjang_categories.json").read_text(encoding="utf-8"))
    leaves: dict[int, BunjangCategoryLeaf] = {}
    paths: dict[str, int] = {}

    def add_leaf(node: dict, top: dict, mid: dict | None, current: list[str]) -> None:
        leaf = BunjangCategoryLeaf(
            id=int(node["id"]), top_id=int(top["id"]), top_name=str(top["name"]),
            mid_id=int(mid["id"]) if mid else None,
            mid_name=str(mid["name"]) if mid else "", name=str(node["name"]),
            path=" > ".join(current),
        )
        leaves[leaf.id] = leaf
        for label in (leaf.path, " > ".join(current[1:]), leaf.name, str(leaf.id)):
            paths.setdefault(_key(label), leaf.id)

    def walk(node: dict, top: dict | None, mid: dict | None, names: list[str], depth: int) -> None:
        if depth == 0:
            top = node
        current = names + [str(node.get("name", ""))]
        children = node.get("categories") or []
        if not children:
            if top is not None:
                add_leaf(node, top, mid, current)
            return
        for child in children:
            child_mid = child if depth == 0 and child.get("categories") else mid
            walk(child, top, child_mid, current, depth + 1)

    for top in payload.get("data", []):
        walk(top, None, None, [], 0)
    return leaves, paths


BUNJANG_LEAVES_BY_ID, BUNJANG_CATEGORY_PATH_INDEX = load_bunjang_categories()

ACCESSORY_RULES = (
    (("볼캡", "야구모자"), 400070100),
    (("버킷햇", "벙거지"), 400070700),
    (("스냅백",), 400070200),
    (("비니",), 400070500),
    (("모자", "베레모", "페도라"), 400070999),
    (("목도리", "머플러", "넥워머"), 400120100),
    (("장갑",), 400120200),
    (("스카프", "숄", "반다나"), 400130100),
    (("넥타이",), 400130200),
    (("패션잡화", "액세서리", "악세사리"), 400999),
)
BAG_IDS = {
    "WOMEN": {"클러치": 430100400, "숄더백": 430100100, "크로스백": 430100200,
              "토트백": 430100300, "에코백": 430100300, "백팩": 430100500, "가방": 430100999},
    "MEN": {"클러치": 430200100, "숄더백": 430200300, "크로스백": 430200200,
            "서류가방": 430200500, "브리프케이스": 430200500, "백팩": 430200400, "가방": 430200999},
}
KIDS_LEAVES = {
    "여아": {"원피스": 500111003, "자켓": 500111008, "티셔츠": 500111001,
           "바지": 500111002, "스커트": 500111006, "코트": 500111009,
           "가디건": 500111007, "니트": 500111005, "셔츠": 500111004, "기타": 500111013},
    "남아": {"자켓": 500113006, "티셔츠": 500113001, "바지": 500113002,
           "코트": 500113007, "가디건": 500113005, "니트": 500113004,
            "셔츠": 500113003, "기타": 500113011},
    "여주니어": {"원피스": 500114003, "자켓": 500114008, "티셔츠": 500114001,
              "바지": 500114002, "스커트": 500114006, "코트": 500114009,
              "가디건": 500114007, "니트": 500114005, "셔츠": 500114004, "기타": 500114013},
    "남주니어": {"자켓": 500115006, "티셔츠": 500115001, "바지": 500115002,
              "코트": 500115007, "가디건": 500115005, "니트": 500115004,
              "셔츠": 500115003, "기타": 500115011},
    "베이비": {"우주복": 500110004, "싸개/배냇저고리": 500110010,
             "상의": 500110002, "바지": 500110003, "내의/속옷": 500110001,
             "원피스": 500110006, "자켓": 500110005, "정장/드레스": 500110007,
             "수영복": 500110008, "기타": 500110009},
}
for group, additions in {
    "여아": {"상하복/세트": 500111010, "스포츠/테마": 500111012, "속옷/잠옷": 500111011},
    "남아": {"상하복/세트": 500113008, "스포츠/테마": 500113010, "속옷/잠옷": 500113009},
    "여주니어": {"상하복/세트": 500114010, "스포츠/테마": 500114012, "속옷/잠옷": 500114011},
    "남주니어": {"상하복/세트": 500115008, "스포츠/테마": 500115010, "속옷/잠옷": 500115009},
}.items():
    KIDS_LEAVES[group].update(additions)
KIDS_CATEGORY_ID_MAP = {f"{group} {name}": code for group, items in KIDS_LEAVES.items() for name, code in items.items()}


_GARMENT_CORE_NOUNS = (
    "원피스", "드레스", "스커트", "치마", "블라우스", "셔츠", "남방",
    "코트", "패딩", "다운", "자켓", "재킷", "블레이저", "점퍼", "바람막이",
    "가디건", "카디건", "후드티", "후드집업", "집업", "맨투맨", "스웨터", "티셔츠", "반팔", "긴팔",
    "바지", "팬츠", "슬랙스", "청바지", "조거", "레깅스", "반바지", "쇼츠",
    "우주복", "바디수트", "롬퍼", "조끼", "점프수트", "오버롤", "셋업",
    "정장", "수트", "트레이닝복", "민소매", "나시", "블라우스",
)


def accessory_category(raw: str, target: str) -> int | None:
    if any(noun in raw for noun in _GARMENT_CORE_NOUNS):
        return None
    if target == "KIDS":
        if any(term in raw for term in ("신발", "운동화", "스니커", "부츠", "구두", "샌들", "슬리퍼")):
            return 500116001
        if any(term in raw for term in ("가방", "백팩", "크로스백", "숄더백", "토트백", "에코백", "클러치", "지갑")):
            return 500116002
        if any(term in raw for term in ("모자", "볼캡", "캡", "비니", "버킷")):
            return 500116003
        if any(term in raw for term in ("양말", "스타킹")):
            return 500116004
        if any(term in raw for term in (
            "지갑", "목도리", "머플러", "넥워머", "스카프", "넥타이", "벨트", "장갑",
            "안경", "선글라스", "시계", "주얼리", "쥬얼리", "목걸이", "반지", "팔찌",
            "귀걸이", "피어싱", "우산", "키링", "키케이스", "액세서리", "악세사리",
        )):
            return 500116005
    if "기타지갑" in raw:
        return 430999
    if "지갑" in raw or "카드지갑" in raw:
        return 430400 if target == "WOMEN" or "여성" in raw else 430500
    if any(term in raw for term in ("캐리어", "여행용가방", "보스턴백", "더플백", "더플")):
        return 430300100 if "캐리어" in raw else 430300999
    if any(term in raw for term in ("스니커즈", "운동화")):
        return 405100
    if any(term in raw for term in ("신발", "로퍼", "구두", "워커", "부츠", "샌들", "슬리퍼", "플랫")):
        if target == "WOMEN" or any(term in raw for term in ("여성", "여자")):
            return 405200400 if "구두" in raw or "힐" in raw else 405200200 if "부츠" in raw or "워커" in raw else 405200300 if "샌들" in raw or "슬리퍼" in raw else 405200100
        return 405300100 if "구두" in raw or "로퍼" in raw else 405300200 if "부츠" in raw or "워커" in raw else 405300300 if "샌들" in raw or "슬리퍼" in raw else 405300999
    if any(term in raw for term in ("등산화", "트레킹화", "농구화", "골프화", "축구화", "풋살화", "테니스화", "야구화")):
        return 405400100 if any(term in raw for term in ("등산화", "트레킹화")) else 405400999
    if "시계" in raw:
        if "스트랩" in raw or "시계줄" in raw:
            return 421300100
        return 421100100 if target == "WOMEN" else 421200100
    if any(term in raw for term in ("쥬얼리", "주얼리", "목걸이", "반지", "팔찌", "귀걸이", "피어싱", "브로치")):
        if "목걸이" in raw:
            return 422100500
        if "반지" in raw:
            return 422500500
        if "팔찌" in raw:
            return 422300300
        if any(term in raw for term in ("귀걸이", "피어싱")):
            return 422200500 if "귀걸이" in raw else 422200600
        return 422999
    if "선글라스" in raw:
        return 400080300
    if "안경" in raw:
        return 400080200
    if "우산" in raw or "양산" in raw:
        return 400090
    if "키링" in raw or "키케이스" in raw:
        return 400600
    if "스타킹" in raw:
        return 400140200
    if "양말" in raw:
        return 400140100
    for terms, code in ACCESSORY_RULES:
        if any(term in raw for term in terms):
            if target == "KIDS":
                return 500116003 if str(code).startswith("400070") else 500116005
            return code
    if "벨트" in raw or "밸트" in raw:
        return 500116005 if target == "KIDS" else 400110200 if target == "WOMEN" else 400110100
    if "양말" in raw and target == "KIDS":
        return 500116004
    if any(term in raw for term in ("가방", "백팩", "크로스백", "숄더백", "토트백", "에코백", "클러치", "브리프케이스")):
        if target == "KIDS":
            return 500116002
        specific_bag = any(term in raw for term in ("백팩", "크로스백", "숄더백", "토트백", "에코백", "클러치", "브리프케이스", "서류가방"))
        items = BAG_IDS["MEN" if "남성" in raw or (target == "MEN" and specific_bag) else "WOMEN"]
        return next((code for name, code in items.items() if name != "가방" and name in raw), items["가방"])
    return None


def kids_category(raw: str) -> int:
    group = next((name for name in ("여주니어", "남주니어", "베이비", "여아", "남아") if name in raw), None)
    if group is None:
        is_girl_garment = any(term in raw for term in ("원피스", "드레스", "스커트", "치마", "여아", "여자", "여성", "걸즈", "girl"))
        if "주니어" in raw or "junior" in raw:
            group = "여주니어" if is_girl_garment else "남주니어"
        elif any(term in raw for term in ("베이비", "유아", "신생아", "우주복", "바디수트", "롬퍼", "baby")):
            group = "베이비"
        elif is_girl_garment:
            group = "여아"
        else:
            group = "남아"
    items = KIDS_LEAVES[group]
    if group == "베이비" and any(term in raw for term in ("정장", "드레스")):
        return items["정장/드레스"]
    if group == "베이비" and "상의" in raw:
        return items["상의"]
    rules = (
        (("싸개", "배냇저고리"), "싸개/배냇저고리"),
        (("수영복",), "수영복"),
        (("속옷", "잠옷", "내의", "파자마"), "내의/속옷" if group == "베이비" else "속옷/잠옷"),
        (("스포츠", "운동복", "테마웨어", "트레이닝복"), "스포츠/테마"),
        (("상하복", "세트", "셋업"), "상하복/세트"),
        (("원피스", "드레스"), "원피스"), (("스커트", "치마"), "스커트"),
        (("우주복", "바디수트", "롬퍼"), "우주복"),
        (("코트", "정장"), "코트"), (("가디건", "카디건", "조끼"), "가디건"),
        (("패딩", "다운", "자켓", "재킷", "점퍼", "바람막이", "집업"), "자켓"),
        (("바지", "팬츠", "슬랙스", "데님", "쇼츠", "레깅스"), "바지"),
        (("니트", "스웨터"), "니트"),
        (("티셔츠", "반팔", "긴팔", "맨투맨", "후드"), "티셔츠"),
        (("셔츠", "블라우스", "남방"), "셔츠"),
    )
    leaf = next((name for terms, name in rules if any(term in raw for term in terms)), "기타")
    if group == "베이비" and leaf in {"니트", "가디건", "셔츠", "티셔츠"}:
        leaf = "상의"
    return items.get(leaf, items["기타"])


def template_size_options(sheet: object) -> dict[int, tuple[set[int], set[str]]]:
    """Read the actual matching IDs and options; never infer a size from sex."""
    result = {}
    seen_ids: set[int] = set()
    for column in (4, 5, 6, 7, 8):
        text = str(sheet.cell(3, column).value or "")
        if "[옵션]" not in text:
            continue
        categories, options = text.split("[옵션]", 1)
        ids = {int(code) for code in re.findall(r"\b\d{6,9}\b", categories)}
        if column == 6:
            # The official underwear guide repeats these IDs in F as well as D.
            ids.difference_update({310200100, 320160700})
        ids.difference_update(seen_ids)
        values = {item.strip() for item in options.strip().split("\n\n", 1)[0].replace("\n", "").split(",")}
        result[column] = (ids, values)
        seen_ids.update(ids)
    return result
