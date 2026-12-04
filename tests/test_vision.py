from __future__ import annotations

import json
import threading
import time
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from PIL import Image

import core.vision as vision_module
from core.diagnostics import diagnostics
from core.knowledge_base import KnowledgeBase
from core.models import (
    SHOT_TYPE_PRIORITY,
    ImageType,
    ProductImage,
    ProductItem,
    normalize_image_type,
    normalize_shot_type,
)
from core.vision import (
    ANALYSIS_PROMPT,
    GeminiVisionProvider,
    OpenAIVisionProvider,
    OpenRouterVisionProvider,
    VisionAnalyzer,
    VisionConfig,
    VisionProductResult,
    VisionSchemaError,
    analyze_products_parallel,
    load_openrouter_settings,
    normalize_openrouter_model,
    prepare_vision_images,
    save_vision_config,
    test_openrouter_connection as check_openrouter_connection,
)
from core.workers import CancellationToken, WorkerCancelled


def _valid_result(**updates):
    value = {
        "brand": "나이키",
        "gender_target": "MEN",
        "category": "상의 > 맨투맨/스웨트셔츠",
        "size": "L (100)",
        "vintage_era": "00s Y2K",
        "material": "면, 폴리에스터",
        "estimated_measurements": {
            "shoulder_cm": None,
            "chest_cm": None,
            "sleeve_cm": None,
            "length_cm": None,
            "waist_cm": None,
            "confidence": "low",
        },
        "condition": "사용감 적음",
        "condition_notes": "특이사항 없음",
        "features": ["전면 자수 스우시 로고"],
        "clean_search_query": "나이키 맨투맨",
        "seo_title": "[L/100] 나이키 스우시 맨투맨 블랙",
        "description": "나이키 스우시 맨투맨입니다. 빈티지 상품 특성상 실측을 확인해 주세요.",
        "hashtags": [
            "나이키",
            "나이키맨투맨",
            "스우시",
            "빈티지맨투맨",
            "남자맨투맨",
        ],
        "search_keywords": ["나이키 스우시 맨투맨 블랙 L"],
        "ai_suggested_price": 55_000,
    }
    value.update(updates)
    return value


