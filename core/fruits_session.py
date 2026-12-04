"""Dedicated Chrome profiles for FruitsFamily seller accounts."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from core.profile_context import app_data_root

DEFAULT_FRUITS_URL = "https://fruitsfamily.com/upload"


class FruitsSession:
    """Attach to a FruitsFamily-specific Chrome profile over CDP."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or app_data_root() / "fruits" / "default"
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
                           and page.get("url", "").split("#")[0] == DEFAULT_FRUITS_URL), None)
            return {"connected": True, "target_ready": target is not None,
                    "endpoint": f"http://127.0.0.1:{port}",
                    "profile": str(self.profile), "target_id": target.get("id") if target else None}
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

    def open(self) -> dict:
        """Reuse the account's existing window; never close or replace it."""
        current = self.status()
        if current["connected"]:
            return current
        chrome = self.chrome_path()
        self.profile.mkdir(parents=True, exist_ok=True)
        arguments = [str(chrome), f"--user-data-dir={self.profile.resolve()}",
                     "--profile-directory=Default", "--remote-debugging-port=0",
                     "--remote-debugging-address=127.0.0.1", "--no-first-run",
                     "--no-default-browser-check", DEFAULT_FRUITS_URL]
        subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            result = self.status()
            if result["connected"]:
                return result
            time.sleep(0.2)
        raise RuntimeError("후루츠패밀리 전용 크롬 연결을 확인하지 못했습니다.")

    def close(self) -> None:
        """Close only this dedicated browser, if its ownership marker matches."""
        current = self.status()
        if not current["connected"]:
            return
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(current["endpoint"])
            cdp = browser.new_browser_cdp_session()
            cdp.send("Browser.close")


@dataclass
class FruitsAccount:
    id: str
    name: str
    enabled: bool = True


class FruitsAccounts:
    """Persist stable account ids and provide isolated sessions per account."""

    def __init__(self, root: Path | None = None):
        self.root = root or app_data_root() / "fruits"
        self.path = self.root / "accounts.json"

    def load(self) -> list[FruitsAccount]:
        if not self.path.exists():
            return [FruitsAccount("default", "기존 계정")]
        loaded = [FruitsAccount(**item) for item in json.loads(self.path.read_text(encoding="utf-8"))]
        if not any(account.id == "default" for account in loaded):
            loaded.insert(0, FruitsAccount("default", "기존 계정"))
        return loaded

    def save(self, accounts: list[FruitsAccount]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps([asdict(account) for account in accounts],
                                        ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def add(self, accounts: list[FruitsAccount], name: str) -> FruitsAccount:
        account = FruitsAccount(uuid4().hex, str(name).strip())
        if not account.name:
            raise ValueError("계정 이름을 입력하세요.")
        accounts.append(account)
        self.save(accounts)
        return account

    def remove(self, accounts: list[FruitsAccount], account_id: str) -> FruitsAccount:
        if account_id == "default":
            raise ValueError("기본 계정은 삭제할 수 없습니다.")
        target = next((account for account in accounts if account.id == account_id), None)
        if target is None:
            raise ValueError("삭제할 계정을 찾을 수 없습니다.")
        try:
            self.session(target).close()
        except Exception:
            # Account removal must still clean up an unreachable dedicated profile.
            pass
        accounts[:] = [account for account in accounts if account.id != account_id]
        if not accounts:
            accounts.append(FruitsAccount("default", "기존 계정"))
        self.save(accounts)
        profile = (self.root / account_id).resolve()
        if profile.parent == self.root.resolve() and profile.exists():
            shutil.rmtree(profile)
        return target

    def session(self, account: FruitsAccount) -> FruitsSession:
        if account.id != "default" and (len(account.id) != 32 or
                any(char not in "0123456789abcdef" for char in account.id)):
            raise ValueError("계정 프로필 ID가 올바르지 않습니다.")
        return FruitsSession(self.root / account.id)
