from __future__ import annotations

import json
import asyncio

import pytest
from openpyxl import load_workbook

from core.catalog_normalization import (canonical_brand, constrain_ai_updates,
    enforce_audience_guardrail, normalize_size, synchronize_product_text)
from core.catalog_categories import BUNJANG_LEAVES_BY_ID, KIDS_CATEGORY_ID_MAP, template_size_options
from core.exporter import _official_row, default_template_path, resolve_category_id, WOMEN_CATEGORY_ID_MAP
from core.scraper import MarketListing, MarketPriceScraper, PlatformResult, is_clothing_listing
from core.knowledge_base import KnowledgeBase
from core.vision import PreparedImage, VisionError, create_provider, VisionConfig
from core.ai_routing import RoutedOpenRouterProvider, ROLE_MODELS
from core.models import ProductItem


@pytest.mark.parametrize("raw,evidence,expected", [
    ("81-175", ["SIZE 66"], "66"), ("85-160", ["55"], "55"),
    ("90-82-175", ["SIZE M"], "M"), ("81-175 / 90", [], "90"),
    ("81-175", [], "확인 필요"), ("140", [], "140"),
    ("66", ["81-175"], "66"),
])
def test_body_measurements_never_override_retail_size(raw, evidence, expected):
    assert normalize_size(raw, evidence=evidence) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [("87-94-167", "85"), ("103-90-175", "105")],
)
def test_three_part_body_measurements_estimate_nearest_common_size(raw, expected):
    assert normalize_size(raw) == expected
    assert normalize_size("확인 필요", evidence=[raw]) == expected


def test_explicit_retail_size_still_wins_over_body_measurement():
    assert normalize_size("87-94-167", evidence=["SIZE 90"]) == "90"


@pytest.mark.parametrize(
    "raw,evidence,expected",
    [
        ("82cm", [], "32"),
        ("허리둘레 88cm", [], "35"),
        ("82", ["허리둘레 82cm"], "32"),
        ("확인 필요", ["WAIST 82 CM"], "32"),
        ("32인치", [], "32"),
    ],
)
def test_bottom_waist_measurements_normalize_to_inches(raw, evidence, expected):
    assert normalize_size(raw, evidence=evidence, category="하의 > 데님/청바지") == expected


def test_waist_measurement_conversion_requires_bottom_category():
    assert normalize_size("82cm", category="재킷") == "82cm"


@pytest.mark.parametrize(
    "raw,category,expected",
    [
        ("55", "여성의류 슬랙스/팬츠", "55"),
        ("66", "여성의류 슬랙스/팬츠", "66"),
        ("100", "트레이닝/조거 팬츠", "100"),
        ("120", "남아 바지", "120"),
    ],
)
def test_bottom_numeric_labels_are_not_converted_as_waist_cm(raw, category, expected):
    assert normalize_size(raw, category=category) == expected


def test_accessory_modifiers_do_not_hide_garment_category():
    assert resolve_category_id("벨트 원피스", "WOMEN") == WOMEN_CATEGORY_ID_MAP["여성의류 미디 원피스"]
    assert resolve_category_id("스카프 블라우스", "WOMEN") == WOMEN_CATEGORY_ID_MAP["여성의류 블라우스"]
    assert resolve_category_id("후드 모자 점퍼", "MEN") == 320300200
    assert resolve_category_id("데님 가방", "WOMEN") == 430100999
    assert resolve_category_id("데님 모자", "MEN") == 400070999


def test_adult_audience_guardrail_restores_adult_and_cleans_kids_prefix():
    gender, category = enforce_audience_guardrail(
        "KIDS", "남아 니트", brand="우영미 / WOOYOUNGMI", size="48"
    )
    assert (gender, category) == ("MEN", "니트")
    assert resolve_category_id(category, gender) == 320210700
    assert enforce_audience_guardrail("KIDS", "남아 니트", brand="MAISON MARGIELA",
                                      size="50", evidence=["KID MOHAIR 50%"])[0] == "MEN"
    assert enforce_audience_guardrail("KIDS", "여아 원피스", size="130",
                                      evidence=["BOYS L(14-16)"])[0] == "KIDS"
    assert enforce_audience_guardrail("MEN", "원피스", size="Free")[0] == "WOMEN"


def test_manual_audience_is_preserved_and_accessory_size_prefix_is_removed():
    manual = ProductItem(image_paths=[], gender_target="KIDS", category="남아 니트", size="48",
                         manual_fields={"gender_target"})
    assert constrain_ai_updates(manual, {"gender_target": "MEN"})["gender_target"] == "KIDS"
    bag = ProductItem(image_paths=[], category="백팩", size="확인 필요", title="[기타] 버버리 백팩")
    synchronize_product_text(bag)
    assert bag.size == "Free"
    assert not bag.title.startswith("[")