def test_lookbook_image_type_enum_and_legacy_normalization_are_synchronized():
    assert [image_type.value for image_type in ImageType] == [
        "FRONT",
        "BACK",
        "UPPER",
        "DETAIL",
        "DEFECT",
        "TAG",
        "CARE_LABEL",
        "ETC",
        "UNKNOWN",
    ]
    assert normalize_image_type("front") is ImageType.FRONT
    assert normalize_image_type("NECK_TAG") is ImageType.TAG
    assert normalize_image_type("back_full") is ImageType.BACK
    assert normalize_image_type("UNSUPPORTED_TYPE") is ImageType.ETC
    assert normalize_shot_type(" unknown ") == "UNKNOWN"
    assert SHOT_TYPE_PRIORITY == {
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


def _photo(path: Path, size=(1600, 1200), color="black") -> str:
    Image.new("RGB", size, color).save(path, quality=95)
    return str(path)


def _product_with_roles(tmp_path) -> ProductItem:
    product = ProductItem(image_paths=[])
    product.set_images(
        [
            ProductImage(_photo(tmp_path / "front.jpg"), ImageType.FRONT),
            ProductImage(_photo(tmp_path / "back.jpg", color="gray"), ImageType.BACK),
            ProductImage(
                _photo(tmp_path / "detail.jpg", color="navy"), ImageType.DETAIL
            ),
            ProductImage(
                _photo(tmp_path / "neck_tag.jpg", color="white"), ImageType.NECK_TAG
            ),
            ProductImage(
                _photo(tmp_path / "care_label.jpg", color="white"), ImageType.CARE_LABEL
            ),
        ]
    )
    return product


def test_prepares_front_at_512_and_labels_at_1024_quality_92(tmp_path, monkeypatch):
    product = _product_with_roles(tmp_path)
    original_compress = vision_module._compress_image
    settings: dict[str, tuple[int, int]] = {}

    def capture(path, role, max_dimension, quality):
        settings[role] = (max_dimension, quality)
        return original_compress(path, role, max_dimension, quality)

    monkeypatch.setattr(vision_module, "_compress_image", capture)

    images = prepare_vision_images(product)

    assert len(images) == 4
    assert images[0].role == "representative_image"
    assert {image.role for image in images[1:]} == {
        "back",
        "tag",
        "care_label",
    }
    by_role = {image.role: image for image in images}
    assert max(by_role["representative_image"].width, by_role["representative_image"].height) == 512
    assert max(by_role["back"].width, by_role["back"].height) == 512
    assert max(by_role["tag"].width, by_role["tag"].height) == 1024
    assert max(by_role["care_label"].width, by_role["care_label"].height) == 1024
    assert settings["representative_image"] == (512, 78)
    assert settings["tag"] == (1024, 92)
    assert settings["care_label"] == (1024, 92)
    assert all(image.mime_type == "image/jpeg" for image in images)


class _FakeOCR:
    def extract(self, _product):
        return ["N1KE", "SIZE L 100", "DX1234", "COTTON 80%"]


class _FakeProvider:
    name = "fake"
    model = "fake-mini"

    def __init__(self):
        self.calls = 0

    def analyze(self, images, ocr_texts):
        self.calls += 1
        assert len(images) == 4
        assert "SIZE L 100" in ocr_texts
        return _valid_result(brand="", size="", material="")


def test_hybrid_pipeline_merges_local_ocr_and_caches_provider_result(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    knowledge.upsert_brand("N1KE", "나이키", "상의 > 맨투맨/스웨트셔츠", 20_000)
    product = _product_with_roles(tmp_path)
    provider = _FakeProvider()
    analyzer = VisionAnalyzer(
        knowledge,
        provider,
        ocr_extractor=_FakeOCR(),
        config=VisionConfig(provider="local", enable_easyocr=True),
    )

    first = analyzer.analyze_product(product)
    second = analyzer.analyze_product(product)

    assert first["brand"] == "나이키"
    assert first["size"] == "L (100)"
    assert first["material"] == "면"
    assert first["style_code"] == "DX1234"
    assert first["vintage_era"] == "00s Y2K"
    assert first["condition"] == "사용감 적음"
    assert first["seo_title"].startswith("[L/100]")
    assert provider.calls == 1
    assert second["analysis_source"].endswith("(세션 캐시)")


def test_missing_size_defaults_to_free_without_dropping_measurements():
    measurements = {
        "shoulder_cm": 48.5,
        "chest_cm": 56.0,
        "sleeve_cm": 62.0,
        "length_cm": 71.0,
        "waist_cm": None,
        "confidence": "medium",
    }

    result = VisionProductResult.from_mapping(
        _valid_result(size="", estimated_measurements=measurements)
    )

    assert result.size == "Free"
    assert result.estimated_measurements == measurements
    assert result.ai_suggested_price == 55_000


def test_prompt_requires_neck_label_sub_tag_size_inspection():
    assert "우측 끝 또는 하단" in ANALYSIS_PROMPT
    assert "별도 사이즈 꼬리표 탭" in ANALYSIS_PROMPT
    assert "CUSTOM FIT" in ANALYSIS_PROMPT
    assert "사이즈가 식별되면 해당 표기 사이즈를 채택" in ANALYSIS_PROMPT


def test_prompt_omits_unknown_fields_and_analysis_meta_from_sales_copy():
    assert "사진 평가 과정이나 AI 분석 사실을 설명문에 넣지 않습니다" in ANALYSIS_PROMPT
    assert "해당 정보 자체를 생략" in ANALYSIS_PROMPT
    assert "임의 사실을 보태 분량을 채우지" in ANALYSIS_PROMPT
    assert "알 수 없는 항목은 추측하지 말고 '확인 필요'로 표시" not in ANALYSIS_PROMPT
    assert "상태 등급:" not in ANALYSIS_PROMPT
    assert "컨디션:" not in ANALYSIS_PROMPT
    assert "전 상품 정밀 검수 및 케어 완료" not in ANALYSIS_PROMPT


def test_prompt_requires_boutique_seo_title_formula_and_examples():
    assert "[사이즈] 브랜드명 핵심특징/패턴 품목명 감성컬러명" in ANALYSIS_PROMPT
    assert "실제로 확인된 표기 사이즈만" in ANALYSIS_PROMPT
    assert "스카이블루, 샌드베이지, 오트밀, 머스타드, 멜란지그레이" in ANALYSIS_PROMPT
    assert "'★', '◆', '급처'" in ANALYSIS_PROMPT
    assert "공백을 포함해 반드시 40자 이내" in ANALYSIS_PROMPT
    assert "[M/95] 캘빈클라인 셰르파 플리스 집업 자켓 샌드베이지" in ANALYSIS_PROMPT
    assert "[L/100] 버버리 노바체크 롱슬리브 드레스 셔츠 스카이블루" in ANALYSIS_PROMPT
    assert "[Free] 세터 로고 자수 루즈핏 니트 라벤더" in ANALYSIS_PROMPT


def test_seo_title_is_truncated_to_40_characters_without_rejecting_result():
    title = "[L/100] 브랜드 핵심특징 패턴 품목명 감성컬러명 " + "아주긴수식어" * 10

    result = VisionProductResult.from_mapping(_valid_result(seo_title=title))

    assert result.seo_title == title.strip()[:40]
    assert len(result.seo_title) == 40
    assert result.to_updates([], "test")["title"] == title.strip()[:40]


def test_gender_target_schema_normalizes_invalid_or_missing_values_to_men():
    missing = _valid_result()
    missing.pop("gender_target")

    assert VisionProductResult.from_mapping(missing).gender_target == "MEN"
    assert VisionProductResult.from_mapping(
        _valid_result(gender_target="unknown")
    ).gender_target == "MEN"
    assert VisionProductResult.from_mapping(
        _valid_result(gender_target="women")
    ).gender_target == "WOMEN"


def test_prompt_and_local_ocr_fallback_cover_gender_audience_labels():
    assert "KIDS/JUNIOR/BABY/BOYS/GIRLS" in ANALYSIS_PROMPT
    assert "KID MOHAIR" in ANALYSIS_PROMPT
    assert "근거 부족은 MEN" in ANALYSIS_PROMPT
    assert VisionAnalyzer._gender_target(["POLO BOYS SIZE 140"]) == "KIDS"
    assert VisionAnalyzer._gender_target(["RALPH LAUREN LADIES"]) == "WOMEN"
    assert VisionAnalyzer._gender_target(["UNISEX FIT"]) == "UNISEX"
    assert VisionAnalyzer._gender_target(["MAISON MARGIELA KID MOHAIR 50% SIZE 50"], "KIDS") == "MEN"


def test_hashtags_are_sanitized_without_schema_error():
    result = VisionProductResult.from_mapping(
        _valid_result(
            hashtags=[
                "#123456789ABC",
                "123456789ZZZ",
                None,
                "",
                "  #빈티지셔츠태그  ",
                "#나이키",
                123,
            ]
        )
    )

    assert result.hashtags[:3] == ["123456789", "빈티지셔츠태그", "나이키"]
    assert len(result.hashtags) == 5
    assert all(0 < len(tag) <= 9 and not tag.startswith("#") for tag in result.hashtags)


def test_missing_hashtags_is_safely_filled_to_five_without_schema_error():
    payload = _valid_result()
    payload.pop("hashtags")

    result = VisionProductResult.from_mapping(payload)
    assert len(result.hashtags) == 5
    assert result.hashtags[0] == "나이키"
    assert all(0 < len(tag) <= 9 and not tag.startswith("#") for tag in result.hashtags)


def test_openai_payload_uses_low_detail_images_and_strict_schema(tmp_path):
    captured = {}

    def transport(url, headers, payload, timeout):
        captured.update(url=url, headers=headers, payload=payload, timeout=timeout)
        return {"output_text": json.dumps(_valid_result(), ensure_ascii=False)}

    prepared = prepare_vision_images(_product_with_roles(tmp_path))
    provider = OpenAIVisionProvider(
        "session-secret", "gpt-4o-mini", max_retries=0, transport=transport
    )

    result = provider.analyze(prepared, ["N1KE", "SIZE L"])

    assert result["brand"] == "나이키"
    assert captured["url"] == "https://api.openai.com/v1/responses"
    assert captured["payload"]["text"]["format"]["strict"] is True
    image_parts = captured["payload"]["input"][0]["content"][1:]
    assert all(part["detail"] == "low" for part in image_parts)
    assert "session-secret" not in repr(captured["payload"])
    assert "session-secret" not in repr(VisionConfig(api_key="session-secret"))


def test_gemini_payload_uses_inline_data_and_response_schema(tmp_path):
    captured = {}

    def transport(url, headers, payload, timeout):
        captured.update(url=url, headers=headers, payload=payload, timeout=timeout)
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": json.dumps(_valid_result(), ensure_ascii=False)}
                        ]
                    }
                }
            ]
        }

    provider = GeminiVisionProvider(
        "gemini-secret", "gemini-3.6-flash", max_retries=0, transport=transport
    )

    result = provider.analyze(prepare_vision_images(_product_with_roles(tmp_path)), [])

    assert result["vintage_era"] == "00s Y2K"
    assert captured["url"].endswith("gemini-3.6-flash:generateContent")
    assert (
        captured["payload"]["generationConfig"]["responseMimeType"]
        == "application/json"
    )
    assert (
        captured["payload"]["generationConfig"]["responseSchema"][
            "additionalProperties"
        ]
        is False
    )
    assert "inlineData" in captured["payload"]["contents"][0]["parts"][1]


