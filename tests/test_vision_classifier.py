from __future__ import annotations

import json
import pytest
from urllib.error import HTTPError

from PIL import Image

from core.knowledge_base import KnowledgeBase
from core.models import STANDARD_SHOT_TYPES
from core.vision_classifier import (
    OPENROUTER_CHAT_ENDPOINT,
    ShotType,
    VisionClassifierConfig,
    VisionClassifierError,
    VisionShotClassifier,
)


def _photo(path, color: str) -> None:
    Image.new("RGB", (640, 480), color).save(path)


def test_openrouter_batch_payload_and_persistent_cache(tmp_path):
    paths = [tmp_path / "first.jpg", tmp_path / "second.jpg"]
    _photo(paths[0], "red")
    _photo(paths[1], "white")
    calls = []

    def transport(url, headers, payload, timeout):
        calls.append((url, headers, payload, timeout))
        image_count = sum(
            part.get("type") == "image_url"
            for part in payload["messages"][0]["content"]
        )
        results = [
            {
                "index": index,
                "shot_type": "FRONT" if index == 0 else "TAG",
                "confidence": 0.97,
            }
            for index in range(image_count)
        ]
        return {
            "choices": [{"message": {"content": json.dumps({"results": results})}}]
        }

    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    config = VisionClassifierConfig(
        api_key="test-key",
        model="google/gemini-2.0-flash-001",
        fallback_model="openai/gpt-4o-mini",
        batch_size=10,
    )
    first = VisionShotClassifier(
        knowledge, config, transport=transport
    ).classify_paths(paths)

    assert [item.shot_type for item in first] == [ShotType.FRONT, ShotType.TAG]
    assert len(calls) == 1
    url, headers, payload, _timeout = calls[0]
    assert url == OPENROUTER_CHAT_ENDPOINT
    assert headers["Authorization"] == "Bearer test-key"
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["strict"] is True
    shot_enum = payload["response_format"]["json_schema"]["schema"]["properties"][
        "results"
    ]["items"]["properties"]["shot_type"]["enum"]
    assert shot_enum == list(STANDARD_SHOT_TYPES)
    assert payload["models"] == [
        "google/gemini-2.0-flash-001",
        "openai/gpt-4o-mini",
    ]
    image_parts = [
        part
        for part in payload["messages"][0]["content"]
        if part.get("type") == "image_url"
    ]
    assert len(image_parts) == 2
    assert all(
        part["image_url"]["url"].startswith("data:image/jpeg;base64,")
        for part in image_parts
    )

    def forbidden_transport(*_args):
        raise AssertionError("캐시 적중 시 API를 호출하면 안 됩니다.")

    second = VisionShotClassifier(
        knowledge, config, transport=forbidden_transport
    ).classify_paths(paths)
    assert [item.shot_type for item in second] == [ShotType.FRONT, ShotType.TAG]
    assert all(item.source == "local_image_cache" for item in second)


def test_no_api_key_uses_non_cached_filename_safety_fallback(tmp_path):
    paths = [
        tmp_path / "001_front.jpg",
        tmp_path / "002_back.jpg",
        tmp_path / "003_detail.jpg",
        tmp_path / "004_care_label.jpg",
    ]
    for path in paths:
        _photo(path, "gray")
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")
    classifier = VisionShotClassifier(
        knowledge,
        VisionClassifierConfig(api_key=""),
    )

    results = classifier.classify_paths(paths)

    assert [item.shot_type for item in results] == [
        ShotType.FRONT,
        ShotType.BACK,
        ShotType.DETAIL,
        ShotType.CARE_LABEL,
    ]
    assert all(item.source == "filename_fallback_no_api_key" for item in results)
    cached = knowledge.get_cached_image_classification(
        paths[0],
        file_size=paths[0].stat().st_size,
        file_mtime_ns=paths[0].stat().st_mtime_ns,
    )
    assert cached is None


def test_http_401_stops_without_fabricating_roles(tmp_path):
    paths = [tmp_path / "001_front.jpg", tmp_path / "002_back.jpg"]
    for path in paths:
        _photo(path, "gray")

    def unauthorized(url, _headers, _payload, _timeout):
        raise HTTPError(url, 401, "Unauthorized", {}, None)

    classifier = VisionShotClassifier(
        KnowledgeBase(tmp_path / "knowledge.db"),
        VisionClassifierConfig(api_key="invalid-key", max_retries=0),
        transport=unauthorized,
    )

    with pytest.raises(VisionClassifierError, match="401"):
        classifier.classify_paths(paths)


def test_corrupt_image_falls_back_to_etc_and_next_image_continues(tmp_path):
    corrupt = tmp_path / "001_broken.jpg"
    valid = tmp_path / "002_front.jpg"
    corrupt.write_bytes(b"not-an-image")
    _photo(valid, "gray")

    results = VisionShotClassifier(
        KnowledgeBase(tmp_path / "knowledge.db"),
        VisionClassifierConfig(api_key=""),
    ).classify_paths([corrupt, valid])

    assert [item.shot_type for item in results] == [ShotType.ETC, ShotType.FRONT]
    assert results[0].source == "image_error_fallback"
    assert results[1].source == "filename_fallback_no_api_key"


