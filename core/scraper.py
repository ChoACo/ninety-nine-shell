from __future__ import annotations

import asyncio
import json
import math
import os
import re
import statistics
import threading
import time
import traceback
import copy
from collections import Counter
from contextvars import ContextVar
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from html import unescape
from typing import Any, ClassVar
from urllib.parse import quote, quote_plus, urlencode, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import aiohttp
from bs4 import BeautifulSoup, Tag

from core.diagnostics import diagnostics
from core.catalog_normalization import canonical_brand
from core.knowledge_base import KnowledgeBase
from core.models import GenderTarget, normalize_gender_target

DEFAULT_USER_AGENT = "NinetyNineSellerPriceResearch/1.0 (local desktop app)"
SEARCH_STAGE_INTERVAL_SECONDS = 0.45
_request_trace: ContextVar[list | None] = ContextVar('market_request_trace', default=None)


def request_failure_kind(exc: BaseException) -> str:
    status = getattr(exc, 'status', None)
    if status == 429:
        return 'rate_limited'
    if status in (401, 403):
        return 'access_blocked'
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return 'timeout'
    if status:
        return 'http_error'
    if isinstance(exc, (ValueError, UnicodeError)):
        return 'parse_failed'
    return 'network_error'
MIN_VALID_PRICE = 501
MAX_VALID_PRICE = float("inf")
MIN_PRECISE_SAMPLES = 3
MIN_APPAREL_PRICE = 8_000
UI_NOISE_KEYWORDS = frozenset(
    {
        "거래 가능만 보기",
        "거래가능만 보기",
        "가격",
        "thumbnail",
        "썸네일",
        "필터",
        "정렬",
        "더보기",
        "카테고리",
        "전체보기",
        "배송비",
        "무료배송",
        "안전거래",
        "번개페이",
    }
)
UI_NOISE_KEYS = frozenset(
    re.sub(r"\s+", "", keyword).casefold() for keyword in UI_NOISE_KEYWORDS
)
LOW_PRICE_CATEGORY_TERMS = (
    "액세서리",
    "악세서리",
    "모자",
    "벨트",
    "스카프",
    "키링",
    "주얼리",
    "가방",
    "목도리", "머플러", "비니", "볼캡", "넥타이", "장갑", "양말", "손수건",
)
COMMON_NON_CLOTHING_TERMS = (
    "쇼핑백",
    "박스",
    "수선",
    "삽니다",
    "구해요",
    "교환원함", "교환구함", "교환해요",
    "매입", "구매대행", "대여",
)
NEW_RETAIL_TITLE_TERMS = (
    "백화점판",
    "매장판새상품",
    "미개봉새상품",
    "풀구성새상품",
)
GENDER_EXCLUSION_TERMS: dict[GenderTarget, tuple[str, ...]] = {
    GenderTarget.KIDS: ("성인", "남성용", "여성용", "남자 100", "여성 66"),
    GenderTarget.WOMEN: ("남성", "남자", "맨즈", "mens", "키즈", "아동", "주니어"),
    GenderTarget.MEN: (
        "여성", "여자", "우먼", "레이디", "women", "ladies",
        "키즈",
        "아동",
        "주니어",
        "베이비",
        *NEW_RETAIL_TITLE_TERMS,
    ),
    GenderTarget.UNISEX: (
        "키즈",
        "아동",
        "주니어",
        "베이비",
        *NEW_RETAIL_TITLE_TERMS,
    ),
}
SOLD_WORDS = ("판매완료", "거래완료", "판매 완료", "거래 완료", "sold out", "sold", "outofstock")
AVAILABLE_WORDS = ("판매중", "판매 중", "구매 가능", "available", "instock")
PRICE_RE = re.compile(
    r"(?<![\d.])(?P<value>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>만원|만\s*원|천원|천\s*원|원)",
    re.IGNORECASE,
)
MIXED_MAN_RE = re.compile(
    r"(?P<man>\d+(?:\.\d+)?)\s*만\s*(?P<thousand>\d+(?:\.\d+)?)?\s*천?\s*원"
)


class ListingStatus(StrEnum):
    AVAILABLE = "available"
    SOLD = "sold"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MarketListing:
    platform: str
    title: str
    price: int
    status: ListingStatus = ListingStatus.UNKNOWN
    url: str = ""
    query: str = ""
    comparison_brand: str = ""
    comparison_category: str = ""
    comparison_style: str = ""
    comparison_features: tuple[str, ...] = ()


@dataclass(slots=True)
class PlatformResult:
    platform: str
    search_url: str
    listings: list[MarketListing] = field(default_factory=list)
    error: str = ""
    outcome: str = ""
    query: str = ""
    raw_count: int = 0
    parsed_count: int = 0
    http_status: int | None = None
    cache_hit: bool = False
    attempts: list[dict[str, Any]] = field(default_factory=list)
    parse_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PriceStatistics:
    raw_count: int = 0
    sample_count: int = 0
    sold_count: int = 0
    minimum: int = 0
    maximum: int = 0
    average: int = 0
    density_average: int = 0
    recommended: int = 0
    median: int = 0
    q1: int = 0
    q3: int = 0
    used_sold_only: bool = False
    valid_count: int = 0
    outlier_count: int = 0


@dataclass(frozen=True, slots=True)
class PlatformConfig:
    name: str
    origin: str
    item_path_markers: tuple[str, ...]
    query_style: str

    def search_url(self, query: str) -> str:
        if self.query_style == "query-q":
            return f"{self.origin}/search/products?q={quote_plus(query)}"
        if self.query_style == "query-search":
            return f"{self.origin}/kr/buy-sell/?search={quote_plus(query)}"
        return f"{self.origin}/search/{quote(query, safe='')}"


PLATFORMS: tuple[PlatformConfig, ...] = (
    PlatformConfig(
        "번개장터", "https://m.bunjang.co.kr", ("/products/", "/product/"), "query-q"
    ),
    PlatformConfig(
        "당근마켓", "https://www.daangn.com", ("/kr/buy-sell/",), "query-search"
    ),
    PlatformConfig("중고나라", "https://web.joongna.com", ("/product/",), "path"),
    PlatformConfig(
        "후르츠패밀리",
        "https://fruitsfamily.com",
        ("/product/", "/products/"),
        "path",
    ),
)


def _compact_text(value: object) -> str:
    return re.sub(r"\s+", " ", unescape(str(value or ""))).strip()