def test_openrouter_payload_uses_chat_images_and_strict_schema(tmp_path):
    diagnostics.clear()
    captured = {}

    def transport(url, headers, payload, timeout):
        captured.update(url=url, headers=headers, payload=payload, timeout=timeout)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(_valid_result(), ensure_ascii=False)
                    }
                }
            ]
        }

    provider = OpenRouterVisionProvider(
        "sk-or-v1-test",
        "google/gemini-2.0-flash-001",
        max_retries=0,
        transport=transport,
    )

    result = provider.analyze(prepare_vision_images(_product_with_roles(tmp_path)), [])

    assert result["brand"] == "나이키"
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-or-v1-test"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["headers"]["HTTP-Referer"] == "http://localhost"
    assert captured["headers"]["X-Title"] == "NinetyNineSeller"
    assert captured["payload"]["response_format"] == {"type": "json_object"}
    assert captured["payload"]["model"] == "google/gemini-2.5-flash"
    assert captured["payload"]["temperature"] == 0.1
    assert len(captured["payload"]["messages"]) == 1
    assert captured["payload"]["messages"][0]["role"] == "user"
    assert "빈티지" in captured["payload"]["messages"][0]["content"][0]["text"]
    image_parts = captured["payload"]["messages"][0]["content"][1:]
    assert all(part["type"] == "image_url" for part in image_parts)
    assert all(set(part["image_url"]) == {"url"} for part in image_parts)
    diagnostic = diagnostics.snapshot()["vision_calls"][-1]
    assert diagnostic["request_images_count"] == len(image_parts)
    assert diagnostic["model"] == "google/gemini-2.5-flash"
    assert diagnostic["latency_seconds"] >= 0
    assert diagnostic["raw_json_response"]["choices"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("gemini-2.0-flash", "google/gemini-2.5-flash"),
        ("gemini-2.0-flash-001", "google/gemini-2.5-flash"),
        ("google/gemini-2.0-flash-001", "google/gemini-2.5-flash"),
        ("gpt-4o-mini", "openai/gpt-4o-mini"),
        ("openai/gpt-4o-mini", "openai/gpt-4o-mini"),
        ("qwen/qwen-2.5-vl-72b-instruct", "qwen/qwen2.5-vl-72b-instruct"),
    ],
)
def test_openrouter_model_aliases_are_normalized(source, expected):
    assert normalize_openrouter_model(source) == expected
    assert VisionConfig(provider="openrouter", model=source).resolved_model() == expected
    assert OpenRouterVisionProvider("secret", source).model == expected