def test_bunjang_index_contains_all_668_official_terminal_categories():
    assert len(BUNJANG_LEAVES_BY_ID) == 668
    assert resolve_category_id("430500") == 430500
    assert resolve_category_id("가방/지갑 > 남성지갑") == 430500
    assert resolve_category_id("여성의류 > 상의 > 블라우스", "WOMEN") == 310260500
    assert resolve_category_id("데님 가방", "MEN") == 430100999
    assert resolve_category_id("남주니어 상하복", "KIDS") == 500115008
    assert resolve_category_id("베이비 싸개/배냇저고리", "KIDS") == 500110010
    assert resolve_category_id("여아 속옷/잠옷", "KIDS") == 500111011


def test_band_catalog_normalizes_inferred_body_and_waist_sizes():
    from core.band_catalog import BandCatalog
    from core.band_jobs import BandJob

    body_job = BandJob([], "", "", audience="남성")
    BandCatalog.apply(
        body_job,
        {"brand": "브랜드", "size": "확인 필요", "size_evidence": "87-94-167", "category": "셔츠"},
    )
    assert body_job.size == "85"

    pants_job = BandJob([], "", "", audience="남성")
    BandCatalog.apply(
        pants_job,
        {"brand": "브랜드", "size": "82", "size_evidence": "허리둘레 82cm", "category": "바지"},
    )
    assert pants_job.size == "32"

    unknown_job = BandJob([], "", "", audience="남성")
    BandCatalog.apply(
        unknown_job,
        {"brand": "브랜드", "size": "확인 필요", "size_evidence": "", "category": "셔츠"},
    )
    assert unknown_job.size == ""
    assert "확인 필요" not in unknown_job.content
    assert "Free" not in unknown_job.content


def test_verified_brand_is_not_replaced_by_ocr_or_styling_mentions():
    assert canonical_brand("DAKS", ["HAZZYS 코디"]) == "닥스 / DAKS"
    assert canonical_brand("다크스") == "닥스 / DAKS"
    assert canonical_brand("하찌스") == "헤지스 / HAZZYS"
    assert canonical_brand("UNKNOWN LABEL", ["DAKS"]) == "UNKNOWN LABEL"


@pytest.mark.parametrize("category,target,expected", [
    ("니트 롱 원피스", "WOMEN", 310120030),
    ("데님 미니 스커트", "WOMEN", 310130040),
    ("롱 드레스", "WOMEN", 310120030),
    ("니트 비니", "MEN", 400070500),
    ("목도리", "WOMEN", 400120100),
    ("여성 크로스백", "WOMEN", 430100200),
    ("백팩", "MEN", 430200400),
    ("아동 백팩", "KIDS", 500116002),
    ("비니", "KIDS", 500116003),
    ("남주니어 반바지", "KIDS", 500115002),
    ("여아 셔츠 원피스", "KIDS", 500111003),
])
def test_shape_and_audience_select_real_leaf(category, target, expected):
    assert resolve_category_id(category, target) == expected


def test_unknown_kids_audience_does_not_export_as_maternity():
    assert 500118006 not in KIDS_CATEGORY_ID_MAP.values()
    assert resolve_category_id("키즈 셔츠", "KIDS") == KIDS_CATEGORY_ID_MAP["남아 셔츠"]
    assert resolve_category_id("주니어패딩", "KIDS") == KIDS_CATEGORY_ID_MAP["남주니어 자켓"]
    assert resolve_category_id("패딩/다운", "KIDS") == KIDS_CATEGORY_ID_MAP["남아 자켓"]


@pytest.mark.parametrize("category,target,size,column,value", [
    ("여성 미디 스커트", "WOMEN", "66", 5, "기타"),
    ("원피스", "WOMEN", "55", 4, "기타"),
    ("셔츠", "MEN", "90", 4, "90"),
    ("셔츠", "MEN", "XXS", 4, "2XS"),
    ("바지", "WOMEN", "27", 5, "27"),
    ("모자", "MEN", "M", None, None),
    ("남주니어 셔츠", "KIDS", "140", None, None),
])
def test_export_options_follow_real_template(category, target, size, column, value):
    w = load_workbook(default_template_path())
    options = template_size_options(w.active)
    row = _official_row({"category": category, "gender_target": target, "size": size}, prefer_studio_images=False, size_options=options)
    assert size in row[24]
    for c in (4, 5):
        assert row[c] == (value if c == column else None)
        if row[c] is not None:
            assert row[2] in options[c][0]
            assert row[c] in options[c][1]
    w.close()


def test_prices_reject_wrong_brand_and_category_but_accept_accessories():
    assert not is_clothing_listing(MarketListing("test", "나이키 코트", 25000, query="닥스 코트"))
    assert not is_clothing_listing(MarketListing("test", "닥스 셔츠", 25000, query="닥스 코트"))
    assert is_clothing_listing(MarketListing("test", "닥스 넥타이", 5000, query="닥스 넥타이"))


def test_missing_prices_expand_english_brand_and_keep_cited_samples(tmp_path):
    class Collector:
        def __init__(self):
            self.calls = []
        async def collect(self, query):
            self.calls.append(query)
            listings = [MarketListing("test", "DAKS 자켓", price, url=f"https://example.test/{price}", query=query) for price in (21000, 22000, 23000)] if query == "DAKS 자켓" else []
            return [PlatformResult("test", "https://example.test", listings)]
    collector = Collector()
    result = MarketPriceScraper(KnowledgeBase(tmp_path / "price.db"), collector=collector).estimate("닥스 / DAKS", "자켓", "")
    assert "DAKS 자켓" in collector.calls
    assert result["sample_count"] == 3
    assert result["recommended_price"] > 0


