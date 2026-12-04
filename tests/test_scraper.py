from __future__ import annotations

import asyncio

import pytest

from core.diagnostics import diagnostics
from core.knowledge_base import KnowledgeBase
from core.scraper import (
    PLATFORMS,
    AsyncMarketCollector,
    BunjangScraper,
    ListingStatus,
    MarketListing,
    MarketPriceScraper,
    PlatformResult,
    PlatformScraper,
    build_clean_query,
    build_source_summary,
    build_search_query,
    build_wide_search_query,
    calculate_price_statistics,
    clean_prices,
    generate_description,
    generate_hashtags,
    generate_seo_title,
    is_clothing_listing,
    is_market_apparel_candidate,
    parse_price,
    remove_iqr_outliers,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("35,000원", 35_000),
        ("12.5만원", 125_000),
        ("12만 5천원", 125_000),
        ("45000", 45_000),
        ("무료나눔", None),
        ("나이키 90s", None),
    ],
)
def test_parse_korean_price(raw, expected):
    assert parse_price(raw) == expected


@pytest.mark.parametrize(
    ("brand", "category", "gender", "expected"),
    [
        ("폴로 랄프 로렌 / RALPH LAUREN", "상의 > 셔츠", "KIDS", "폴로 키즈 셔츠"),
        ("나이키 / NIKE", "아우터 > 바람막이", "KIDS", "나이키 키즈 바람막이"),
        ("버버리 / BURBERRY", "상의 > 셔츠", "WOMEN", "버버리 여성 셔츠"),
        ("폴로 랄프 로렌", "상의 > 가디건", "WOMEN", "폴로 여성 가디건"),
    ],
)
def test_build_search_query_routes_by_gender(brand, category, gender, expected):
    assert build_search_query(brand, category, gender) == expected


def test_gender_filter_keeps_target_market_and_rejects_cross_audience_results():
    kids = MarketListing("번개장터", "폴로 키즈 셔츠 140", 30_000)
    adult = MarketListing("번개장터", "폴로 남성용 셔츠 100", 45_000)
    women = MarketListing("당근마켓", "버버리 여성 셔츠 66", 50_000)
    mens = MarketListing("당근마켓", "버버리 맨즈 셔츠 L", 55_000)
    accessory = MarketListing("중고나라", "버버리 쇼핑백", 5_000)

    assert is_clothing_listing(kids, "KIDS")
    assert not is_clothing_listing(adult, "KIDS")
    assert is_clothing_listing(women, "WOMEN")
    assert not is_clothing_listing(mens, "WOMEN")
    assert not is_clothing_listing(accessory, "KIDS")
    assert not is_clothing_listing(kids, "MEN")


def test_price_statistics_applies_gender_filter_before_density_calculation():
    listings = [
        MarketListing("번개장터", "폴로 키즈 셔츠 140", 30_000),
        MarketListing("당근마켓", "폴로 키즈 셔츠 150", 32_000),
        MarketListing("중고나라", "폴로 키즈 셔츠 160", 34_000),
        MarketListing("후르츠패밀리", "폴로 남성용 셔츠 100", 110_000),
    ]

    stats = calculate_price_statistics(listings, gender_target="KIDS")
    assert stats.sample_count == 3
    assert stats.density_average == 32_000
    assert stats.recommended == 29_000


@pytest.mark.parametrize("config", PLATFORMS)
def test_every_platform_parser_reads_public_html_cards(config):
    marker = config.item_path_markers[0]
    html = f"""
    <main>
      <article>
        <a href="{marker}abc123">
          <span>판매완료</span><h2>나이키 스우시 맨투맨 L</h2><strong>35,000원</strong>
        </a>
      </article>
    </main>
    """
    listings = PlatformScraper(config).parse(html, "나이키 맨투맨")
    assert len(listings) == 1
    assert listings[0].platform == config.name
    assert listings[0].price == 35_000
    assert listings[0].status == ListingStatus.SOLD
    assert "나이키" in listings[0].title


def test_platform_parser_does_not_discard_kids_before_gender_routing():
    config = PLATFORMS[0]
    html = """
    <article><a href="/products/123">
      <h2>폴로 키즈 셔츠 140</h2><strong>30,000원</strong>
    </a></article>
    """

    listings = PlatformScraper(config).parse(html, "폴로 키즈 셔츠")
    assert [item.title for item in listings] == ["폴로 키즈 셔츠 140"]
    assert is_clothing_listing(listings[0], "KIDS")
    assert not is_clothing_listing(listings[0], "MEN")