def test_openrouter_http_error_includes_status_and_provider_message(tmp_path):
    def transport(url, _headers, _payload, _timeout):
        raise HTTPError(
            url,
            404,
            "Not Found",
            {},
            BytesIO(b'{"error":{"message":"model endpoint not found"}}'),
        )

    provider = OpenRouterVisionProvider(
        "secret", "gemini-2.0-flash", max_retries=0, transport=transport
    )

    with pytest.raises(Exception, match="HTTP 404: model endpoint not found"):
        provider.analyze(prepare_vision_images(_product_with_roles(tmp_path)), [])


def test_openrouter_falls_back_once_on_no_endpoints_error(tmp_path):
    requested_models: list[str] = []

    def transport(_url, _headers, payload, _timeout):
        requested_models.append(payload["model"])
        if payload["model"] != "openai/gpt-4o-mini":
            raise HTTPError(
                "https://openrouter.ai/api/v1/chat/completions",
                404,
                "Not Found",
                {},
                BytesIO(b'{"error":{"message":"No endpoints found"}}'),
            )
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(_valid_result(), ensure_ascii=False)
                    }
                }
            ]
        }

    provider = OpenRouterVisionProvider(
        "secret",
        "google/gemini-2.0-flash-exp:free",
        max_retries=0,
        transport=transport,
    )

    result = provider.analyze(
        prepare_vision_images(_product_with_roles(tmp_path)), []
    )

    assert result["brand"] == "나이키"
    assert requested_models == [
        "google/gemini-2.0-flash-exp:free",
        "openai/gpt-4o-mini",
    ]
    assert provider.last_failover_message == (
        "[모델 자동 전환] 1차 모델 실패 -> "
        "openai/gpt-4o-mini로 성공적 분석 완료"
    )