def parse_price(value: object) -> int | None:
    """Parse won amounts including ``12.5만원`` and ``12만 5천원``."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value)) if math.isfinite(float(value)) else None

    text = _compact_text(value).replace("₩", "")
    if not text or any(word in text for word in ("나눔", "가격 제안", "협의")):
        return None
    mixed = MIXED_MAN_RE.search(text)
    if mixed:
        return round(
            float(mixed.group("man")) * 10_000
            + float(mixed.group("thousand") or 0) * 1_000
        )
    match = PRICE_RE.search(text)
    if not match:
        if not re.fullmatch(r"\s*\d[\d,]*(?:\.\d+)?\s*", text):
            return None
        digits = text.replace(",", "").strip()
        return round(float(digits)) if digits and len(digits.split('.')[0]) <= 9 else None
    number = float(match.group("value").replace(",", ""))
    unit = re.sub(r"\s+", "", match.group("unit").lower())
    multiplier = 10_000 if unit == "만원" else 1_000 if unit == "천원" else 1
    return round(number * multiplier)


def infer_status(value: object) -> ListingStatus:
    text = _compact_text(value).casefold()
    if any(word in text for word in SOLD_WORDS):
        return ListingStatus.SOLD
    if any(word in text for word in AVAILABLE_WORDS):
        return ListingStatus.AVAILABLE
    return ListingStatus.UNKNOWN


CORE_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("원피스",), "원피스"),
    (("스커트", "치마"), "스커트"),
    (("목도리", "머플러", "넥워머"), "목도리"),
    (("스카프", "숄", "반다나"), "스카프"),
    (("모자", "볼캡", "비니", "버킷햇", "스냅백"), "모자"),
    (("넥타이",), "넥타이"),
    (("장갑",), "장갑"),
    (("가방", "백팩", "토트백", "크로스백", "숄더백", "에코백", "클러치"), "가방"),
    (("패딩", "다운"), "패딩"),
    (("코트",), "코트"),
    (("자켓", "재킷", "블레이저"), "자켓"),
    (("점퍼", "바람막이", "윈드브레이커"), "바람막이"),
    (("가디건", "카디건"), "가디건"),
    (("후드집업", "후드 집업", "후디집업", "후드짚업"), "후드집업"),
    (("후드", "후디"), "후드티"),
    (("집업", "저지", "져지", "트랙탑", "트랙 탑"), "집업"),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), "맨투맨"),
    (("니트", "스웨터"), "니트"),
    (("반팔",), "반팔티"),
    (("긴팔", "롱슬리브"), "긴팔티"),
    (("셔츠", "남방"), "셔츠"),
    (("데님", "청바지"), "청바지"),
    (("트레이닝", "조거"), "조거팬츠"),
    (("반바지", "쇼츠"), "반바지"),
    (("슬랙스", "팬츠", "바지"), "팬츠"),
)

QUERY_STOPWORDS = {
    "남성", "여성", "남자", "여자", "정품", "빈티지", "의류", "상의", "하의",
    "아우터", "오버핏", "루즈핏", "슬림핏", "롱슬리브", "숏슬리브", "전면",
    "후면", "자수", "로고", "패턴", "블랙", "화이트", "네이비", "그레이",
    "베이지", "브라운", "레드", "블루", "그린", "카키", "핑크", "옐로우",
    "퍼플", "스카이블루", "FREE", "XS", "S", "M", "L", "XL", "2XL",
}
QUERY_STOPWORD_KEYS = {word.casefold() for word in QUERY_STOPWORDS}


def _core_category(category: object) -> str:
    normalized = _compact_text(category).casefold()
    for keywords, output in CORE_CATEGORY_RULES:
        if any(keyword.casefold() in normalized for keyword in keywords):
            return output
    leaf = re.split(r">|/", _compact_text(category))[-1].strip()
    tokens = re.findall(r"[0-9A-Za-z가-힣]+", leaf)
    return tokens[0] if tokens else ""


def market_brand_aliases(brand: object) -> list[str]:
    raw = _compact_text(brand)
    return list(dict.fromkeys(part.strip() for text in (raw, canonical_brand(raw))
                             for part in text.split('/') if part.strip()))


def _resolve_gender_target(
    gender_target: object | None,
    *context: object,
) -> GenderTarget:
    if gender_target is not None and str(gender_target).strip():
        return normalize_gender_target(gender_target)
    joined = " ".join(_compact_text(value) for value in context).casefold()
    if any(term in joined for term in ("키즈", "아동", "주니어", "kids", "junior")):
        return GenderTarget.KIDS
    if any(term in joined for term in ("여성", "여자", "women", "ladies")):
        return GenderTarget.WOMEN
    if any(term in joined for term in ("남녀공용", "공용", "unisex")):
        return GenderTarget.UNISEX
    return GenderTarget.MEN


def build_clean_query(
    search_keywords: Sequence[str] | str | None,
    *,
    brand: str = "",
    category: str = "",
    features: Sequence[str] | None = None,
    include_feature: bool = True,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a platform-friendly 2-3 word brand/category search query."""

    compact_brand = _compact_text(brand)
    brand_name = re.split(r"\s*/\s*", compact_brand, maxsplit=1)[0]
    brand_key = re.sub(r"[^0-9A-Za-z가-힣]", "", compact_brand).casefold()
    is_ralph_lauren = "랄프로렌" in brand_key or "ralphlauren" in brand_key
    brand_tokens = (
        ["폴로", "랄프로렌"]
        if is_ralph_lauren
        else re.findall(r"[0-9A-Za-z가-힣]+", brand_name)[:2]
    )
    all_brand_tokens = {
        token.casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(brand))
    }
    candidates = (
        [search_keywords]
        if isinstance(search_keywords, str)
        else list(search_keywords or [])
    )
    search_context = " ".join(
        _compact_text(item) for item in [*candidates, *(features or [])]
    )
    category_token = _core_category(category)
    if category_token in {"", "상의", "하의", "아우터", "의류", "기타"}:
        inferred_category = _core_category(
            " ".join(_compact_text(item) for item in [*candidates, *(features or [])])
        )
        if inferred_category not in {"", "상의", "하의", "아우터", "의류", "기타"}:
            category_token = inferred_category
    target = normalize_gender_target(gender_target)
    if target in {GenderTarget.KIDS, GenderTarget.WOMEN}:
        market_brand = "폴로" if is_ralph_lauren else (brand_tokens[0] if brand_tokens else "")
        gender_word = "키즈" if target == GenderTarget.KIDS else "여성"
        return " ".join(
            token for token in (market_brand, gender_word, category_token) if token
        )[:80].strip()
    category_terms = {
        token.casefold()
        for keywords, output in CORE_CATEGORY_RULES
        for token in (*keywords, output)
    }
    feature_token = ""
    if include_feature:
        is_burberry = "버버리" in brand_key or "burberry" in brand_key
        context_key = re.sub(
            r"[^0-9A-Za-z가-힣]", "", search_context
        ).casefold()
        if is_burberry and "노바체크" in context_key:
            feature_token = "노바체크"
        elif is_burberry and "체크" in context_key:
            feature_token = "체크"
        for source in ([] if feature_token else [*(features or []), *candidates]):
            for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(source)):
                key = token.casefold()
                if (
                    key in all_brand_tokens
                    or key in category_terms
                    or key in QUERY_STOPWORD_KEYS
                    or re.fullmatch(r"\d+", token)
                    or len(token) < 2
                ):
                    continue
                feature_token = token
                break
            if feature_token:
                break
    output = [*brand_tokens]
    if feature_token and len(output) < 2:
        output.append(feature_token)
    elif feature_token and len(output) == 1:
        output.append(feature_token)
    if category_token and category_token.casefold() not in {
        token.casefold() for token in output
    }:
        output.append(category_token)
    if not output and feature_token:
        output.append(feature_token)
    return " ".join(output[:3]).strip()


