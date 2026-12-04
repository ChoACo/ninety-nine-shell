"""Keep verification away from installed-user state, keys and live update checks."""
import pytest


@pytest.fixture(autouse=True)
def isolated_application_state(tmp_path, monkeypatch):
    from core.knowledge_base import KnowledgeBase
    from ui import main_window

    for variable in ('LOCALAPPDATA', 'APPDATA'):
        directory = tmp_path / variable
        directory.mkdir()
        monkeypatch.setenv(variable, str(directory))
    monkeypatch.setenv('NINETY_NINE_CONFIG_PATH', str(tmp_path / 'test-config.json'))
    for variable in ('OPENROUTER_API_KEY', 'OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY'):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(KnowledgeBase.__init__, '__defaults__', (tmp_path / 'default-test.db',))
    monkeypatch.setattr(main_window, 'configured_update_source', lambda: '')