def test_openrouter_config_persists_and_environment_overrides_key(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "data" / "config.json"
    saved = VisionConfig(
        provider="openrouter",
        model="openai/gpt-4o-mini",
        api_key="saved-secret",
        enable_easyocr=False,
    )

    assert save_vision_config(saved, config_path) == config_path.resolve()
    assert "saved-secret" not in config_path.read_text(encoding="utf-8")
    assert "saved-secret" not in config_path.with_suffix(
        config_path.suffix + ".secrets.json"
    ).read_text(encoding="utf-8")
    loaded = VisionConfig.from_environment(config_path=config_path)
    assert loaded.provider == "openrouter"
    assert loaded.resolved_model() == "openai/gpt-4o-mini"
    assert loaded.resolved_api_key() == "saved-secret"
    assert loaded.enable_easyocr is False
    assert "saved-secret" not in repr(loaded)

    monkeypatch.setenv("OPENROUTER_API_KEY", "environment-secret")
    reloaded = VisionConfig.from_environment(config_path=config_path)
    assert reloaded.resolved_api_key() == "environment-secret"
    key, model = load_openrouter_settings(config_path)
    assert key == "environment-secret"
    assert model == "openai/gpt-4o-mini"


def test_openrouter_connection_uses_models_endpoint():
    captured = {}

    def transport(url, headers, timeout):
        captured.update(url=url, headers=headers, timeout=timeout)
        return {"data": [{"id": "google/gemini-2.0-flash-001"}]}

    message = check_openrouter_connection(
        "sk-or-v1-test", transport=transport
    )

    assert captured["url"] == "https://openrouter.ai/api/v1/models"
    assert captured["headers"]["Authorization"] == "Bearer sk-or-v1-test"
    assert "연동 성공" in message


def test_rejects_non_schema_json():
    invalid = _valid_result(extra="not-allowed")

    with pytest.raises(VisionSchemaError):
        VisionProductResult.from_mapping(invalid)
    with pytest.raises(VisionSchemaError):
        VisionProductResult.from_json("not json")


def test_environment_selects_provider_without_copying_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "environment-secret")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("NINETY_NINE_VISION_PROVIDER", "openai")

    config = VisionConfig.from_environment(config_path=tmp_path / "missing.json")

    assert config.provider == "openai"
    assert config.api_key == ""
    assert config.resolved_api_key() == "environment-secret"
    assert "environment-secret" not in repr(config)


def test_network_vision_request_returns_immediately_after_cancel():
    entered = threading.Event()
    release = threading.Event()

    def blocking_transport(_url, _headers, _payload, _timeout):
        entered.set()
        release.wait(10)
        return {}

    token = CancellationToken()
    provider = OpenAIVisionProvider(
        "secret",
        "gpt-test",
        transport=blocking_transport,
        cancel_token=token,
    )
    errors: list[BaseException] = []

    def request() -> None:
        try:
            provider._request("https://example.test", {}, {})
        except BaseException as exc:  # noqa: BLE001 - assertion captures result
            errors.append(exc)

    worker = threading.Thread(target=request)
    worker.start()
    assert entered.wait(1)
    started = time.monotonic()
    token.cancel()
    worker.join(1)
    release.set()
    assert not worker.is_alive()
    assert time.monotonic() - started < 1
    assert errors and isinstance(errors[0], WorkerCancelled)