def build_search_query(
    search_keywords: Sequence[str] | str | None = None,
    *positional_route: object,
    brand: str = "",
    category: str = "",
    style_code: str = "",
    features: Sequence[str] | None = None,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a precise query, including ``(brand, category, gender)`` calls."""

    if positional_route:
        if len(positional_route) != 2 or brand or category:
            raise TypeError(
                "위치 인자는 build_search_query(brand, category, gender_target)만 지원합니다."
            )
        brand = str(search_keywords or "")
        category = str(positional_route[0] or "")
        gender_target = positional_route[1]
        search_keywords = None

    if style_code and re.search(r"[A-Za-z0-9]", style_code):
        brand_name = re.split(r"\s*/\s*", _compact_text(brand), maxsplit=1)[0]
        return f"{brand_name} {_compact_text(style_code)}".strip()[:100]
    return build_clean_query(
        search_keywords,
        brand=brand,
        category=category,
        features=features,
        include_feature=True,
        gender_target=gender_target,
    )


def build_wide_search_query(
    *,
    brand: str,
    category: str,
    features: Sequence[str] | None = None,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a deliberately broad second-pass query for comparable products."""

    return build_clean_query(
        None,
        brand=brand,
        category=category,
        features=features,
        include_feature=False,
        gender_target=gender_target,
    )


def _quantile(sorted_values: Sequence[int], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * ratio
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return (
        sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction
    )


def clean_prices(prices: Iterable[int | float]) -> list[int]:
    """Keep every finite market price above the free/bait threshold."""

    values = sorted(
        round(float(price))
        for price in prices
        if isinstance(price, (int, float))
        and not isinstance(price, bool)
        and math.isfinite(float(price))
        and MIN_VALID_PRICE <= float(price) <= MAX_VALID_PRICE
    )
    return values


def remove_iqr_outliers(prices: Sequence[int]) -> list[int]:
    """Remove only statistical extremes; never impose an apparel price floor."""

    values = sorted(int(price) for price in prices)
    if len(values) < 4:
        return values
    q1 = _quantile(values, 0.25)
    q3 = _quantile(values, 0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return values
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    return [price for price in values if lower <= price <= upper]


def _contains_title_term(title: str, term: str) -> bool:
    normalized_term = _compact_text(term).casefold()
    return normalized_term in title or normalized_term.replace(" ", "") in title.replace(" ", "")


def _query_relevance_tokens(query: object) -> list[str]:
    return [
        token.casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(query))
        if len(token) >= 2 and token.casefold() not in QUERY_STOPWORD_KEYS
    ]


def _minimum_price_for_query(query: object) -> int:
    normalized = re.sub(r"\s+", "", _compact_text(query)).casefold()
    if any(term.casefold() in normalized for term in LOW_PRICE_CATEGORY_TERMS):
        return MIN_VALID_PRICE
    return MIN_APPAREL_PRICE


def _listing_relevance_weight(listing: MarketListing) -> float:
    """Prioritize a brand-token match over a category-only match."""

    if listing.comparison_brand:
        # A validated alias must have the same weight as its literal spelling.
        title = _compact_text(listing.title).casefold()
        return 3.5 if any(_contains_title_term(title, alias) for alias in market_brand_aliases(listing.comparison_brand)) else 0.0
    tokens = _query_relevance_tokens(listing.query)
    if not tokens:
        return 1.0
    title_key = re.sub(r"\s+", "", _compact_text(listing.title)).casefold()
    matched = [token for token in tokens if token.replace(" ", "") in title_key]
    if not matched:
        return 0.0
    weight = 1.0 + min(0.5, 0.25 * len(matched))
    if tokens[0].replace(" ", "") in title_key:
        weight += 2.0
    return weight


def listing_rejection_reason(listing: MarketListing, gender_target: object | None = None) -> str:
    """Apply only audience-independent filtering while parsing public pages."""

    compact_title = _compact_text(listing.title)
    title = compact_title.casefold()
    title_key = re.sub(r"\s+", "", title)
    content_key = re.sub(r"[^0-9A-Za-z가-힣]", "", title_key)
    if len(content_key) <= 3 or not re.search(r"[A-Za-z가-힣]", content_key):
        return "invalid_title"
    if title_key in UI_NOISE_KEYS or "thumbnail" in title:
        return "ui_noise"
    if any(_contains_title_term(title, term) for term in COMMON_NON_CLOTHING_TERMS):
        return "accessory_or_buying_post"
    if re.search(r'(?:단추|지퍼)\s*(?:만\s*판매|부자재|부속품)|교체용\s*(?:단추|지퍼)', title):
        return 'accessory_or_buying_post'
    if re.search(r"세트|일괄|묶음|\d+\s*(?:벌|장)\s*(?:가격|판매|일괄)", title):
        return "bundle_price"
    for accessory in ("손수건", "넥타이", "양말"):
        if accessory in title and accessory not in listing.query:
            return "accessory_mismatch"
    if not _minimum_price_for_query(listing.query) <= listing.price <= MAX_VALID_PRICE:
        return "below_existing_price_floor" if listing.price < _minimum_price_for_query(listing.query) else "invalid_price"

    if listing.comparison_brand or listing.comparison_category:
        if listing.comparison_brand and not any(_contains_title_term(title, alias) for alias in market_brand_aliases(listing.comparison_brand)):
            return "brand_mismatch"
        category = _core_category(listing.comparison_category)
        if category in {'집업', '후드집업'} and not re.search(r'반집업|하프\s*집업|half.?zip', listing.comparison_category, re.I) and re.search(r'반집업|하프\s*집업|half.?zip', title, re.I):
            return 'category_mismatch'
        terms = next((terms for terms, output in CORE_CATEGORY_RULES if output == category), ())
        if terms and not any(_contains_title_term(title, term) for term in (*terms, category)):
            return "category_mismatch"
        # A sleeve length or fabric word must not admit a different garment.
        listed_category = _core_category(title)
        incompatible = {"원피스", "스커트", "청바지", "팬츠", "반바지", "가방", "모자", "넥타이", "목도리", "스카프"}
        if category != listed_category and (category in incompatible or listed_category in incompatible):
            return "category_mismatch"
        if listing.comparison_style and re.sub(r"[^a-z0-9]", "", listing.comparison_style.casefold()) not in re.sub(r"[^a-z0-9]", "", title):
            return "style_code_mismatch"
        if any(not _contains_title_term(title, feature) for feature in listing.comparison_features):
            return "feature_mismatch"
        if gender_target is not None and any(_contains_title_term(title, term) for term in GENDER_EXCLUSION_TERMS[normalize_gender_target(gender_target)]):
            return "gender_mismatch"
        return ""

    query_tokens = _query_relevance_tokens(listing.query)
    if query_tokens and not any(
        token in title or token.replace(" ", "") in title_key
        for token in query_tokens
    ):
        return "query_mismatch"
    # Category-only hits (e.g. another brand's coat) must not set this price.
    category = _core_category(listing.query)
    known_categories = {output for _terms, output in CORE_CATEGORY_RULES}
    if category in known_categories:
        terms = next(terms for terms, output in CORE_CATEGORY_RULES if output == category)
        if not any(_contains_title_term(title, term) for term in (*terms, category)):
            return "category_mismatch"
        brand_tokens = [token for token in query_tokens if token not in {category.casefold(), *[term.casefold() for term in terms]} and token not in {"키즈", "주니어", "kids", "junior"}]
        if brand_tokens and not _contains_title_term(title, brand_tokens[0]):
            return "brand_mismatch"
    if gender_target is not None and any(_contains_title_term(title, term) for term in GENDER_EXCLUSION_TERMS[normalize_gender_target(gender_target)]):
        return "gender_mismatch"
    return ""


def is_market_apparel_candidate(listing: MarketListing) -> bool:
    return not listing_rejection_reason(listing)


def is_clothing_listing(
    listing: MarketListing,
    gender_target: object = GenderTarget.MEN.value,
) -> bool:
    """Filter comparable listings according to the analyzed garment audience."""

    return not listing_rejection_reason(listing, gender_target)


def _deduplicate_listings(listings: Iterable[MarketListing]) -> list[MarketListing]:
    """Avoid double weighting the same listing returned by both query stages."""

    unique: dict[tuple[str, str, int], MarketListing] = {}
    for listing in listings:
        identity = listing.url.strip() or _compact_text(listing.title).casefold()
        key = (listing.platform.casefold(), identity, int(listing.price))
        current = unique.get(key)
        if current is None or (
            listing.status == ListingStatus.SOLD
            and current.status != ListingStatus.SOLD
        ):
            unique[key] = listing
    return list(unique.values())


def _effective_listings(
    listings: Sequence[MarketListing],
    gender_target: object = GenderTarget.MEN.value,
) -> list[MarketListing]:
    """Return the exact listing occurrences that survived price cleaning."""

    clothing = [
        item for item in listings if is_clothing_listing(item, gender_target)
    ]
    remaining = Counter(clean_prices(item.price for item in clothing))
    effective: list[MarketListing] = []
    for listing in clothing:
        normalized = round(float(listing.price))
        if remaining[normalized] > 0:
            effective.append(listing)
            remaining[normalized] -= 1
    return effective


def _tier_source_summary(
    prefix: str,
    listings: Sequence[MarketListing],
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    counts = Counter(
        item.platform for item in _effective_listings(listings, gender_target)
    )
    parts = (
        f"번개({counts['번개장터']})",
        f"당근({counts['당근'] + counts['당근마켓']})",
        f"중고나라({counts['중고나라']})",
        f"후르츠({counts['후르츠'] + counts['후르츠패밀리'] + counts['후루츠패밀리']})",
    )
    return f"{prefix}: " + ", ".join(parts)


def calculate_price_statistics(
    listings: Sequence[MarketListing],
    *,
    recommendation_ratio: float = 0.90,
    extra_prices: Sequence[int] = (),
    reference_price: int = 0,
    gender_target: object = GenderTarget.MEN.value,
) -> PriceStatistics:
    """Calculate the densest market cluster and its 10%-lower rotation price."""

    del recommendation_ratio
    clothing_listings = [
        item for item in listings if is_clothing_listing(item, gender_target)
    ]
    raw_samples = [
        (
            item.price,
            item.status == ListingStatus.SOLD,
            _listing_relevance_weight(item)
            * (1.5 if item.status == ListingStatus.SOLD else 1.0),
        )
        for item in clothing_listings
    ]
    raw_samples.extend(
        (int(price), False, 1.0)
        for price in extra_prices
        if isinstance(price, (int, float))
        and not isinstance(price, bool)
        and math.isfinite(float(price))
        and float(price) >= MIN_APPAREL_PRICE
    )
    cleaned_prices = clean_prices(price for price, _is_sold, _weight in raw_samples)
    valid_prices = remove_iqr_outliers(cleaned_prices)
    if not valid_prices:
        return PriceStatistics(
            raw_count=len(raw_samples),
            sold_count=sum(is_sold for _price, is_sold, _weight in raw_samples),
        )

    remaining = Counter(valid_prices)
    valid_samples: list[tuple[int, bool, float]] = []
    for price, is_sold, weight in raw_samples:
        normalized = round(float(price))
        if remaining[normalized] > 0:
            valid_samples.append((normalized, is_sold, weight))
            remaining[normalized] -= 1

    if len(valid_samples) < MIN_PRECISE_SAMPLES:
        effective_prices = sorted(price for price, _is_sold, _weight in valid_samples)
        sold_prices = sorted(
            price for price, is_sold, _weight in valid_samples if is_sold
        )
        # AI reference prices are estimates, not observed market samples.
        center_values = sold_prices or effective_prices
        clean_average = round(statistics.median(center_values))
    else:
        cluster = _density_peak_cluster(
            [(price, weight, is_sold) for price, is_sold, weight in valid_samples]
        )
        effective_prices = sorted(price for price, _weight, _is_sold in cluster)
        total_weight = sum(weight for _price, weight, _sold in cluster)
        clean_average = round(sum(price * weight for price, weight, _sold in cluster) / (total_weight or 1.0))

    effective_counter = Counter(effective_prices)
    sold_count = 0
    for price, is_sold, _weight in valid_samples:
        if effective_counter[price] > 0:
            sold_count += bool(is_sold)
            effective_counter[price] -= 1
    recommended = int(round((clean_average * 0.90) / 1_000) * 1_000)
    return PriceStatistics(
        raw_count=len(raw_samples),
        sample_count=len(valid_prices),
        sold_count=sold_count,
        minimum=effective_prices[0],
        maximum=effective_prices[-1],
        average=clean_average,
        density_average=clean_average,
        recommended=max(0, recommended),
        median=round(statistics.median(effective_prices)),
        q1=round(_quantile(effective_prices, 0.25)),
        q3=round(_quantile(effective_prices, 0.75)),
        used_sold_only=False,
        valid_count=len(effective_prices),
        outlier_count=len(cleaned_prices) - len(valid_prices),
    )


def _density_peak_cluster(
    samples: Sequence[tuple[int, float, bool]],
) -> list[tuple[int, float, bool]]:
    """Return the most populated adaptive price neighbourhood."""

    if not samples:
        return []
    ordered = sorted(samples, key=lambda item: item[0])
    prices = [price for price, _weight, _sold in ordered]
    # One or two observations do not provide enough evidence for a density
    # mode. Preserve their actual midpoint instead of arbitrarily selecting
    # the lower observation on a tie.
    if len(prices) <= 2:
        return ordered

    gaps = [
        right - left
        for left, right in zip(prices, prices[1:])
        if right > left
    ]
    median_gap = statistics.median(gaps) if gaps else 0
    q1, q3 = _quantile(prices, 0.25), _quantile(prices, 0.75)
    iqr = q3 - q1
    radius = max(5_000.0, median_gap * 1.5)
    if iqr > 0:
        radius = min(radius, max(5_000.0, iqr * 0.75))

    overall_median = statistics.median(prices)
    best_cluster: list[tuple[int, float, bool]] = []
    best_key: tuple[float, int, float, float, float] | None = None
    for center in sorted(set(prices)):
        cluster = [
            sample for sample in ordered if abs(sample[0] - center) <= radius
        ]
        total_weight = sum(weight for _price, weight, _sold in cluster)
        weighted_mean = sum(price * weight for price, weight, _sold in cluster) / (
            total_weight or 1.0
        )
        spread = cluster[-1][0] - cluster[0][0]
        key = (
            total_weight,
            len(cluster),
            -spread,
            -abs(weighted_mean - overall_median),
            # 모든 품질 지표가 같은 경우 저가 쪽으로 덤핑되는 순회 순서
            # 편향을 막는다. 상위 클러스터 우선은 오직 최종 동률일 때만 적용한다.
            weighted_mean,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_cluster = cluster

    return best_cluster


def _density_peak_average(samples: Sequence[tuple[int, float, bool]]) -> int:
    cluster = _density_peak_cluster(samples)
    total_weight = sum(weight for _price, weight, _sold in cluster)
    return round(
        sum(price * weight for price, weight, _sold in cluster)
        / (total_weight or 1.0)
    )


def _mapping_value(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    lowered = {str(key).casefold(): value for key, value in mapping.items()}
    return next(
        (
            lowered[key.casefold()]
            for key in keys
            if lowered.get(key.casefold()) not in (None, "")
        ),
        None,
    )


def _walk_mappings(value: object) -> Iterable[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


class PlatformScraper:
    """One public-search-page parser. No private endpoints or browser spoofing."""

    def __init__(self, config: PlatformConfig) -> None:
        self.config = config

    def parse(
        self, html: str, query: str, search_url: str | None = None, *, apply_filters: bool = True, metrics: dict | None = None
    ) -> list[MarketListing]:
        soup = BeautifulSoup(html, "html.parser")
        base_url = search_url or self.config.origin
        items: list[MarketListing] = []
        counts = Counter()
        for script in soup.select(
            'script[type="application/ld+json"], script#__NEXT_DATA__'
        ):
            try:
                payload = json.loads(script.string or script.get_text() or "")
            except (TypeError, json.JSONDecodeError):
                counts['invalid_json_blocks'] += 1
                continue
            items.extend(self._from_json(payload, query, base_url))

        for anchor in soup.find_all("a", href=True):
            if not isinstance(anchor, Tag):
                continue
            absolute_url = urljoin(base_url, str(anchor.get("href") or ""))
            path = urlparse(absolute_url).path
            if not any(marker in path for marker in self.config.item_path_markers):
                continue
            counts['html_candidate_cards'] += 1
            card = anchor
            for parent in (() if parse_price(_compact_text(anchor.get_text(' ', strip=True))) is not None else anchor.parents):
                if not isinstance(parent, Tag) or parent.name in {"body", "html"}:
                    break
                card = parent
                text = _compact_text(card.get_text(" ", strip=True))
                if parse_price(text) is not None and len(text) >= 5:
                    break
            text = _compact_text(card.get_text(" ", strip=True))
            price = parse_price(text)
            if price is None:
                counts['missing_price'] += 1
                continue
            title = self._title_from_anchor(anchor, text)
            if title:
                items.append(
                    MarketListing(
                        self.config.name,
                        title[:240],
                        price,
                        infer_status(text),
                        absolute_url,
                        query,
                    )
                )
            else:
                counts['missing_title'] += 1
        unique = self._deduplicate(items)
        counts['extracted_before_dedup'] = len(items)
        counts['dedup_or_limit_removed'] = len(items) - len(unique)
        if metrics is not None:
            metrics.update(counts)
        return [
            item
            for item in unique
            if not apply_filters or is_market_apparel_candidate(item)
        ]

    def _from_json(
        self, payload: object, query: str, base_url: str
    ) -> list[MarketListing]:
        items: list[MarketListing] = []
        for mapping in _walk_mappings(payload):
            candidate = (
                mapping.get("item")
                if isinstance(mapping.get("item"), Mapping)
                else mapping
            )
            if not isinstance(candidate, Mapping):
                continue
            title = _mapping_value(
                candidate, ("title", "name", "productName", "subject")
            )
            offer = (
                candidate.get("offers")
                if isinstance(candidate.get("offers"), Mapping)
                else {}
            )
            price_value = _mapping_value(
                candidate, ("price", "salePrice", "productPrice", "amount", "sellPrice")
            )
            if price_value is None and isinstance(offer, Mapping):
                price_value = _mapping_value(offer, ("price", "lowPrice", "amount"))
            price = parse_price(price_value)
            if not title or price is None:
                continue
            url_value = _mapping_value(candidate, ("url", "link", "productUrl", "path"))
            url = urljoin(base_url, str(url_value or "")) if url_value else ""
            status_value = _mapping_value(
                candidate, ("status", "state", "saleStatus", "availability", "soldOut")
            )
            if status_value is None:
                status_value = offer.get('availability')
            if isinstance(status_value, bool):
                status = ListingStatus.SOLD if status_value else ListingStatus.AVAILABLE
            else:
                status = infer_status(status_value)
            items.append(
                MarketListing(
                    self.config.name,
                    _compact_text(title)[:240],
                    price,
                    status,
                    url,
                    query,
                )
            )
        return items

    @staticmethod
    def _title_from_anchor(anchor: Tag, card_text: str) -> str:
        for attribute in ("aria-label", "title"):
            value = _compact_text(anchor.get(attribute))
            if value and parse_price(value) is None:
                return value
        image = anchor.find("img")
        if isinstance(image, Tag):
            alt = _compact_text(image.get("alt"))
            if alt:
                return alt
        match = PRICE_RE.search(card_text)
        title = card_text[: match.start()] if match else card_text
        words = SOLD_WORDS + AVAILABLE_WORDS
        return _compact_text(
            re.sub("|".join(map(re.escape, words)), "", title, flags=re.IGNORECASE)
        )

    @staticmethod
    def _deduplicate(items: Sequence[MarketListing]) -> list[MarketListing]:
        result: list[MarketListing] = []
        seen: set[tuple[str, int, str]] = set()
        for item in items:
            key = (_compact_text(item.title).casefold(), item.price, item.url)
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result[:100]

    async def search(
        self, session: aiohttp.ClientSession, query: str, fetcher: AsyncMarketCollector
    ) -> PlatformResult:
        url = self.config.search_url(query)
        if not await fetcher.allowed_by_robots(session, url):
            return PlatformResult(
                self.config.name, url, error="robots.txt에서 검색 경로를 허용하지 않음", outcome='robots_denied', query=query
            )
        try:
            html = await fetcher.fetch_text(session, url)
            metrics = {}
            listings = self.parse(html, query, url, apply_filters=False, metrics=metrics)
            if not listings:
                soup = BeautifulSoup(html, 'html.parser')
                visible = soup.get_text(' ', strip=True)
                empty = bool(re.search(r'검색\s*결과(?:가|는)?\s*없|검색결과\s*총\s*0\s*개|검색\s*결과\s*0\s*개|no results found', visible, re.I))
                blocked = bool(re.search(r'verify you are human|access denied|captcha|접근이 차단', str(soup.title or ''), re.I))
                return PlatformResult(
                    self.config.name,
                    url,
                    error='' if empty else ('접근 차단 페이지' if blocked else '상품 구조를 읽지 못함(JS 렌더링 또는 구조 변경 가능)'),
                    outcome='empty' if empty else ('access_blocked' if blocked else 'parse_failed'), query=query,
                    raw_count=len([a for a in soup.find_all('a', href=True) if any(marker in str(a.get('href')) for marker in self.config.item_path_markers)]),
                    parse_counts=metrics,
                )
            return PlatformResult(self.config.name, url, listings=listings, outcome='success', query=query, raw_count=len(listings), parsed_count=len(listings), parse_counts=metrics)
        except Exception as exc:  # noqa: BLE001 - isolate one volatile platform
            return PlatformResult(
                self.config.name, url, error=f"{type(exc).__name__}: {exc}", outcome=request_failure_kind(exc), query=query, http_status=getattr(exc, 'status', None)
            )


class BunjangScraper(PlatformScraper):
    def __init__(self) -> None:
        super().__init__(PLATFORMS[0])

    async def search(
        self, session: aiohttp.ClientSession, query: str, fetcher: AsyncMarketCollector
    ) -> PlatformResult:
        web_result = await super().search(session, query, fetcher)
        if web_result.listings:
            return web_result

        # The mobile search route can return only an application shell. Bunjang's
        # unauthenticated web client endpoint is the bounded fallback for that
        # case; no seller account, cookie, or private credential is used.
        params = urlencode(
            {
                "q": query,
                "order": "date",
                "page": 0,
                "n": 20,
                "stat_device": "w",
                "stat_category_required": 1,
                "req_ref": "search",
                "version": 4,
            }
        )
        api_url = f"https://api.bunjang.co.kr/api/1/find_v2.json?{params}"
        if not await fetcher.allowed_by_robots(session, api_url):
            return web_result
        try:
            payload = json.loads(
                await fetcher.fetch_text(
                    session, api_url, request_headers={"Accept": "application/json"}
                )
            )
            if not isinstance(payload, Mapping) or not isinstance(payload.get('list'), list):
                raise ValueError('번개장터 응답에 상품 list 배열이 없음')
            rows = payload['list']
            listings: list[MarketListing] = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, Mapping):
                    continue
                title = _compact_text(row.get("name"))
                price = parse_price(row.get("price"))
                if not title or price is None:
                    continue
                status_code = str(row.get("status") or "").strip()
                status = (
                    ListingStatus.AVAILABLE
                    if status_code in {"", "0", "1"}
                    else ListingStatus.SOLD
                )
                product_id = _compact_text(row.get("pid"))
                listings.append(
                    MarketListing(
                        self.config.name,
                        title[:240],
                        price,
                        status,
                        (
                            f"https://m.bunjang.co.kr/products/{product_id}"
                            if product_id
                            else ""
                        ),
                        query,
                    )
                )
            usable = self._deduplicate(listings)
            if usable:
                return PlatformResult(self.config.name, web_result.search_url, usable, outcome='success', query=query, raw_count=len(rows), parsed_count=len(usable), parse_counts={'invalid_rows': len(rows) - len(listings), 'dedup_or_limit_removed': len(listings) - len(usable)})
            if not rows:
                return PlatformResult(self.config.name, web_result.search_url, outcome='empty', query=query)
            return PlatformResult(self.config.name, web_result.search_url, error='상품 행은 있으나 가격/제목 파싱 실패', outcome='parse_failed', query=query, raw_count=len(rows))
        except Exception as exc:  # noqa: BLE001 - preserve isolated web failure
            detail = f"번개장터 JSON fallback 실패: {type(exc).__name__}: {exc}"
            return PlatformResult(
                self.config.name,
                web_result.search_url,
                error=f"{web_result.error}; {detail}" if web_result.error else detail,
                outcome=request_failure_kind(exc), query=query, http_status=getattr(exc, 'status', None),
            )


class KarrotScraper(PlatformScraper):
    def __init__(self) -> None:
        super().__init__(PLATFORMS[1])


class JoongnaScraper(PlatformScraper):
    def __init__(self) -> None:
        super().__init__(PLATFORMS[2])


class FruitsFamilyScraper(PlatformScraper):
    def __init__(self) -> None:
        super().__init__(PLATFORMS[3])


async def verify_research_pages(proposals: Sequence[MarketListing], *, report: list | None = None) -> list[MarketListing]:
    """Read a product's own price. Citations alone do not validate AI amounts."""
    collector = AsyncMarketCollector(timeout_seconds=5, retries=0)
    unique = {item.url: item for item in proposals}
    slots = asyncio.Semaphore(2)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6), headers={"User-Agent": DEFAULT_USER_AGENT}) as session:
        async def verify(item):
            async with slots:
                event = {'url': item.url, 'outcome': 'unverified'}
                if report is not None:
                    report.append(event)
                parsed = urlparse(item.url)
                config = next((config for config in PLATFORMS if parsed.hostname and
                               (parsed.hostname == urlparse(config.origin).hostname or parsed.hostname.endswith("." + (urlparse(config.origin).hostname or "").removeprefix("www.").removeprefix("m.")))), None)
                if config is None or not any(marker in parsed.path for marker in config.item_path_markers):
                    event['outcome'] = 'invalid_product_url'
                    return None
                try:
                    if not await collector.allowed_by_robots(session, item.url):
                        event['outcome'] = 'robots_denied'
                        return None
                    html = await collector.fetch_text(session, item.url)
                    soup = BeautifulSoup(html, "html.parser")
                    title_tag = soup.find("meta", property="og:title")
                    price_tag = soup.find("meta", property="product:price:amount")
                    currency_tag = soup.find("meta", property="product:price:currency")
                    title = str(title_tag.get("content") or "") if title_tag else ""
                    price = parse_price(price_tag.get("content")) if price_tag else None
                    currency = str(currency_tag.get("content") or "") if currency_tag else ""
                    verified_status = ListingStatus.UNKNOWN
                    if not price or currency != "KRW":
                        for script in soup.select('script[type="application/ld+json"]'):
                            try:
                                mappings = _walk_mappings(json.loads(script.string or script.get_text()))
                                for mapping in mappings:
                                    if mapping.get("@type") != "Product":
                                        continue
                                    offer = mapping.get("offers", {})
                                    if not isinstance(offer, Mapping) or offer.get("priceCurrency") != "KRW":
                                        continue
                                    product_url = str(mapping.get("url") or "")
                                    if product_url and urlparse(product_url).path.rstrip("/") != parsed.path.rstrip("/"):
                                        continue
                                    title = str(mapping.get("name") or title)
                                    price = parse_price(offer.get("price"))
                                    currency = "KRW"
                                    verified_status = infer_status(offer.get('availability'))
                                    break
                            except (ValueError, TypeError):
                                continue
                    if not title or not price or currency != "KRW":
                        event['outcome'] = 'price_parse_failed'
                        return None
                    verified = MarketListing(config.name, title, price, verified_status, item.url, item.query)
                    event.update(outcome='verified', price=price, title=title)
                    return verified
                except (aiohttp.ClientError, OSError, ValueError, TimeoutError) as exc:
                    event.update(outcome=request_failure_kind(exc), error=str(exc)[:400])
                    return None
        checked = await asyncio.gather(*(verify(item) for item in list(unique.values())[:8]))
    return [item for item in checked if item is not None]


class AsyncMarketCollector:
    """Fetch four public search pages concurrently with bounded global traffic."""

    _global_slots: ClassVar[threading.BoundedSemaphore] = threading.BoundedSemaphore(4)
    _robots_cache: ClassVar[dict[str, tuple[float, RobotFileParser | None]]] = {}
    _robots_lock: ClassVar[threading.RLock] = threading.RLock()
    _result_cache: ClassVar[dict[str, tuple[float, list[PlatformResult]]]] = {}
    _result_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(
        self,
        scrapers: Sequence[PlatformScraper] | None = None,
        *,
        timeout_seconds: float = 5.0,
        retries: int = 1,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.scrapers = list(
            scrapers
            or (
                BunjangScraper(),
                KarrotScraper(),
                JoongnaScraper(),
                FruitsFamilyScraper(),
            )
        )
        self.timeout_seconds = min(5.0, max(0.05, float(timeout_seconds)))
        self.retries = max(0, min(2, int(retries)))
        self.user_agent = user_agent

    async def collect(self, query: str) -> list[PlatformResult]:
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/ld+json;q=0.9",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
        }
        connector = aiohttp.TCPConnector(limit=4, limit_per_host=1)
        async with aiohttp.ClientSession(
            timeout=timeout, headers=headers, connector=connector
        ) as session:
            async def collect_one(scraper: PlatformScraper) -> PlatformResult:
                cache_key = repr(('market-v2', type(scraper).__name__, scraper.config.search_url(query), self.user_agent))
                with self._result_lock:
                    cached = self._result_cache.get(cache_key)
                    if cached and time.monotonic() - cached[0] < 300:
                        result = copy.deepcopy(cached[1][0])
                        result.cache_hit = True
                        return result
                trace = []
                token = _request_trace.set(trace)
                try:
                    # Queue time is not network time. aiohttp bounds each HTTP
                    # request after it obtains a global slot; eight product
                    # workers must not time out while merely waiting their turn.
                    result = await asyncio.wait_for(scraper.search(session, query, self), timeout=90)
                except TimeoutError:
                    result = PlatformResult(
                        scraper.config.name,
                        scraper.config.search_url(query),
                        error="TimeoutError: 대기 포함 플랫폼 작업 제한 90초 초과", outcome='timeout', query=query,
                    )
                except Exception as exc:  # noqa: BLE001 - isolate one platform
                    result = PlatformResult(
                        scraper.config.name,
                        scraper.config.search_url(query),
                        error=f"{type(exc).__name__}: {exc}", outcome=request_failure_kind(exc), query=query,
                    )
                finally:
                    _request_trace.reset(token)
                result.attempts = trace
                result.query = query
                if result.http_status is None:
                    result.http_status = next((event['http_status'] for event in reversed(trace) if 'http_status' in event), None)
                if result.listings and not result.error:
                    with self._result_lock:
                        if len(self._result_cache) >= 256:
                            self._result_cache.pop(next(iter(self._result_cache)))
                        self._result_cache[cache_key] = (time.monotonic(), [copy.deepcopy(result)])
                return result

            results = await asyncio.gather(
                *(collect_one(scraper) for scraper in self.scrapers),
                return_exceptions=True,
            )
        normalized: list[PlatformResult] = []
        for scraper, result in zip(self.scrapers, results, strict=True):
            if isinstance(result, BaseException):
                normalized.append(
                    PlatformResult(
                        scraper.config.name,
                        scraper.config.search_url(query),
                        error=str(result),
                    )
                )
            else:
                normalized.append(result)
        return normalized

    async def fetch_text(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        request_headers: Mapping[str, str] | None = None,
    ) -> str:
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            while not self._global_slots.acquire(blocking=False):
                await asyncio.sleep(0.02)
            try:
                started = time.monotonic()
                trace = _request_trace.get()
                async with session.get(
                    url, allow_redirects=True, headers=request_headers
                ) as response:
                    if trace is not None:
                        trace.append({'url': url, 'attempt': attempt + 1, 'http_status': response.status})
                    if response.status == 429 or 500 <= response.status < 600:
                        retry_after = response.headers.get("Retry-After", "")
                        delay = (
                            min(3.0, float(retry_after))
                            if retry_after.isdigit()
                            else 0.5 * (attempt + 1)
                        )
                        if attempt < self.retries:
                            await asyncio.sleep(delay)
                            continue
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        body.extend(chunk)
                        if len(body) > 5_000_000:
                            raise ValueError("응답이 5MB 제한을 초과함")
                    if trace is not None:
                        trace[-1].update(bytes=len(body), elapsed_seconds=round(time.monotonic() - started, 3))
                    return bytes(body).decode(
                        response.charset or "utf-8", errors="replace"
                    )
            except Exception as exc:  # noqa: BLE001 - retry transport/decoder failures
                last_error = exc
                if trace is not None:
                    trace.append({'url': url, 'attempt': attempt + 1, 'outcome': request_failure_kind(exc), 'error': str(exc)[:400]})
                transient = request_failure_kind(exc) in {'timeout', 'network_error', 'rate_limited'} or (getattr(exc, 'status', 0) or 0) >= 500
                if not transient:
                    break
                if attempt < self.retries:
                    await asyncio.sleep(0.5 * (attempt + 1))
            finally:
                self._global_slots.release()
        assert last_error is not None
        raise last_error

    async def allowed_by_robots(self, session: aiohttp.ClientSession, url: str) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        now = asyncio.get_running_loop().time()
        with self._robots_lock:
            cached = self._robots_cache.get(origin)
        if cached and now - cached[0] < 3_600:
            policy = cached[1]
            return True if policy is None else policy.can_fetch(self.user_agent, url)
        policy: RobotFileParser | None = None
        try:
            robots_url = f"{origin}/robots.txt"
            text = await self.fetch_text(session, robots_url)
            policy = RobotFileParser(robots_url)
            policy.parse(text.splitlines())
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, ValueError):
            policy = None
        with self._robots_lock:
            self._robots_cache[origin] = (now, policy)
        return True if policy is None else policy.can_fetch(self.user_agent, url)


def generate_seo_title(
    *,
    brand: str,
    category: str,
    size: str = "",
    color: str = "",
    features: Sequence[str] | None = None,
) -> str:
    leaf = _compact_text(category).split(">")[-1].strip()
    parts = [
        f"[{_compact_text(size)}]" if _compact_text(size) else "",
        _compact_text(brand),
    ]
    parts.extend(_compact_text(feature) for feature in (features or [])[:2])
    parts.extend((leaf, _compact_text(color)))
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        key = re.sub(r"\W+", "", part).casefold()
        if part and key and key not in seen:
            seen.add(key)
            result.append(part)
    return " ".join(result)[:80].strip()


def generate_description(
    *,
    brand: str,
    category: str,
    size: str = "",
    color: str = "",
    features: Sequence[str] | None = None,
    estimated_measurements: Mapping[str, object] | None = None,
) -> str:
    lines = [
        f"브랜드: {_compact_text(brand) or '확인 필요'}",
        f"카테고리: {_compact_text(category) or '의류'}",
        f"표기 사이즈: {_compact_text(size) or '사진 및 실측 확인'}",
        f"색상: {_compact_text(color) or '사진 참고'}",
    ]
    feature_text = ", ".join(
        filter(None, (_compact_text(item) for item in (features or [])))
    )
    if feature_text:
        lines.append(f"주요 특징: {feature_text}")
    if estimated_measurements:
        measurements = ", ".join(
            f"{_compact_text(key)} {_compact_text(value)}"
            for key, value in estimated_measurements.items()
            if value not in (None, "")
        )
        if measurements:
            lines.append(
                f"실측 추정: {measurements} (측정 방식에 따라 오차가 있을 수 있습니다.)"
            )
    lines.extend(
        (
            "",
            "빈티지·중고 상품 특성상 미세한 사용감이 있을 수 있습니다.",
            "구매 전 사진과 기재된 상태·사이즈를 반드시 확인해 주세요.",
        )
    )
    return "\n".join(lines)


def generate_hashtags(
    *,
    brand: str,
    category: str,
    size: str = "",
    color: str = "",
    features: Sequence[str] | None = None,
) -> list[str]:
    candidates = [
        brand,
        *re.split(r">|/", category),
        color,
        size,
        *(features or []),
        "빈티지",
        "중고의류",
    ]
    tags: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        tag = re.sub(r"[^0-9A-Za-z가-힣]", "", _compact_text(candidate))
        key = tag.casefold()
        if len(tag) >= 2 and key not in seen:
            seen.add(key)
            tags.append(tag)
        if len(tags) >= 10:
            break
    for tag in ("데일리룩", "세컨핸드", "구제의류"):
        if len(tags) >= 5:
            break
        if tag.casefold() not in seen:
            tags.append(tag)
            seen.add(tag.casefold())
    return tags[:10]


def build_source_summary(
    results: Sequence[PlatformResult],
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Return stable per-platform usable listing counts for the UI and logs."""

    valid_counts = Counter(
        listing.platform
        for result in results
        for listing in result.listings
        if MIN_VALID_PRICE <= listing.price <= MAX_VALID_PRICE
        and is_clothing_listing(listing, gender_target)
    )
    labels = (
        ("번개장터", ("번개장터",)),
        ("당근", ("당근", "당근마켓")),
        ("중고나라", ("중고나라",)),
        ("후르츠", ("후르츠", "후르츠패밀리", "후루츠패밀리")),
    )
    return ", ".join(
        f"{label}({sum(valid_counts[name] for name in names)})"
        for label, names in labels
    )


class MarketPriceScraper:
    """Cache-aware synchronous facade over the asynchronous market collector."""

    def __init__(
        self,
        knowledge_base: KnowledgeBase,
        search_provider: Callable[[str, str, str], list[int]] | None = None,
        *,
        collector: AsyncMarketCollector | None = None,
        recommendation_ratio: float = 0.90,
        research_provider: Callable[..., list[MarketListing]] | None = None,
    ) -> None:
        self.knowledge_base = knowledge_base
        self.search_provider = search_provider
        self.collector = collector or AsyncMarketCollector()
        self.recommendation_ratio = 0.90
        self.research_provider = research_provider

    @staticmethod
    def _disabled() -> bool:
        return os.getenv("NINETY_NINE_DISABLE_SCRAPING", "").strip().casefold() in {
            "1",
            "true",
            "yes",
            "on",
        }

    async def estimate_async(
        self,
        brand: str,
        category: str,
        style_code: str,
        *,
        search_keywords: Sequence[str] | str | None = None,
        size: str = "",
        color: str = "",
        condition: str = "중고",
        condition_notes: str = "",
        features: Sequence[str] | None = None,
        estimated_measurements: Mapping[str, object] | None = None,
        ai_suggested_price: int = 0,
        gender_target: object | None = None,
        product_id: str = "",
        progress_callback: Callable[[int], None] | None = None,
        cancel_token: Any = None,
    ) -> dict[str, Any]:
        progress = progress_callback or (lambda _value: None)
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        target = _resolve_gender_target(
            gender_target,
            search_keywords,
            brand,
            category,
        )
        precise_query = build_search_query(
            search_keywords,
            brand=brand,
            category=category,
            style_code=style_code,
            features=features,
            gender_target=target,
        )
        cached = self.knowledge_base.get_cached_product(brand, category, style_code)
        cached_price = int((cached or {}).get("confirmed_price") or 0)
        progress(10)
        platform_results: list[PlatformResult] = []
        selected_listings: list[MarketListing] = []
        provider_prices: list[int] = []
        short_query = build_wide_search_query(
            brand=brand,
            category=category,
            features=features,
            gender_target=target,
        )
        precise_stats = PriceStatistics()
        short_stats = PriceStatistics()
        selected_tier = "none"
        fallback_executed = False
        expanded_queries: list[str] = []
        stage_diagnostics: list[dict[str, Any]] = []
        query_results: dict[str, list[PlatformResult]] = {}
        stage_count = 0

        async def collect_stage(query: str, tier: str, provided: list[PlatformResult] | None = None) -> list[MarketListing]:
            nonlocal stage_count
            key = query.casefold()
            reused = provided is None and key in query_results
            if provided is None and not reused:
                if stage_count:
                    await asyncio.sleep(SEARCH_STAGE_INTERVAL_SECONDS)
                stage_count += 1
                query_results[key] = await self.collector.collect(query)
            results = provided if provided is not None else query_results[key]
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            accepted = []
            aliases = market_brand_aliases(brand)
            brand_words = {word.casefold() for alias in aliases for word in re.findall(r'[A-Za-z0-9가-힣]+', alias)}
            category_words = {word.casefold() for terms, output in CORE_CATEGORY_RULES for word in (*terms, output)}
            extra_terms = tuple(token for token in _query_relevance_tokens(query) if token not in brand_words | category_words | {'키즈', '주니어', 'kids', 'junior'})
            for result in results:
                # Parse first; comparison criteria are applied only at this stage.
                bound = [replace(item, query=query, comparison_brand=brand, comparison_category=category,
                                 comparison_style=style_code if tier == 'precise' else '',
                                 comparison_features=extra_terms if tier == 'precise' and not style_code else ()) for item in result.listings]
                rejected = Counter()
                examples = {}
                kept = []
                for item in bound:
                    reason = listing_rejection_reason(item, target)
                    if reason:
                        rejected[reason] += 1
                        examples.setdefault(reason, item.title)
                    else:
                        kept.append(item)
                accepted.extend(kept)
                observed = replace(result, listings=bound, query=query)
                if not reused:
                    platform_results.append(observed)
                outcome = result.outcome or ('request_failed' if result.error else ('success' if bound else 'empty'))
                stage_diagnostics.append({
                    'stage': tier, 'query': query, 'platform': result.platform, 'search_url': result.search_url,
                    'outcome': outcome, 'error': result.error, 'http_status': result.http_status,
                    'cache_hit': result.cache_hit or reused, 'raw_count': result.raw_count or len(bound),
                    'parsed_count': result.parsed_count or len(bound), 'accepted_count': len(kept),
                    'filter_counts': dict(rejected), 'filter_examples': examples, 'requests': result.attempts,
                    'parse_counts': result.parse_counts,
                    'relaxed_conditions': [] if tier == 'precise' else ['style_code', 'decorative_features', 'query_gender_word'],
                    'retained_conditions': ['brand_aliases', 'garment_type', 'audience', 'single_item', 'existing_price_policy'],
                    'size_color_filter': 'not_applied',
                })
            return _deduplicate_listings(accepted)

        if self.search_provider is not None:
            provider_prices = list(self.search_provider(brand, category, style_code))
            stats = calculate_price_statistics(
                (),
                extra_prices=provider_prices,
                reference_price=ai_suggested_price,
                gender_target=target,
            )
            selected_tier = "injected" if stats.sample_count else "none"
        elif not self._disabled():
            precise_listings: list[MarketListing] = []
            if precise_query:
                precise_listings = await collect_stage(precise_query, 'precise')
                precise_stats = calculate_price_statistics(
                    precise_listings,
                    reference_price=ai_suggested_price,
                    gender_target=target,
                )
            progress(45)
            if precise_stats.sample_count >= MIN_PRECISE_SAMPLES:
                selected_tier = "precise"
                selected_listings = precise_listings
                stats = precise_stats
            else:
                fallback_executed = bool(short_query)
                short_listings: list[MarketListing] = []
                if short_query:
                    short_listings = await collect_stage(short_query, 'similar')
                    short_stats = calculate_price_statistics(
                        short_listings,
                        reference_price=ai_suggested_price,
                        gender_target=target,
                    )
                if short_stats.sample_count:
                    selected_tier = "similar"
                    selected_listings = short_listings
                    stats = short_stats
                else:
                    # Keep real precise samples even when the wider page fails.
                    selected_listings = precise_listings
                    stats = precise_stats
                    selected_tier = "precise" if stats.sample_count else "none"
            suspicious = bool(stats.recommended and ai_suggested_price > 0 and
                              (stats.recommended > ai_suggested_price * 4 or stats.recommended < ai_suggested_price / 4))
            if stats.sample_count < MIN_PRECISE_SAMPLES or suspicious:
                aliases = market_brand_aliases(brand)
                core_category = _core_category(category)
                synonyms = {"자켓": "재킷", "후드집업": "후드 집업", "집업": "져지", "팬츠": "바지", "목도리": "머플러", "모자": "모자", "가방": "가방", "원피스": "드레스"}
                # Remove restrictive style/gender words but still filter audience.
                # Alias variants share the existing bounded expansion budget.
                variants = [f"{alias} {core_category}" for alias in aliases[:2]]
                variants += [f"{alias} {synonyms.get(core_category, core_category)}" for alias in aliases[:2]]
                seen = {precise_query.casefold(), short_query.casefold()}
                pooled = list(selected_listings)
                expansion_count = 0
                for query in variants:
                    if query.casefold() in seen or not core_category:
                        continue
                    seen.add(query.casefold())
                    if expansion_count >= 2:
                        break
                    expansion_count += 1
                    expanded_queries.append(query)
                    if cancel_token is not None:
                        cancel_token.raise_if_cancelled()
                    pooled.extend(await collect_stage(query, 'similar'))
                    selected_listings = _deduplicate_listings(pooled)
                    stats = calculate_price_statistics(selected_listings, reference_price=ai_suggested_price, gender_target=target)
                    suspicious = bool(stats.recommended and ai_suggested_price > 0 and
                                      (stats.recommended > ai_suggested_price * 4 or stats.recommended < ai_suggested_price / 4))
                    if stats.sample_count >= MIN_PRECISE_SAMPLES and not suspicious:
                        break
                if self.research_provider is not None and (stats.sample_count < MIN_PRECISE_SAMPLES or suspicious):
                    if cancel_token is not None:
                        cancel_token.raise_if_cancelled()
                    # The provider must return cited listings, never an invented price.
                    research_error = ""
                    try:
                        researched = await asyncio.to_thread(self.research_provider, brand, category, target.value)
                    except Exception as exc:
                        if cancel_token is not None:
                            cancel_token.raise_if_cancelled()
                        if re.search(r"HTTP (401|402|403)", str(exc)):
                            raise
                        researched = []
                        research_error = f"웹 검색 보강 실패: {type(exc).__name__}: {exc}"
                    # Reuse the same comparable filters and diagnostics for research.
                    research_diagnostics = getattr(getattr(self.research_provider, '__self__', None), 'last_research_diagnostics', {})
                    research_outcome = 'success' if researched else ('unverified' if research_diagnostics.get('proposed') else 'empty')
                    research_results = [PlatformResult("OpenRouter 웹 검색", short_query, listings=researched, error=research_error,
                        outcome='request_failed' if research_error else research_outcome, query=short_query)]
                    pooled.extend(await collect_stage(short_query, 'similar', research_results))
                    stage_diagnostics[-1]['research_verification'] = getattr(getattr(self.research_provider, '__self__', None), 'last_research_diagnostics', {})
                    selected_listings = _deduplicate_listings(pooled)
                    stats = calculate_price_statistics(selected_listings, reference_price=ai_suggested_price, gender_target=target)
                    expanded_queries.append("OpenRouter 웹 검색")
                if stats.sample_count:
                    selected_tier = "similar"
                    short_stats = stats
                fallback_executed = True
        else:
            stats = PriceStatistics()
        progress(75)
        recommended_price = stats.recommended if stats.sample_count else 0
        price_candidates = _effective_listings(selected_listings, target)
        iqr_prices = Counter(remove_iqr_outliers(clean_prices(item.price for item in price_candidates)))
        after_iqr = []
        for item in price_candidates:
            if iqr_prices[item.price] > 0:
                after_iqr.append(item)
                iqr_prices[item.price] -= 1
        cluster_prices = Counter(item.price for item in after_iqr)
        if len(after_iqr) >= MIN_PRECISE_SAMPLES:
            cluster_prices = Counter(price for price, _weight, _sold in _density_peak_cluster([
                (item.price, _listing_relevance_weight(item) * (1.5 if item.status == ListingStatus.SOLD else 1.0), item.status == ListingStatus.SOLD)
                for item in after_iqr]))
        used_listings = []
        for item in after_iqr:
            if cluster_prices[item.price] > 0:
                used_listings.append(item)
                cluster_prices[item.price] -= 1
        failure_counts = Counter(stage['outcome'] for stage in stage_diagnostics if stage['error'] and not stage['cache_hit'])
        for stage in stage_diagnostics:
            for verification in stage.get('research_verification', {}).get('verification', []):
                if verification.get('outcome') in {'http_error', 'rate_limited', 'timeout', 'access_blocked', 'robots_denied', 'network_error', 'price_parse_failed'}:
                    failure_counts['research_' + verification['outcome']] += 1
        no_result_count = sum(stage['outcome'] == 'empty' and not stage['cache_hit'] for stage in stage_diagnostics)
        filtered_count = sum(stage['parsed_count'] > 0 and stage['accepted_count'] == 0 for stage in stage_diagnostics)
        if stats.sample_count:
            price_basis = 'same_model' if style_code and selected_tier == 'precise' else 'similar'
            confidence = 'medium' if stats.valid_count >= 3 else 'low'
            if price_basis == 'same_model' and stats.valid_count >= 5:
                confidence = 'high'
            final_reason = f"{'품번 일치 매물' if price_basis == 'same_model' else '동일 브랜드·품목 비교 매물'} {stats.valid_count}개 가격으로 산정; 중심가격의 90%를 기존 1,000원 단위로 반올림"
        elif ai_suggested_price > 0:
            price_basis, confidence = 'ai_estimate', 'low'
            final_reason = '검증된 비교 매물 부족. AI 추정값은 참고값으로만 보존하며 기존 정책에 따라 판매가에 자동 대입하지 않음'
        elif failure_counts:
            price_basis, confidence = 'search_failed', 'none'
            final_reason = '정상 검색·비교 필터에서도 유효 표본을 확보하지 못했고 일부 요청/원문 검증은 실패함. 매물 부재로 단정할 수 없으며 근거 부족으로 가격 미산출'
        else:
            price_basis, confidence = 'insufficient_evidence', 'none'
            final_reason = '정상 빈 검색 또는 비교 조건 제외로 유효 표본 없음; 임의 가격을 만들지 않음'
        pricing_details = {
            'basis': price_basis, 'confidence': confidence, 'reason': final_reason,
            'sample_count': stats.valid_count, 'valid_before_cluster': stats.sample_count,
            'raw_sample_count': stats.raw_count, 'iqr_excluded': stats.outlier_count,
            'cluster_excluded': max(0, stats.sample_count - stats.valid_count),
            'range': [stats.minimum, stats.maximum], 'price': recommended_price,
            'ai_reference': max(0, int(ai_suggested_price or 0)), 'request_failures': dict(failure_counts),
            'empty_searches': no_result_count, 'all_filtered_stages': filtered_count,
            'brand_aliases': market_brand_aliases(brand), 'stages': stage_diagnostics,
            'comparables': [{'platform': item.platform, 'title': item.title, 'price': item.price, 'url': item.url, 'status': item.status.value} for item in used_listings],
            'precise_samples': precise_stats.valid_count, 'similar_samples': short_stats.valid_count,
        }
        source_parts: list[str] = []
        if selected_tier == "precise":
            source_parts.append("동일 품번 시세" if price_basis == 'same_model' else "동일 브랜드·품목 참고가")
        elif selected_tier == "similar":
            source_parts.append("유사 상품 참고가")
        if provider_prices:
            source_parts.append("주입된 시세 공급자")
        if not source_parts:
            source_parts.append({'ai_estimate': '근거 부족 AI 추정값(참고용)', 'search_failed': '검색·파싱 실패로 가격 미산출', 'insufficient_evidence': '비교 근거 부족으로 가격 미산출'}.get(price_basis, '가격 미산출'))
        if stats.sample_count == 0 and ai_suggested_price > 0:
            source_parts.append("AI 참고가 제공")
        if platform_results:
            if failure_counts:
                source_parts.append('검색 진단 ' + ', '.join(f'{key} {count}건' for key, count in failure_counts.items()))
            if no_result_count:
                source_parts.append(f'정상 빈 검색 {no_result_count}건')
        if selected_tier == "precise":
            source_summary = _tier_source_summary(
                "동일 품번 표본" if price_basis == 'same_model' else "유사 품목 표본", used_listings, target
            )
        elif selected_tier == "similar":
            source_summary = _tier_source_summary(
                "유사 품목 표본", used_listings, target
            )
        elif selected_tier == "injected":
            source_summary = build_source_summary((), target)
        else:
            source_summary = _tier_source_summary("검증 표본 없음", (), target)
        title = generate_seo_title(
            brand=brand, category=category, size=size, color=color, features=features
        )
        description = generate_description(
            brand=brand,
            category=category,
            size=size,
            color=color,
            features=features,
            estimated_measurements=estimated_measurements,
        )
        hashtags = generate_hashtags(
            brand=brand, category=category, size=size, color=color, features=features
        )
        raw_prices: list[dict[str, Any]] = [
            {
                "platform": listing.platform,
                "title": listing.title,
                "price": listing.price,
                "status": listing.status.value,
                "url": listing.url,
                "query": listing.query,
            }
            for result in platform_results
            for listing in result.listings
        ]
        raw_prices.extend(
            {
                "platform": "injected",
                "title": "주입된 시세 표본",
                "price": price,
                "status": ListingStatus.UNKNOWN.value,
                "url": "",
                "query": precise_query,
            }
            for price in provider_prices
        )
        scraper_errors = [
            {
                "platform": result.platform,
                "query": result.search_url,
                "error": result.error,
            }
            for result in platform_results
            if result.error
        ]
        def listing_identity(item):
            return (item.platform, item.url or item.title, item.price)
        selected_ids = {listing_identity(item) for item in selected_listings}
        density_prices = Counter(item.price for item in used_listings)
        filtered_outliers: list[dict[str, Any]] = []
        for result in platform_results:
            for listing in result.listings:
                reason = ""
                if not is_clothing_listing(listing, target):
                    reason = listing_rejection_reason(listing, target)
                elif not MIN_VALID_PRICE <= listing.price <= MAX_VALID_PRICE:
                    reason = "invalid_price"
                elif selected_tier in {"precise", "similar"} and listing_identity(listing) not in selected_ids:
                    reason = "unselected_search_tier_or_duplicate"
                elif selected_tier in {"precise", "similar"}:
                    if density_prices[listing.price] > 0:
                        density_prices[listing.price] -= 1
                    else:
                        reason = "outside_density_peak"
                if reason:
                    filtered_outliers.append(
                        {
                            "platform": listing.platform,
                            "title": listing.title,
                            "price": listing.price,
                            "reason": reason,
                        }
                    )
        selected_query = short_query if selected_tier == "similar" else precise_query
        diagnostics.log_scraper(
            product_id or style_code or "unknown",
            selected_query,
            raw_prices,
            filtered_outliers,
            stats.density_average,
            recommended_price,
            scraper_errors,
            stages=stage_diagnostics, decision=pricing_details,
        )
        progress(100)
        return {
            "query": selected_query,
            "pricing_details": pricing_details,
            "price_basis": price_basis,
            "confidence": confidence,
            "pricing_reason": final_reason,
            "precise_query": precise_query,
            "short_query": short_query,
            "wide_query": short_query,
            "used_wide_search": fallback_executed,
            "expanded_queries": expanded_queries,
            "hybrid_search_used": False,
            "selected_tier": selected_tier,
            "gender_target": target.value,
            "precise_sample_count": precise_stats.sample_count,
            "short_sample_count": short_stats.sample_count,
            "market_price_min": stats.minimum,
            "market_price_max": stats.maximum,
            "density_avg": stats.density_average,
            "recommended_price": recommended_price,
            "sale_price": recommended_price,
            "ai_suggested_price": max(0, int(ai_suggested_price or 0)),
            "confirmed_price_reference": cached_price,
            "source_summary": source_summary,
            # Backward-compatible aliases consumed by the current desktop UI.
            "average": stats.density_average,
            "minimum": stats.minimum,
            "maximum": stats.maximum,
            "recommended": recommended_price,
            "median": stats.median,
            "q1": stats.q1,
            "q3": stats.q3,
            "sample_count": stats.valid_count,
            "valid_before_cluster": stats.sample_count,
            "sold_count": stats.sold_count,
            "source": " / ".join(source_parts),
            "seo_title": title,
            "description": description,
            "hashtags": hashtags,
            "listings": [asdict(item) for item in used_listings],
            "platforms": [asdict(result) for result in platform_results],
        }

    def estimate(
        self,
        brand: str,
        category: str,
        style_code: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        coroutine = self.estimate_async(brand, category, style_code, **kwargs)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                return asyncio.run(coroutine)
            except Exception:
                diagnostics.log_system_error("core.scraper", traceback.format_exc())
                raise
        result: dict[str, Any] = {}
        error: list[Exception] = []

        def runner() -> None:
            try:
                result.update(asyncio.run(coroutine))
            except Exception as exc:  # noqa: BLE001 - forwarded to sync caller
                diagnostics.log_system_error("core.scraper", traceback.format_exc())
                error.append(exc)

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join()
        if error:
            raise error[0]
        return result
