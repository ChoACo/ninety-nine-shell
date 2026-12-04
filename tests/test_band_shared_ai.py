import json
import sys
from pathlib import Path

from core.vision import VisionConfig, app_config_path, load_openrouter_settings, save_vision_config
from core.secure_store import SecureStore
from core.band_catalog import BandCatalog


def test_shared_secure_key_is_available_without_metadata(tmp_path, monkeypatch):
    import core.vision as vision
    monkeypatch.setattr(vision, "app_config_path", lambda: tmp_path / "absent.json")
    SecureStore(service="NinetyNineSeller.Vision").set("vision.openrouter", "test-key")
    assert load_openrouter_settings()[0] == "test-key"
    assert VisionConfig.from_environment().resolved_api_key() == "test-key"


def test_source_and_different_executables_share_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("NINETY_NINE_CONFIG_PATH")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "first" / "Seller.exe"))
    shared = app_config_path()
    save_vision_config(VisionConfig(api_key="test-key", model="google/gemini-2.5-flash-lite"))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "second" / "Band.exe"))
    assert app_config_path() == shared
    assert load_openrouter_settings() == ("test-key", "google/gemini-2.5-flash-lite")
    monkeypatch.setattr(sys, "frozen", False)
    assert app_config_path() == shared
    assert "test-key" not in shared.read_text(encoding="utf-8")


def test_legacy_settings_are_migrated_without_plaintext_key(tmp_path, monkeypatch):
    monkeypatch.delenv("NINETY_NINE_CONFIG_PATH")
    legacy = tmp_path / "legacy" / "data" / "config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"vision":{"provider":"openrouter", "model":"auto", "api_key":"legacy-test-key"}}))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(legacy.parent.parent / "dist-test" / "Seller.exe"))
    shared = app_config_path()
    assert shared != legacy
    assert load_openrouter_settings()[0] == "legacy-test-key"
    assert "legacy-test-key" not in shared.read_text(encoding="utf-8")
    assert legacy.exists()


def test_band_uses_live_market_credentials_and_exact_knowledge_instance(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow,"_restore_workspace",lambda self: None)
    window = MainWindow(start_program=1)
    window.vision_config = VisionConfig(api_key="shared-in-memory-key",model="auto")
    catalog = window.band_view.catalog
    assert catalog.credentials()[0] == window._openrouter_credentials()[0] == "shared-in-memory-key"
    assert catalog.knowledge_provider() is window.knowledge_base
    window.vision_config = VisionConfig(api_key="updated-key",model="auto")
    assert catalog.credentials()[0] == "updated-key"
    observed = {}
    def grouping(folder, **kwargs):
        from types import SimpleNamespace
        observed.update(kwargs)
        return SimpleNamespace(products=[])
    catalog.grouping = grouping
    catalog.classify_folder(tmp_path,analyze_products=False)
    assert observed["knowledge_base"] is window.knowledge_base
    assert observed["classifier_config"].api_key == "updated-key"
    window.close()
    app.processEvents()