def test_platform_parser_rejects_ui_dummy_and_query_irrelevant_cards():
    config = PLATFORMS[1]
    html = """
    <main>
      <article><a href="/kr/buy-sell/dummy"><span>거래 가능만 보기</span><b>5,000원</b></a></article>
      <article><a href="/kr/buy-sell/thumb"><img alt="thumbnail"><b>3,000원</b></a></article>
      <article><a href="/kr/buy-sell/other"><h2>아이폰 휴대폰 케이스</h2><b>30,000원</b></a></article>
      <article><a href="/kr/buy-sell/good"><h2>나이키 스우시 맨투맨</h2><b>35,000원</b></a></article>
    </main>
    """

    listings = PlatformScraper(config).parse(html, "나이키 맨투맨")

    assert [(item.title, item.price) for item in listings] == [
        ("나이키 스우시 맨투맨", 35_000)
    ]


@pytest.mark.parametrize(
    "noise_title",
    [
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
        " 거 래 가 능 만 보 기 ",
    ],
)
def test_ui_noise_titles_are_rejected_before_statistics(noise_title):
    listing = MarketListing(
        "당근마켓", noise_title, 5_000, query="나이키 맨투맨"
    )
    assert is_market_apparel_candidate(listing) is False


@pytest.mark.parametrize("invalid_title", ["!!!", "12345", "A1", "가2"])
def test_meaningless_titles_are_rejected(invalid_title):
    listing = MarketListing(
        "중고나라", invalid_title, 35_000, query="나이키 맨투맨"
    )
    assert is_market_apparel_candidate(listing) is False


def test_query_irrelevant_listing_is_rejected_even_with_plausible_price():
    listing = MarketListing(
        "당근마켓", "삼성 스마트폰 공기계", 35_000, query="리바이스 자켓"
    )
    assert is_market_apparel_candidate(listing) is False


def test_apparel_price_floor_is_category_aware():
    low_apparel = MarketListing(
        "당근마켓", "나이키 빈티지 맨투맨", 5_000, query="나이키 맨투맨"
    )
    low_accessory = MarketListing(
        "당근마켓", "나이키 빈티지 모자", 5_000, query="나이키 모자"
    )

    assert is_market_apparel_candidate(low_apparel) is False
    assert is_market_apparel_candidate(low_accessory) is True


def test_low_price_cluster_cannot_discard_multiple_normal_apparel_prices():
    listings = [
        MarketListing("당근마켓", f"나이키 맨투맨 {index}", price)
        for index, price in enumerate(
            (3_000, 4_000, 5_000, 6_000, 28_000, 32_000, 36_000), start=1
        )
    ]

    stats = calculate_price_statistics(listings)

    assert stats.sample_count == 3
    assert stats.minimum == 28_000
    assert stats.maximum == 36_000
    assert stats.density_average == 32_000
    assert stats.recommended == 29_000


def test_repeated_5000_ui_defaults_cannot_beat_normal_brand_prices():
    listings = [
        *[
            MarketListing(
                "당근마켓",
                f"거래 가능만 보기 {index}",
                5_000,
                query="톰미진스 맨투맨",
            )
            for index in range(6)
        ],
        MarketListing(
            "번개장터", "톰미진스 로고 맨투맨", 35_000, query="톰미진스 맨투맨"
        ),
        MarketListing(
            "중고나라", "톰미진스 빈티지 맨투맨", 40_000, query="톰미진스 맨투맨"
        ),
        MarketListing(
            "후르츠패밀리", "톰미진스 자수 맨투맨", 45_000, query="톰미진스 맨투맨"
        ),
    ]

    stats = calculate_price_statistics(listings)

    assert stats.sample_count == 3
    assert stats.minimum == 35_000
    assert stats.maximum == 45_000
    assert stats.density_average == 40_000
    assert stats.recommended == 36_000


