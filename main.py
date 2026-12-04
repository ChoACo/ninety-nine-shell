from __future__ import annotations

import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

from ui.main_window import MainWindow, apply_application_style


def main() -> int:
    if "--shared-ai-smoke-test" in sys.argv:
        import json
        from pathlib import Path
        from core.vision import app_config_path, load_openrouter_settings, VisionConfig
        from core.band_catalog import BandCatalog
        from core.profile_context import app_data_root
        key, model = load_openrouter_settings()
        band = BandCatalog(app_data_root() / "band" / "analysis-cache")
        output = Path(sys.argv[sys.argv.index("--shared-ai-smoke-test") + 1])
        output.write_text(json.dumps({"key_available": bool(key), "model": model,
            "shared_config_path": str(app_config_path()),
            "band_credentials_match": bool(key) and band.credentials()[0] == key,
            "market_credentials_match": VisionConfig.from_environment().resolved_api_key() == key}), encoding="utf-8")
        return 0 if key else 1
    if "--band-runtime-smoke-test" in sys.argv:
        import json
        from pathlib import Path
        from core.band_session import BandSession
        from playwright.sync_api import sync_playwright
        output = Path(sys.argv[sys.argv.index("--band-runtime-smoke-test") + 1])
        state = BandSession().status()
        if not state["connected"]:
            return 1
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            output.write_text(json.dumps({"connected": True, "contexts": len(browser.contexts)}), encoding="utf-8")
        return 0
    if "--studio-smoke-test" in sys.argv:
        from core.image_studio import studio_runtime_smoke_test

        studio_runtime_smoke_test()
        return 0
    app = QApplication(sys.argv)
    app.setApplicationName("Ninety-Nine Seller")
    app.setOrganizationName("Ninety-Nine")
    apply_application_style(app)
    band_test = "--band-session-test" in sys.argv
    if band_test:
        from PyQt6.QtCore import QLockFile
        from core.profile_context import app_data_root
        ui_root = app_data_root() / "band"
        ui_root.mkdir(parents=True, exist_ok=True)
        ui_lock = QLockFile(str(ui_root / "test-ui.lock"))
        if not ui_lock.tryLock(0):
            QMessageBox.information(None, "네이버밴드 테스트", "테스트 프로그램이 이미 실행 중입니다.")
            return 0
        app.aboutToQuit.connect(ui_lock.unlock)
    window = MainWindow(start_program=1 if band_test else 0)
    window.showNormal()
    window.raise_()
    window.activateWindow()
    if "--update-applied" in sys.argv:
        index = sys.argv.index("--update-applied")
        version = sys.argv[index + 1] if index + 1 < len(sys.argv) else "새 버전"
        QTimer.singleShot(
            700,
            lambda: QMessageBox.information(
                window,
                "업데이트 완료",
                f"Ninety-Nine Seller v{version} 업데이트가 완료되었습니다.",
            ),
        )
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(3000, app.quit)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