def test_local_parsers_ignore_camera_dates_and_brand_words(tmp_path):
    analyzer = VisionAnalyzer(
        KnowledgeBase(tmp_path / "knowledge.db"),
        ocr_extractor=_FakeOCR(),
        config=VisionConfig(provider="local"),
    )

    assert analyzer._size(["NIKE SPORTS"]) == ""
    assert analyzer._style_code(["IMG_20260824_120000", "DX1234"]) == "DX1234"


def test_parallel_batch_preserves_order_and_reports_progress(tmp_path):
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    analyzer = VisionAnalyzer(
        knowledge,
        provider=None,
        ocr_extractor=_FakeOCR(),
        config=VisionConfig(provider="local"),
    )
    products = [
        ProductItem(image_paths=[], title=f"item-{index}") for index in range(50)
    ]
    progress = []

    results = analyze_products_parallel(
        analyzer, products, max_workers=8, progress_callback=progress.append
    )

    assert len(results) == 50
    assert progress[-1] == 100


def test_identity_result_reused_after_analyzer_restart(tmp_path):
    knowledge = KnowledgeBase(tmp_path / 'persistent.db')
    product = _product_with_roles(tmp_path)
    class Provider:
        name = 'persistent-test'
        model = 'v1'
        calls = 0
        def analyze(self, images, texts):
            self.calls += 1
            return _valid_result()
    provider = Provider()
    analyzer = VisionAnalyzer(knowledge, provider, ocr_extractor=_FakeOCR(), config=VisionConfig(provider='local'))
    analyzer.analyze_product(product)
    assert provider.calls == 1
    VisionAnalyzer._session_cache.clear()
    restarted = VisionAnalyzer(KnowledgeBase(tmp_path / 'persistent.db'), provider, ocr_extractor=_FakeOCR(), config=VisionConfig(provider='local'))
    restarted.analyze_product(product)
    assert provider.calls == 1


def test_optional_details_are_not_prepared_with_basic_images(tmp_path):
    from core.vision import prepare_detail_images
    product = _product_with_roles(tmp_path)
    assert [image.role for image in prepare_vision_images(product)] == ['representative_image', 'back', 'tag', 'care_label']
    assert [image.role for image in prepare_detail_images(product)] == ['detail']


@pytest.mark.parametrize('needs_details', [False, True])
def test_optional_details_only_when_needed_and_no_unverified_condition_claim(tmp_path, monkeypatch, needs_details):
    import core.ai_routing as routing
    calls = []
    loaded = []
    base = _valid_result(condition='사용감 없음', condition_notes='하자 없음',
                         features=['전면 로고', '하자 없음'], description='나이키 상품입니다. 하자 없음. 사용감 없는 최상급입니다.')
    def respond(role, prompt, images=(), references=(), **kwargs):
        calls.append((role, [image.role for image in images]))
        if role == 'vision':
            return {'brand_candidate': 'NIKE', 'brand_confidence': 'high', 'needs_details': needs_details}, []
        if role == 'anchor':
            return dict(base), []
        if role == 'condition':
            return {'condition': '사용감 적음', 'condition_notes': '사진에서 약한 마모가 관찰됩니다.', 'new_verified': False}, []
        return dict(base), []
    monkeypatch.setattr(routing, 'logo_references', lambda _brand: [])
    routing.RoutedOpenRouterProvider._logo_cache.clear()
    provider = routing.RoutedOpenRouterProvider('test')
    monkeypatch.setattr(provider, '_json_call', respond)
    product = _product_with_roles(tmp_path)
    def load_details():
        loaded.append(True)
        return vision_module.prepare_detail_images(product)
    result = provider.analyze(prepare_vision_images(product), [], detail_loader=load_details)
    assert len(loaded) == int(needs_details)
    assert ('detail' in calls[1][1]) is needs_details
    assert result['condition'] == '사용감 적음'
    assert '사진 기준 AI 상태 평가' not in result['description']
    assert '사진에서 약한 마모가 관찰됩니다.' == result['condition_notes']
    assert result['condition_notes'] not in result['description']
    assert '하자 없음' not in result['description']
    assert '최상급' not in result['description']
    assert '하자 없음' not in result['features']
