import asyncio
from types import SimpleNamespace
import pytest
from core.knowledge_base import KnowledgeBase
from core.scraper import (
    AsyncMarketCollector, PlatformScraper, BunjangScraper, PLATFORMS, PlatformResult,
    MarketListing, MarketPriceScraper, build_search_query, build_wide_search_query,
    market_brand_aliases, listing_rejection_reason,
    parse_price, verify_research_pages,
)


def test_model_code_and_zip_garment_are_not_discarded():
    assert build_search_query(brand='뉴발란스', category='긴팔 집업 상의', style_code='NB-123') == '뉴발란스 NB-123'
    assert build_wide_search_query(brand='뉴발란스', category='긴팔 집업 상의') == '뉴발란스 집업'
    assert '저스트핏' in market_brand_aliases('JUSTFIT')
    assert 'EGOIST' not in market_brand_aliases('EGIST')


@pytest.mark.parametrize('html,outcome', [
    ('<main>상품 검색 결과가 없습니다.</main>', 'empty'),
    ('<div id="app"></div>', 'parse_failed'),
    ('<title>Access denied</title>', 'access_blocked'),
])
def test_empty_parse_failure_and_block_are_distinct(html, outcome):
    async def allowed(*a): return True
    async def fetch(*a): return html
    result = asyncio.run(PlatformScraper(PLATFORMS[2]).search(None, 'EGIST 자켓', SimpleNamespace(allowed_by_robots=allowed, fetch_text=fetch)))
    assert result.outcome == outcome
    assert bool(result.error) == (outcome != 'empty')


def test_successful_empty_bunjang_api_is_not_html_error():
    async def allowed(*a): return True
    async def fetch(_session, url, **kwargs):
        return '{"result":"success","list":[]}' if 'api.bunjang' in url else '<div id="app"></div>'
    result = asyncio.run(BunjangScraper().search(None, 'JUSTFIT 후드집업', SimpleNamespace(allowed_by_robots=allowed, fetch_text=fetch)))
    assert result.outcome == 'empty'
    assert not result.error


def test_partial_success_cache_does_not_reuse_failed_platform():
    AsyncMarketCollector._result_cache.clear()
    class Fake(PlatformScraper):
        def __init__(self, config, fail=False):
            super().__init__(config)
            self.fail, self.calls = fail, 0
        async def search(self, session, query, fetcher):
            self.calls += 1
            if self.fail:
                return PlatformResult(self.config.name, self.config.search_url(query), error='timeout', outcome='timeout')
            return PlatformResult(self.config.name, self.config.search_url(query), [MarketListing(self.config.name, '나이키 셔츠', 20000)], outcome='success')
    good, bad = Fake(PLATFORMS[0]), Fake(PLATFORMS[1], True)
    collector = AsyncMarketCollector([good, bad])
    asyncio.run(collector.collect('나이키 셔츠'))
    second = asyncio.run(collector.collect('나이키 셔츠'))
    assert (good.calls, bad.calls) == (1, 2)
    assert second[0].cache_hit and not second[1].cache_hit
    AsyncMarketCollector._result_cache.clear()


def test_exact_style_relaxes_only_in_similar_stage(tmp_path):
    class Collector:
        async def collect(self, query):
            return [PlatformResult('번개장터', 'https://example.test', [
                MarketListing('번개장터', f'뉴발란스 집업 {i}', p, url=f'https://example.test/{i}')
                for i, p in enumerate([20000, 22000, 24000])
            ])]
    result = MarketPriceScraper(KnowledgeBase(tmp_path/'kb.db'), collector=Collector()).estimate('뉴발란스', '긴팔 집업 상의', 'NB-123')
    stages = result['pricing_details']['stages']
    assert stages[0]['filter_counts'] == {'style_code_mismatch': 3}
    assert stages[1]['accepted_count'] == 3
    assert 'style_code' in stages[1]['relaxed_conditions']
    assert result['price_basis'] == 'similar'
    assert result['recommended_price'] > 0
    assert result['pricing_details']['sample_count'] == 3


def test_alias_filter_keeps_brand_and_excludes_bad_comparables():
    def reason(title):
        return listing_rejection_reason(MarketListing('번개', title, 20000, query='JUSTFIT 후드집업', comparison_brand='JUSTFIT', comparison_category='후드 집업'), 'MEN')
    assert reason('저스트핏 후드 집업 L') == ''
    assert reason('나이키 후드 집업') == 'brand_mismatch'
    assert reason('저스트핏 후드집업 세트') == 'bundle_price'
    assert reason('저스트핏 후드 집업 삽니다') == 'accessory_or_buying_post'
    assert reason('저스트핏 키즈 후드 집업') == 'gender_mismatch'
    assert reason('저스트핏 후드티') == 'category_mismatch'


