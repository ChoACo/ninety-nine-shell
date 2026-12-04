"""Owned Chrome profile lifecycle for the Bunjang seller workspace.

This module deliberately manages only the browser session. Submission controls
must not be inferred from an incomplete DOM snapshot.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from core.profile_context import app_data_root

DEFAULT_BUNJANG_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"


class BunjangSession:
    """Attach to a dedicated seller Chrome profile over CDP."""

    def __init__(self, root: Path | None = None):
        self.root = root or app_data_root() / "bunjang" / "default"
        self.profile = self.root / "chrome-profile"
        self._opener = build_opener(ProxyHandler({}))

    def _read(self, port: int, route: str):
        with self._opener.open(f"http://127.0.0.1:{port}{route}", timeout=1) as response:
            return json.load(response)

    def status(self) -> dict:
        try:
            lines = (self.profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
            port = int(lines[0])
            if not 1 <= port <= 65535 or not lines[1].startswith("/devtools/browser/"):
                raise ValueError("Invalid Chrome endpoint")
            version = self._read(port, "/json/version")
            if version["webSocketDebuggerUrl"].split(str(port), 1)[-1] != lines[1]:
                raise ValueError("Chrome session identity changed")
            pages = self._read(port, "/json/list")
            target = next((page for page in pages if page.get("type") == "page"
                           and page.get("url", "").split("#", 1)[0] == DEFAULT_BUNJANG_URL), None)
            return {"connected": True, "target_ready": target is not None,
                    "endpoint": f"http://127.0.0.1:{port}", "profile": str(self.profile),
                    "target_id": target.get("id") if target else None}
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return {"connected": False, "target_ready": False, "profile": str(self.profile)}

    @staticmethod
    def chrome_path() -> Path:
        for base in (os.getenv("PROGRAMFILES", ""), os.getenv("PROGRAMFILES(X86)", ""),
                     os.getenv("LOCALAPPDATA", "")):
            if base:
                candidate = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if candidate.is_file():
                    return candidate
        raise RuntimeError("Google Chrome을 설치한 뒤 다시 시도해 주세요.")

    def open(self, *, background: bool = False) -> dict:
        """Reuse this dedicated Chrome, visibly by default for test runs."""
        current = self.status()
        if current["connected"]:
            return current
        self.profile.mkdir(parents=True, exist_ok=True)
        arguments = [
            str(self.chrome_path()), f"--user-data-dir={self.profile.resolve()}",
            "--profile-directory=Default", "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1", "--no-first-run",
            "--no-default-browser-check",
        ]
        if background:
            arguments.extend(["--headless=new", "--window-size=1440,1000"])
        arguments.append(DEFAULT_BUNJANG_URL)
        subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            result = self.status()
            if result["connected"]:
                return result
            time.sleep(0.2)
        raise RuntimeError("번개장터 전용 크롬 연결을 확인하지 못했습니다.")

    def close(self) -> None:
        """Close only the Chrome instance identified by this profile's CDP marker."""
        current = self.status()
        if not current.get("connected"):
            return
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(current["endpoint"])
            cdp = browser.new_browser_cdp_session()
            cdp.send("Browser.close")


__all__ = ["BunjangSession", "DEFAULT_BUNJANG_URL"]