def test_missing_batch_item_is_retried_individually_without_losing_other_results(
    tmp_path,
):
    paths = [tmp_path / "001_front.jpg", tmp_path / "002_back.jpg"]
    for path in paths:
        _photo(path, "gray")
    calls = 0

    def partial_then_complete(_url, _headers, payload, _timeout):
        nonlocal calls
        calls += 1
        image_count = sum(
            part.get("type") == "image_url"
            for part in payload["messages"][0]["content"]
        )
        if image_count == 2:
            results = [{"index": 0, "shot_type": "FRONT", "confidence": 0.98}]
        else:
            results = [{"index": 0, "shot_type": "BACK", "confidence": 0.95}]
        return {"choices": [{"message": {"content": json.dumps({"results": results})}}]}

    results = VisionShotClassifier(
        KnowledgeBase(tmp_path / "knowledge.db"),
        VisionClassifierConfig(api_key="test", max_retries=0),
        transport=partial_then_complete,
    ).classify_paths(paths)

    assert calls == 2
    assert [item.shot_type for item in results] == [ShotType.FRONT, ShotType.BACK]
    assert all(item.source == "openrouter" for item in results)


def test_missing_item_retry_failure_preserves_existing_work(
    tmp_path,
):
    paths = [tmp_path / "001_front.jpg", tmp_path / "002_back.jpg"]
    for path in paths:
        _photo(path, "gray")

    def always_partial(_url, _headers, payload, _timeout):
        image_count = sum(
            part.get("type") == "image_url"
            for part in payload["messages"][0]["content"]
        )
        results = (
            [{"index": 0, "shot_type": "FRONT", "confidence": 0.98}]
            if image_count == 2
            else []
        )
        return {"choices": [{"message": {"content": json.dumps({"results": results})}}]}

    classifier = VisionShotClassifier(
        KnowledgeBase(tmp_path / "knowledge.db"),
        VisionClassifierConfig(api_key="test", max_retries=0),
        transport=always_partial,
    )

    with pytest.raises(VisionClassifierError):
        classifier.classify_paths(paths)


def test_shot_schema_avoids_numeric_enum_and_bounds_result_count(tmp_path):
    path = tmp_path / 'front.jpg'
    _photo(path, 'red')
    def transport(_url, _headers, payload, _timeout):
        schema = payload['response_format']['json_schema']['schema']['properties']['results']
        assert schema['minItems'] == schema['maxItems'] == 1
        assert 'enum' not in schema['items']['properties']['rotation_degrees']
        return {'choices': [{'message': {'content': json.dumps({'results': [{'index': 0, 'shot_type': 'FRONT', 'confidence': .98}]})}}]}
    assert VisionShotClassifier(KnowledgeBase(tmp_path / 'k.db'), VisionClassifierConfig(api_key='test'), transport=transport).classify_paths([path])[0].shot_type == ShotType.FRONT


@pytest.mark.parametrize(('role', 'confidence', 'model', 'reuse'), [
    ('FRONT', .95, 'gpt#lookbook-eight-types-orientation-v5', True),
    ('BACK', .90, 'gpt#lookbook-eight-types-orientation-v5', True),
    ('DEFECT', .99, 'gpt#lookbook-eight-types-orientation-v5', False),
    ('ETC', .95, 'gpt#lookbook-eight-types-orientation-v5', False),
    ('FRONT', .50, 'gpt#lookbook-eight-types-orientation-v5', False),
    ('DEFECT', 1, 'manual-hotkey', True),
])
def test_only_uncertain_or_obsolete_defect_cache_needs_new_analysis(role, confidence, model, reuse):
    assert VisionShotClassifier._cache_is_reusable({'shot_type': role, 'confidence': confidence, 'model': model}) is reuse


@pytest.mark.parametrize(('confidence', 'kind', 'evidence'), [
    (.85, 'TEAR', '허리 오른쪽 부분에 원단 찢김'),
    (.98, 'NONE', '허리 오른쪽 부분의 접힌 주름'),
    (.98, 'TEAR', ''),
])
def test_uncertain_damage_is_detail_not_defect(tmp_path, confidence, kind, evidence):
    path = tmp_path / 'detail.jpg'
    _photo(path, 'gray')
    def transport(*_args):
        return {'choices': [{'message': {'content': json.dumps({'results': [{'index': 0, 'shot_type': 'DEFECT', 'confidence': confidence, 'defect_kind': kind, 'defect_evidence': evidence}]})}}]}
    result = VisionShotClassifier(KnowledgeBase(tmp_path/'k.db'), VisionClassifierConfig(api_key='test'), transport=transport).classify_paths([path])
    assert result[0].shot_type == ShotType.DETAIL


def test_defect_requires_independent_confirmation(tmp_path):
    path = tmp_path / 'suspect.jpg'
    _photo(path, 'gray')
    calls = []
    def transport(_url, _headers, payload, _timeout):
        calls.append(payload.get('model') or payload['models'][0])
        result = {'index': 0, 'shot_type': 'DEFECT' if len(calls) == 1 else 'DETAIL', 'confidence': .98,
                  'defect_kind': 'TEAR' if len(calls) == 1 else 'NONE', 'defect_evidence': '허리 오른쪽 원단 찢김이 보입니다' if len(calls) == 1 else ''}
        return {'choices': [{'message': {'content': json.dumps({'results': [result]})}}]}
    classifier = VisionShotClassifier(KnowledgeBase(tmp_path/'k.db'), VisionClassifierConfig(api_key='test'), transport=transport)
    assert classifier.classify_paths([path])[0].shot_type == ShotType.DETAIL
    assert len(calls) == 2 and calls[0] != calls[1]
    assert classifier.classify_paths([path])[0].shot_type == ShotType.DETAIL
    assert len(calls) == 2