def test_failure_and_all_filtered_and_ai_reference_are_not_same(tmp_path):
    class Collector:
        async def collect(self, query):
            return [PlatformResult('번개', 'https://example.test', error='429', outcome='rate_limited'),
                    PlatformResult('후르츠', 'https://example.test', [MarketListing('후르츠', 'EGOIST 자켓', 30000)])]
    result = MarketPriceScraper(KnowledgeBase(tmp_path/'kb.db'), collector=Collector()).estimate('EGIST', '자켓', '', ai_suggested_price=40000)
    assert result['price_basis'] == 'ai_estimate'
    assert result['pricing_details']['request_failures']['rate_limited'] > 0
    assert result['pricing_details']['all_filtered_stages'] > 0
    assert result['recommended_price'] == 0
    assert result['ai_suggested_price'] == 40000
    assert result['market_price_min'] == result['market_price_max'] == 0
    assert 'rate_limited' not in result['description']


def test_404_is_not_retried():
    class NotFound(Exception): status = 404
    calls = []
    def get(*a, **kw):
        calls.append(True)
        raise NotFound('not found')
    collector = AsyncMarketCollector(retries=2)
    with pytest.raises(NotFound):
        asyncio.run(collector.fetch_text(SimpleNamespace(get=get), 'https://example.test'))
    assert len(calls) == 1


def test_decimal_json_price_and_completed_status_from_original_page(monkeypatch):
    assert parse_price('18000.0') == 18000
    assert parse_price('18,000.00') == 18000
    async def allowed(*a): return True
    async def fetch(*a, **k):
        return '<script type="application/ld+json">{"@type":"Product","name":"저스트핏 후드 집업","url":"https://www.daangn.com/kr/buy-sell/abc/","offers":{"price":"18000.0","priceCurrency":"KRW","availability":"https://schema.org/OutOfStock"}}</script>'
    monkeypatch.setattr(AsyncMarketCollector, 'allowed_by_robots', allowed)
    monkeypatch.setattr(AsyncMarketCollector, 'fetch_text', fetch)
    report = []
    result = asyncio.run(verify_research_pages([MarketListing('ai', 'AI title', 99999, url='https://www.daangn.com/kr/buy-sell/abc/')], report=report))
    assert result[0].price == 18000
    assert result[0].status.value == 'sold'
    assert report[0]['outcome'] == 'verified'


def test_garment_buttons_are_not_accessory_and_halfzip_is_not_fullzip():
    assert listing_rejection_reason(MarketListing('test', 'EGIST 더블 단추 자켓', 20000, comparison_brand='EGIST', comparison_category='자켓')) == ''
    assert listing_rejection_reason(MarketListing('test', '뉴발란스 반집업 맨투맨', 20000, comparison_brand='뉴발란스', comparison_category='집업')) == 'category_mismatch'


@pytest.mark.parametrize('manual', [False, True])
def test_failed_refresh_preserves_previous_price_and_manual_fields(tmp_path, monkeypatch, manual):
    import ui.main_window as ui
    from core.models import ProductItem
    from core.vision import VisionConfig
    product = ProductItem(image_paths=[], title='기존 상품', brand='뉴발란스', category='집업', sale_price=19000,
                          recommended_price=22000, market_price_min=20000, market_price_max=30000)
    if manual:
        product.manual_fields.update({'sale_price', 'brand', 'size'})
    fake = SimpleNamespace(provider=None, analyze_product=lambda *a, **k: {'brand': '뉴발란스', 'category': '집업', 'size': 'L'})
    monkeypatch.setattr(ui.VisionAnalyzer, 'from_config', lambda *a, **k: fake)
    market = {'market_price_min': 0, 'market_price_max': 0, 'recommended_price': 0, 'ai_suggested_price': 0,
              'seo_title': '', 'description': '', 'hashtags': [], 'source': '검색 실패', 'source_summary': '검증 표본 없음',
              'pricing_details': {'basis': 'search_failed', 'request_failures': {'timeout': 4}}}
    monkeypatch.setattr(ui, 'MarketPriceScraper', lambda *a, **k: SimpleNamespace(estimate=lambda *a, **k: market))
    _, updates = ui._analyze_one(product, str(tmp_path/'kb.db'), VisionConfig(provider='openrouter', api_key='test'))
    assert updates['sale_price'] == 19000
    assert updates['recommended_price'] == 22000
    assert updates['market_price_min'] == 20000
    assert updates['pricing_details']['refresh_failed']
    if manual:
        assert updates['brand'] == product.brand
        assert updates['size'] == product.size


def test_pricing_evidence_survives_workspace_save(tmp_path):
    from PIL import Image
    from core.models import ProductItem
    from core.workspace_state import WorkspaceState, save_workspace_state, load_workspace_state
    image = tmp_path / 'front.jpg'
    Image.new('RGB', (8, 8)).save(image)
    details = {'basis': 'similar', 'sample_count': 3, 'reason': '테스트', 'stages': [{'query': '뉴발란스 집업'}]}
    product = ProductItem(image_paths=[str(image)], pricing_details=details)
    path = tmp_path / 'workspace.json'
    save_workspace_state(WorkspaceState(str(tmp_path), [product]), path)
    assert load_workspace_state(path).products[0].pricing_details == details


def test_verified_aliases_have_nonzero_statistics_weight():
    from core.scraper import calculate_price_statistics
    rows = [MarketListing('test', '닥스 재킷', price, query='DAKS 자켓', comparison_brand='DAKS', comparison_category='자켓')
            for price in (20000, 22000, 24000)]
    result = calculate_price_statistics(rows)
    assert result.recommended > 0
    assert result.minimum <= result.density_average <= result.maximum