def test_parser_reads_json_ld_and_next_data():
    config = PLATFORMS[2]
    html = """
    <script type="application/ld+json">
    {"@type":"ItemList","itemListElement":[
      {"item":{"@type":"Product","name":"빈티지 나이키 맨투맨",
       "url":"/product/123","offers":{"price":"42000","availability":"SoldOut"}}}
    ]}
    </script>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"products":[{"productName":"나이키 후드","productPrice":39000,
      "productUrl":"/product/456","saleStatus":"판매중"}]}}
    </script>
    """
    listings = PlatformScraper(config).parse(html, "나이키")
    assert {(item.title, item.price) for item in listings} == {
        ("빈티지 나이키 맨투맨", 42_000),
        ("나이키 후드", 39_000),
    }


def test_bunjang_uses_public_json_fallback_when_web_page_is_only_a_shell():
    class Fetcher:
        def __init__(self):
            self.urls: list[str] = []

        async def allowed_by_robots(self, _session, _url):
            return True

        async def fetch_text(self, _session, url, **_kwargs):
            self.urls.append(url)
            if "api.bunjang.co.kr" in url:
                return (
                    '{"list":['
                    '{"pid":"123","name":"나이키 맨투맨","price":"30000","status":"0"},'
                    '{"pid":"124","name":"나이키 쇼핑백","price":"5000","status":"0"}'
                    "]}"
                )
            return "<html><body><div id='app'></div></body></html>"

    async def run():
        fetcher = Fetcher()
        result = await BunjangScraper().search(None, "나이키 맨투맨", fetcher)
        return result, fetcher

    result, fetcher = asyncio.run(run())

    assert len(fetcher.urls) == 2
    assert "api.bunjang.co.kr/api/1/find_v2.json" in fetcher.urls[1]
    assert [(item.title, item.price) for item in result.listings] == [
        ("나이키 맨투맨", 30_000), ("나이키 쇼핑백", 5_000)
    ]
    assert result.listings[0].url.endswith("/products/123")


def test_only_free_bait_prices_are_removed_without_artificial_bounds():
    assert clean_prices([500, 501, 3_000, 5_000, 1_500_001, 2_000_000]) == [
        501,
        3_000,
        5_000,
        1_500_001,
        2_000_000,
    ]
    listings = [
        MarketListing("X", "실제 저가 의류", 5_000),
        MarketListing("A", "나이키 셔츠 A", 20_000, ListingStatus.SOLD),
        MarketListing("B", "나이키 셔츠 B", 22_000, ListingStatus.SOLD),
        MarketListing("C", "나이키 셔츠 C", 24_000, ListingStatus.SOLD),
        MarketListing("D", "나이키 셔츠 고가", 350_000, ListingStatus.AVAILABLE),
    ]
    stats = calculate_price_statistics(listings)
    assert stats.used_sold_only is False
    assert stats.sample_count == 3
    assert stats.minimum == 20_000
    assert stats.maximum == 24_000
    assert stats.density_average == 22_000
    assert stats.recommended == 20_000


def test_iqr_filter_removes_extremes_without_a_fixed_price_floor():
    assert remove_iqr_outliers(
        [3_000, 20_000, 22_000, 24_000, 26_000, 350_000]
    ) == [20_000, 22_000, 24_000, 26_000]


def test_density_peak_ignores_sparse_low_and_high_prices():
    listings = [
        MarketListing("번개장터", f"브랜드 빈티지 셔츠 {price}", price, ListingStatus.AVAILABLE)
        for price in (8_000, 25_000, 30_000, 35_000, 40_000, 45_000, 350_000)
    ]

    stats = calculate_price_statistics(listings)

    assert stats.minimum == 30_000
    assert stats.maximum == 40_000
    assert stats.density_average == 35_000
    assert stats.recommended == round((35_000 * 0.9) / 1_000) * 1_000
    assert stats.recommended == 32_000


def test_sparse_market_does_not_mix_ai_reference_into_observed_prices():
    one = calculate_price_statistics(
        [MarketListing("당근마켓", "브랜드 저가 셔츠", 8_000)],
        reference_price=50_000,
    )
    assert one.density_average == 8_000
    assert one.recommended == 7_000

    two = calculate_price_statistics(
        [
            MarketListing("번개장터", "브랜드 셔츠 표본 1", 20_000),
            MarketListing("중고나라", "브랜드 셔츠 표본 2", 40_000),
        ],
        reference_price=30_000,
    )
    assert two.density_average == 30_000
    assert two.recommended == 27_000

    floor = calculate_price_statistics(
        [MarketListing("후르츠패밀리", "브랜드 최저 셔츠 표본", 8_000)]
    )
    assert floor.recommended == 7_000