def test_role_routing_reuses_key_and_preserves_anchor_identity(monkeypatch):
    import core.ai_routing as routing
    calls = []
    facts = {"brand": "닥스 / DAKS", "size": "66", "category": "여성 롱 원피스", "gender_target": "WOMEN", "material": "면", "condition": "사용감 적음", "condition_notes": "", "features": []}
    draft = {**facts, "brand": "다크스", "size": "81-175", "vintage_era": "확인 필요", "estimated_measurements": {"shoulder_cm": None, "chest_cm": None, "sleeve_cm": None, "length_cm": None, "waist_cm": None, "confidence": "low"}, "seo_title": "[66] 닥스 원피스", "description": "사진으로 확인한 닥스 원피스입니다.", "hashtags": [], "search_keywords": ["닥스 원피스"], "clean_search_query": "닥스 원피스", "ai_suggested_price": 0}
    def transport(url, headers, payload, timeout):
        assert headers["Authorization"] == "Bearer test-key"
        calls.append(payload)
        data = {"brand_candidate": "DAKS"} if len(calls) == 1 else facts if len(calls) == 2 else draft
        if payload['response_format']['json_schema']['name'] == 'catalog_condition':
            data = {'condition': '사용감 적음', 'condition_notes': '사진에서 약한 사용감', 'new_verified': False}
        return {"choices": [{"message": {"content": json.dumps(data)}}]}
    monkeypatch.setattr(routing, "logo_references", lambda brand: [{"image_url": "https://upload.wikimedia.org/test.png", "title": "DAKS logo", "source_url": "https://commons.wikimedia.org/test"}])
    RoutedOpenRouterProvider._logo_cache.clear()
    provider = RoutedOpenRouterProvider("test-key", transport=transport)
    result = provider.analyze([PreparedImage("test.jpg", "tag", "image/jpeg", b"image", 20, 20)], [])
    assert result["brand"] == "닥스 / DAKS"
    assert result["size"] == "66"
    assert [c["model"] for c in calls] == [ROLE_MODELS[x] for x in ("vision", "anchor", "condition", "writing")]
    assert sum(p["type"] == "image_url" for p in calls[1]["messages"][0]["content"]) == 2
    assert all(p["type"] == "text" for p in calls[3]["messages"][0]["content"])
    assert all(c["max_tokens"] <= 2600 for c in calls)


def test_role_provider_requires_openrouter_key():
    with pytest.raises(VisionError, match="API 키"):
        RoutedOpenRouterProvider("")


def test_auto_backend_does_not_silently_fall_back_without_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(VisionError, match="API 키"):
        create_provider(VisionConfig(provider="openrouter", model="auto", api_key=""))


def test_research_rejects_uncited_model_inventions(monkeypatch):
    provider = RoutedOpenRouterProvider("test")
    monkeypatch.setattr(provider, "_json_call", lambda *a, **kw: ({"listings": [{"title": "닥스 코트", "price": 25000, "url": "https://m.bunjang.co.kr/products/1"}]}, []))
    assert provider.research_listings("닥스", "코트", "MEN") == []


def test_research_uses_original_product_price_not_model_price(monkeypatch):
    from core.scraper import AsyncMarketCollector, verify_research_pages
    async def allowed(*args):
        return True
    async def fetch(*args):
        return '<meta property="og:title" content="까사렐 가디건"><meta property="product:price:amount" content="20000"><meta property="product:price:currency" content="KRW">'
    monkeypatch.setattr(AsyncMarketCollector, "allowed_by_robots", allowed)
    monkeypatch.setattr(AsyncMarketCollector, "fetch_text", fetch)
    result = asyncio.run(verify_research_pages([
        MarketListing("AI", "까사렐 가디건", 9900, url="https://fruitsfamily.com/product/4daz6/", query="까사렐 가디건"),
        MarketListing("AI", "까사렐 가디건", 11000, url="https://fruitsfamily.com/product/4daz6/", query="까사렐 가디건"),
        MarketListing("AI", "까사렐 가디건", 5000, url="https://m.bunjang.co.kr/keywords/cardigan", query="까사렐 가디건"),
    ]))
    assert len(result) == 1
    assert result[0].price == 20000


def test_research_failure_preserves_existing_market_results(tmp_path):
    class Collector:
        async def collect(self, query):
            return [PlatformResult("test", "", [MarketListing("test", "닥스 코트", 20000, url="https://example.test/one", query=query)])]
    def broken(*args):
        raise RuntimeError("search unavailable")
    result = MarketPriceScraper(KnowledgeBase(tmp_path / "price.db"), collector=Collector(), research_provider=broken).estimate("닥스", "코트", "")
    assert result["sample_count"] == 1
    assert result["recommended_price"] > 0
