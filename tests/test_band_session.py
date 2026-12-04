from core.band_session import BandSession, DEFAULT_BAND_URL, acquire_band_page


def test_session_rejects_another_browser_on_reused_port(tmp_path, monkeypatch):
    session = BandSession(tmp_path)
    session.profile.mkdir(parents=True)
    (session.profile / "DevToolsActivePort").write_text("12345\n/devtools/browser/owned")
    monkeypatch.setattr(session, "_read", lambda port, route: {
        "webSocketDebuggerUrl": "ws://127.0.0.1:12345/devtools/browser/other"})
    assert not session.status()["connected"]


def test_open_reuses_owned_session_without_launching(tmp_path, monkeypatch):
    session = BandSession(tmp_path)
    session.profile.mkdir(parents=True)
    (session.profile / "DevToolsActivePort").write_text("12345\n/devtools/browser/owned")
    monkeypatch.setattr(session, "_read", lambda port, route: {
        "webSocketDebuggerUrl": "ws://127.0.0.1:12345/devtools/browser/owned"
    } if route == "/json/version" else [
        {"type": "page", "id": "fixed", "url": DEFAULT_BAND_URL}])
    monkeypatch.setattr(session, "chrome_path", lambda: (_ for _ in ()).throw(AssertionError("duplicate launch")))
    assert session.open()["target_id"] == "fixed"


def test_open_does_not_pass_restore_last_session(tmp_path, monkeypatch):
    import core.band_session as band_session

    session = BandSession(tmp_path)
    states = iter([{"connected": False}, {"connected": True, "target_ready": True}])
    monkeypatch.setattr(session, "status", lambda: next(states))
    monkeypatch.setattr(session, "chrome_path", lambda: tmp_path / "chrome.exe")
    captured = []
    monkeypatch.setattr(band_session.subprocess, "Popen", lambda args, **kwargs: captured.extend(args))
    monkeypatch.setattr(band_session.time, "sleep", lambda _seconds: None)

    assert session.open()["connected"]
    assert "--restore-last-session" not in captured


def test_acquire_band_page_reuses_existing_and_closes_duplicates():
    class Page:
        def __init__(self, url):
            self.url = url
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    class Context:
        def __init__(self, pages):
            self.pages = pages
            self.new_page_calls = 0

        def new_page(self):
            self.new_page_calls += 1
            return Page("about:blank")

    primary = Page(DEFAULT_BAND_URL)
    duplicate = Page("https://band.us/band/other")
    blank = Page("about:blank")
    naver = Page("https://nid.naver.com/nidlogin.login")
    context = Context([primary, duplicate, blank, naver])

    assert acquire_band_page(context) is primary
    assert context.new_page_calls == 0
    assert duplicate.closed and blank.closed
    assert not primary.closed and not naver.closed


def test_band_tab_does_not_launch_browser_on_construction():
    from PyQt6.QtWidgets import QApplication
    from ui.band_view import BandView
    app = QApplication.instance() or QApplication([])
    view = BandView()
    assert view._worker is None
    assert view.open_button.isEnabled()
    view.close()
    app.processEvents()


def test_program_switch_separates_market_tools_and_preserves_editor(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_restore_workspace", lambda self: None)
    window = MainWindow()
    assert window.workspace_tabs.count() == 2
    window.workspace_tabs.setCurrentIndex(1)
    session = window.band_view.session
    window.band_program_button.click()
    assert window.program_stack.currentWidget() is window.band_view
    assert window.market_header.isHidden()
    assert window.path_label.isHidden()
    window.bunjang_program_button.click()
    assert window.program_stack.currentWidget() is window.bunjang_page
    assert window.workspace_tabs.currentIndex() == 1
    assert window.band_view.session is session
    window.close()
    app.processEvents()


def test_band_start_does_not_restore_or_render_market_until_switch(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(MainWindow, "_restore_workspace", lambda self: calls.append("restore"))
    window = MainWindow(start_program=1)
    assert window.program_stack.currentWidget() is window.band_view
    assert window.band_view.source_folder == ""
    assert calls == []
    window.set_program(0)
    assert calls == ["restore"]
    window.set_program(1)
    window.set_program(0)
    assert calls == ["restore"]
    window.close()
    app.processEvents()


def test_close_swallows_cdp_disconnect_and_releases_profile_lock(tmp_path, monkeypatch):
    import sys
    import types

    import core.band_session as band_session

    session = BandSession(tmp_path)
    session.profile.mkdir(parents=True)
    lock = session.profile / "SingletonLock"
    lock.write_text("stale", encoding="utf-8")
    calls = {"status": 0}

    def status():
        calls["status"] += 1
        if calls["status"] == 1:
            return {"connected": True, "endpoint": "http://127.0.0.1:9222"}
        lock.unlink(missing_ok=True)
        return {"connected": False}

    class Cdp:
        def send(self, method):
            raise RuntimeError("Target closed")

    class Browser:
        def new_browser_cdp_session(self):
            return Cdp()

    class Chromium:
        def connect_over_cdp(self, endpoint):
            return Browser()

    class Playwright:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            raise RuntimeError("Connection closed")

    monkeypatch.setattr(session, "status", status)
    playwright_module = types.ModuleType("playwright")
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: Playwright()
    playwright_module.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(band_session.time, "sleep", lambda _seconds: None)

    session.close()

    assert calls["status"] >= 2
    assert not lock.exists()