def test_non_clothing_titles_are_excluded_before_density_calculation():
    listings = [
        MarketListing("번개장터", "버버리 쇼핑백", 5_000),
        MarketListing("당근마켓", "나이키 박스만 판매", 3_000),
        MarketListing("중고나라", "버버리 셔츠", 28_000),
        MarketListing("후르츠패밀리", "버버리 체크 셔츠", 32_000),
        MarketListing("번개장터", "버버리 빈티지 셔츠", 30_000),
    ]

    stats = calculate_price_statistics(listings)

    assert stats.sample_count == 3
    assert stats.minimum == 28_000
    assert stats.maximum == 32_000
    assert stats.density_average == 30_000
    assert stats.recommended == 27_000


@pytest.mark.parametrize(
    "blocked_word",
    [
        "손수건",
        "손수건세트",
        "넥타이",
        "양말",
        "키즈",
        "아동",
        "주니어",
        "백화점판",
        "매장판새상품",
        "미개봉새상품",
        "풀구성새상품",
    ],
)
def test_specific_accessory_and_department_store_titles_are_filtered(blocked_word):
    listing = MarketListing("중고나라", f"랄프로렌 {blocked_word} 셔츠", 110_000)
    assert is_clothing_listing(listing) is False


def test_query_and_generated_content():
    query = build_search_query(
        ["나이키 나이키 스우시 맨투맨 블랙 L"],
        brand="나이키",
        category="상의 > 맨투맨/스웨트셔츠",
    )
    assert query == "나이키 스우시 맨투맨"
    assert build_clean_query(
        ["[L/100] 버버리 노바체크 롱슬리브 셔츠"],
        brand="버버리 / BURBERRY",
        category="상의 > 셔츠/남방",
    ) == "버버리 노바체크 셔츠"
    assert build_clean_query(
        ["나이키 스우시 오버핏 자수 맨투맨 블랙"],
        brand="나이키",
        category="상의 > 맨투맨/스웨트셔츠",
    ) == "나이키 스우시 맨투맨"
    assert build_wide_search_query(
        brand="버버리 / BURBERRY", category="상의 > 셔츠/남방"
    ) == "버버리 셔츠"
    assert build_clean_query(
        ["Ralph Lauren 클래식핏 옥스포드 셔츠"],
        brand="Ralph Lauren",
        category="상의 > 셔츠/남방",
    ) == "폴로 랄프로렌 셔츠"
    assert build_clean_query(
        ["폴로 랄프 로렌 체크 셔츠"],
        brand="폴로 랄프 로렌 / POLO RALPH LAUREN",
        category="상의 > 셔츠/남방",
    ) == "폴로 랄프로렌 셔츠"
    assert build_clean_query(
        ["버버리 노바 체크 긴팔 남방"],
        brand="버버리 / BURBERRY",
        category="상의 > 셔츠/남방",
    ) == "버버리 노바체크 셔츠"
    assert build_clean_query(
        ["버버리 빈티지 체크 패턴 셔츠"],
        brand="BURBERRY",
        category="상의 > 셔츠/남방",
    ) == "BURBERRY 체크 셔츠"
    title = generate_seo_title(
        brand="나이키",
        category="상의 > 맨투맨/스웨트셔츠",
        size="L",
        color="블랙",
        features=["스우시", "오버핏"],
    )
    assert title.startswith("[L] 나이키 스우시 오버핏")
    description = generate_description(
        brand="나이키",
        category="상의 > 맨투맨/스웨트셔츠",
        size="L",
    )
    assert "표기 사이즈: L" in description
    assert "빈티지·중고 상품" in description
    assert "상태:" not in description
    assert "상태 상세:" not in description
    hashtags = generate_hashtags(
        brand="나이키",
        category="상의 > 맨투맨/스웨트셔츠",
        size="L",
        color="블랙",
        features=["스우시"],
    )
    assert 5 <= len(hashtags) <= 10
    assert "나이키" in hashtags


