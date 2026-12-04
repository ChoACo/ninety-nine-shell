import json
import pytest
from core.ai_routing import RoutedOpenRouterProvider, ROLE_MODELS
from core.vision import VisionError


def response(content, finish='stop'):
    return {'choices': [{'finish_reason': finish, 'message': {'content': content}}], 'usage': {'total_tokens': 5}}


@pytest.mark.parametrize('bad', ['   ', '{"brand":', '[]', '{}', None])
def test_invalid_json_retries_same_role_with_original_images(bad):
    calls = []
    def transport(url, headers, payload, timeout):
        calls.append(payload)
        return response(bad if len(calls) == 1 else '{"brand_candidate":"DAKS"}')
    provider = RoutedOpenRouterProvider('test', transport=transport)
    value, _ = provider._json_call('vision', 'read image', limit=1300)
    assert value['brand_candidate'] == 'DAKS'
    assert [c['model'] for c in calls] == [ROLE_MODELS['vision']] * 2
    assert calls[1]['max_tokens'] > calls[0]['max_tokens']
    assert len(provider.usage) == 2


def test_repeated_truncation_uses_fallback_and_stops_at_three():
    calls = []
    def transport(url, headers, payload, timeout):
        calls.append(payload)
        return response('{"partial":true}', 'length') if len(calls) < 3 else response('```json\n{"ok":true}\n```')
    provider = RoutedOpenRouterProvider('test', transport=transport)
    assert provider._json_call('anchor', 'read')[0] == {'ok': True}
    assert len(calls) == 3
    assert calls[-1]['model'] == 'openai/gpt-4.1-mini'


def test_permanent_json_failure_is_bounded():
    calls = []
    def transport(*args):
        calls.append(True)
        return response('')
    provider = RoutedOpenRouterProvider('test', transport=transport)
    with pytest.raises(VisionError, match='대체 모델'):
        provider._json_call('condition', 'read')
    assert len(calls) == 3


def test_auth_error_never_uses_format_retry(monkeypatch):
    provider = RoutedOpenRouterProvider('test')
    calls = []
    def fail(payload):
        calls.append(payload)
        raise VisionError('HTTP 401 unauthorized')
    monkeypatch.setattr(provider, '_request_completion', fail)
    with pytest.raises(VisionError, match='401'):
        provider._json_call('vision', 'read')
    assert len(calls) == 1