def test_collector_runs_platforms_concurrently():
    active = 0
    maximum = 0
    lock = asyncio.Lock()

    class FakeScraper(PlatformScraper):
        async def search(self, session, query, fetcher):
            nonlocal active, maximum
            async with lock:
                active += 1
                maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            async with lock:
                active -= 1
            return PlatformResult(self.config.name, self.config.search_url(query))

    async def run():
        collector = AsyncMarketCollector([FakeScraper(config) for config in PLATFORMS])
        results = await collector.collect("나이키")
        assert len(results) == 4

    asyncio.run(run())
    assert maximum == 4


def test_collector_isolates_one_platform_timeout():
    class FakeScraper(PlatformScraper):
        async def search(self, session, query, fetcher):
            if self.config.name == "번개장터":
                raise asyncio.TimeoutError("HTTP request timed out")
            return PlatformResult(
                self.config.name,
                self.config.search_url(query),
                listings=[
                    MarketListing(
                        self.config.name,
                        "나이키",
                        40_000,
                        ListingStatus.AVAILABLE,
                    )
                ],
            )

    async def run():
        collector = AsyncMarketCollector(
            [FakeScraper(config) for config in PLATFORMS],
            timeout_seconds=0.05,
        )
        return await collector.collect("나이키")

    results = asyncio.run(run())
    assert "TimeoutError" in results[0].error
    assert all(result.listings for result in results[1:])


def test_source_summary_reports_all_four_platform_counts():
    results = [
        PlatformResult(
            config.name,
            config.search_url("나이키"),
            listings=[
                MarketListing(config.name, "나이키 셔츠 상품", 40_000),
                MarketListing(config.name, "나이키 셔츠 상품2", 42_000),
            ][: index + 1],
        )
        for index, config in enumerate(PLATFORMS)
    ]

    assert build_source_summary(results) == (
        "번개장터(1), 당근(2), 중고나라(2), 후르츠(2)"
    )


def test_market_price_does_not_apply_fixed_brand_anchor(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    knowledge.upsert_brand("NIKE", "나이키", "상의", 30_000)
    scraper = MarketPriceScraper(
        knowledge,
        search_provider=lambda _brand, _category, _style: [10_000, 20_000, 40_000],
    )
    result = scraper.estimate(
        "나이키",
        "상의",
        "",
        search_keywords=["나이키 맨투맨"],
        size="L",
        color="블랙",
    )
    assert result["query"] == "나이키 맨투맨"
    assert result["average"] == 15_000
    assert result["recommended"] == 14_000
    assert result["recommended_price"] == 14_000
    assert result["density_avg"] == 15_000
    assert result["market_price_min"] == 10_000
    assert result["market_price_max"] == 20_000
    assert result["sample_count"] == 2
    assert result["valid_before_cluster"] == 3
    assert result["source_summary"] == (
        "번개장터(0), 당근(0), 중고나라(0), 후르츠(0)"
    )
    assert result["minimum"] == 10_000
    assert result["maximum"] == 20_000
    assert result["seo_title"].startswith("[L] 나이키")


def test_three_precise_samples_stop_without_short_search(tmp_path):
    diagnostics.clear()
    class PreciseCollector:
        def __init__(self):
            self.calls: list[str] = []

        async def collect(self, query):
            self.calls.append(query)
            return [
                PlatformResult(
                    "번개장터",
                    "https://example.test/precise",
                    listings=[
                        MarketListing("번개장터", "나이키 스우시 니트 1", 40_000),
                        MarketListing("번개장터", "나이키 스우시 니트 2", 42_000),
                    ],
                ),
                PlatformResult(
                    "당근마켓",
                    "https://example.test/precise-2",
                    listings=[MarketListing("당근마켓", "나이키 스우시 니트 3", 44_000)],
                ),
            ]

    collector = PreciseCollector()
    scraper = MarketPriceScraper(
        KnowledgeBase(tmp_path / "knowledge.db"), collector=collector
    )

    result = scraper.estimate(
        "나이키",
        "상의 > 니트",
        "",
        search_keywords=["나이키 스우시 집업 니트"],
        features=["스우시"],
        product_id="product-precise",
    )

    assert collector.calls == ["나이키 스우시 니트"]
    assert result["used_wide_search"] is False
    assert result["selected_tier"] == "precise"
    assert result["sample_count"] == 3
    assert result["density_avg"] == 42_000
    assert result["recommended_price"] == 38_000
    assert result["sale_price"] == 38_000
    assert result["source_summary"] == (
        "유사 품목 표본: 번개(2), 당근(1), 중고나라(0), 후르츠(0)"
    )
    diagnostic = diagnostics.snapshot()["scraper"][-1]
    assert diagnostic["product_id"] == "product-precise"
    assert diagnostic["query"] == "나이키 스우시 니트"
    assert len(diagnostic["raw_prices"]) == 3
    assert diagnostic["density_avg"] == 42_000
    assert diagnostic["final_price"] == 38_000
    assert diagnostic["errors"] == []


def test_sparse_precise_results_are_discarded_before_short_fallback(tmp_path):
    class TieredCollector:
        def __init__(self):
            self.calls: list[str] = []

        async def collect(self, query):
            self.calls.append(query)
            if len(self.calls) == 1:
                return [
                    PlatformResult(
                        "번개장터",
                        "https://example.test/precise",
                        listings=[
                            MarketListing("번개장터", "나이키 스우시 니트 희소 모델 1", 100_000),
                            MarketListing("번개장터", "나이키 스우시 니트 희소 모델 2", 110_000),
                        ],
                    )
                ]
            return [
                PlatformResult(
                    "번개장터",
                    "https://example.test/short",
                    listings=[
                        MarketListing("번개장터", "나이키 일반 니트 1", 40_000),
                        MarketListing("번개장터", "나이키 일반 니트 2", 42_000),
                        MarketListing("번개장터", "나이키 일반 니트 3", 44_000),
                    ],
                )
            ]

    collector = TieredCollector()
    scraper = MarketPriceScraper(
        KnowledgeBase(tmp_path / "knowledge.db"), collector=collector
    )
    result = scraper.estimate(
        "나이키",
        "상의 > 니트",
        "",
        search_keywords=["나이키 스우시 집업 니트"],
    )

    assert collector.calls == ["나이키 스우시 니트", "나이키 니트"]
    assert result["selected_tier"] == "similar"
    assert result["precise_sample_count"] == 2
    assert result["short_sample_count"] == 3
    assert result["density_avg"] == 42_000
    assert result["recommended_price"] == 38_000
    assert result["market_price_min"] == 40_000
    assert result["market_price_max"] == 44_000
    assert all(item["price"] < 100_000 for item in result["listings"])
    assert result["source_summary"] == (
        "유사 품목 표본: 번개(3), 당근(0), 중고나라(0), 후르츠(0)"
    )


def test_trimmed_statistics_return_only_effective_market_range():
    cleaned = clean_prices(
        [35_000, *range(40_000, 49_000, 1_000), 900_000]
    )
    assert cleaned == [35_000, *range(40_000, 49_000, 1_000), 900_000]

    stats = calculate_price_statistics(
        [MarketListing("통합", f"브랜드 셔츠 {price}", price) for price in cleaned]
    )

    assert stats.minimum == 40_000
    assert stats.maximum == 48_000
    assert stats.density_average == 44_000
    assert stats.recommended == round((44_000 * 0.9) / 1_000) * 1_000


def test_no_market_keeps_zero_and_exposes_ai_reference_only(tmp_path):
    class EmptyCollector:
        def __init__(self):
            self.calls: list[str] = []

        async def collect(self, query):
            self.calls.append(query)
            return [PlatformResult(config.name, config.search_url(query)) for config in PLATFORMS]

    collector = EmptyCollector()
    scraper = MarketPriceScraper(
        KnowledgeBase(tmp_path / "knowledge.db"), collector=collector
    )
    result = scraper.estimate(
        "희소브랜드",
        "아우터 > 재킷",
        "RARE-1",
        search_keywords=["희소브랜드 캐시미어 재킷"],
        features=["캐시미어"],
        ai_suggested_price=73_000,
    )

    assert result["sample_count"] == 0
    assert result["recommended_price"] == 0
    assert result["sale_price"] == 0
    assert result["market_price_min"] == 0
    assert result["market_price_max"] == 0
    assert result["ai_suggested_price"] == 73_000
    assert "AI 참고가 제공" in result["source"]
    assert result["selected_tier"] == "none"
    assert collector.calls == [
        "희소브랜드 RARE-1",
        "희소브랜드 자켓",
        "희소브랜드 재킷",
    ]
    assert result["source_summary"].startswith("검증 표본 없음:")
