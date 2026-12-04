from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import venv
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from core.updater import APP_VERSION, create_replacement_script
from core.image_studio import U2NET_MODEL_SHA256, U2NET_MODEL_SIZE

PROJECT_ROOT = Path(__file__).resolve().parent
RELEASE_PYTHON_VERSION = "3.12.10"
VENV_PYTHON = PROJECT_ROOT / ".release-venv" / "Scripts" / "python.exe"
SPEC_PATH = PROJECT_ROOT / "ninety-nine-seller.spec"
OUTPUT_EXE = PROJECT_ROOT / "dist" / "NinetyNineSeller.exe"
INSTALLER_SCRIPT = PROJECT_ROOT / "installer" / "NinetyNineSeller.iss"
INSTALLER_OUTPUT_DIR = PROJECT_ROOT / "dist" / "installer"
OFFICIAL_TEMPLATE = PROJECT_ROOT / "assets" / "bunjang_template.xlsx"
APP_VERSION_ASSET = PROJECT_ROOT / "assets" / "app_version.json"
UPDATE_CHANNEL_ASSET = PROJECT_ROOT / "assets" / "update_channel.json"
STUDIO_MODEL = PROJECT_ROOT / "assets" / "rembg" / "models" / "u2net" / "u2net.onnx"
DEFAULT_TORCH_INDEX = "https://download.pytorch.org/whl/cpu"
STUDIO_HIDDENIMPORTS = ("pymatting", "rembg", "onnxruntime")
MSVC_RUNTIME_NAMES = (
    "concrt140.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
)
VERSION_PATTERN = re.compile(
    r"^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$",
    re.IGNORECASE,
)
DROPBOX_API_URL = "https://api.dropboxapi.com/2"
DROPBOX_CONTENT_URL = "https://content.dropboxapi.com/2"
DROPBOX_TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
DROPBOX_UPLOAD_CHUNK = 8 * 1024 * 1024
DROPBOX_SIMPLE_UPLOAD_LIMIT = 140 * 1024 * 1024


class DropboxPublishError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class DropboxReleasePublisher:
    """Build-only Dropbox API client. Credentials are never written to assets."""

    def __init__(self, access_token: str, remote_dir: str = "/NinetyNineSeller"):
        token = str(access_token or "").strip()
        if not token:
            raise DropboxPublishError("Dropbox API 액세스 토큰이 없습니다.")
        normalized_dir = "/" + str(remote_dir or "NinetyNineSeller").strip(" /\\")
        self._access_token = token
        self.remote_dir = normalized_dir

    @classmethod
    def from_environment(cls, remote_dir: str = "/NinetyNineSeller"):
        access_token = os.getenv("DROPBOX_ACCESS_TOKEN", "").strip()
        if not access_token:
            refresh_token = os.getenv("DROPBOX_REFRESH_TOKEN", "").strip()
            app_key = os.getenv("DROPBOX_APP_KEY", "").strip()
            app_secret = os.getenv("DROPBOX_APP_SECRET", "").strip()
            if not all((refresh_token, app_key, app_secret)):
                raise DropboxPublishError(
                    "DROPBOX_ACCESS_TOKEN 또는 DROPBOX_REFRESH_TOKEN, "
                    "DROPBOX_APP_KEY, DROPBOX_APP_SECRET가 필요합니다."
                )
            access_token = cls._refresh_access_token(
                refresh_token, app_key, app_secret
            )
        return cls(access_token, remote_dir)

    @staticmethod
    def _refresh_access_token(refresh_token: str, app_key: str, app_secret: str) -> str:
        body = urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": app_key,
                "client_secret": app_secret,
            }
        ).encode("ascii")
        request = Request(
            DROPBOX_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                value = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise DropboxPublishError(
                "Dropbox 액세스 토큰 갱신에 실패했습니다."
            ) from exc
        token = str(value.get("access_token") or "").strip()
        if not token:
            raise DropboxPublishError("Dropbox 토큰 응답에 access_token이 없습니다.")
        return token

    def _request(
        self,
        url: str,
        *,
        body: bytes = b"",
        api_arg: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._access_token}"}
        if api_arg is not None:
            headers["Dropbox-API-Arg"] = json.dumps(
                dict(api_arg), ensure_ascii=True, separators=(",", ":")
            )
            headers["Content-Type"] = "application/octet-stream"
        elif json_body is not None:
            body = json.dumps(dict(json_body), ensure_ascii=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=body, headers=headers, method="POST")
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = response.read()
        except HTTPError as exc:
            request_id = exc.headers.get("X-Dropbox-Request-Id", "")
            try:
                detail = exc.read(16 * 1024).decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            message = f"Dropbox API HTTP {exc.code}"
            if request_id:
                message += f" (요청 ID: {request_id})"
            if detail:
                message += f": {detail[:600]}"
            raise DropboxPublishError(message, status=exc.code) from exc
        except (URLError, OSError) as exc:
            raise DropboxPublishError(f"Dropbox API 연결 실패: {exc}") from exc
        if not payload:
            return {}
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise DropboxPublishError("Dropbox API 응답이 JSON이 아닙니다.") from exc
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise DropboxPublishError("Dropbox API 응답 형식이 올바르지 않습니다.")
        return value

    def ensure_release_folder(self) -> None:
        try:
            self._request(
                f"{DROPBOX_API_URL}/files/create_folder_v2",
                json_body={"path": self.remote_dir, "autorename": False},
            )
        except DropboxPublishError as exc:
            if exc.status != 409:
                raise

    def _remote_path(self, name: str) -> str:
        return f"{self.remote_dir}/{Path(name).name}"

    def upload_bytes(self, value: bytes, remote_name: str) -> None:
        self._request(
            f"{DROPBOX_CONTENT_URL}/files/upload",
            body=value,
            api_arg={
                "path": self._remote_path(remote_name),
                "mode": "overwrite",
                "autorename": False,
                "mute": True,
                "strict_conflict": False,
            },
        )

    def upload_file(self, source: Path, remote_name: str) -> None:
        path = source.expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Dropbox에 올릴 파일이 없습니다: {path}")
        if path.stat().st_size <= DROPBOX_SIMPLE_UPLOAD_LIMIT:
            self.upload_bytes(path.read_bytes(), remote_name)
            return
        with path.open("rb") as stream:
            first = stream.read(DROPBOX_UPLOAD_CHUNK)
            started = self._request(
                f"{DROPBOX_CONTENT_URL}/files/upload_session/start",
                body=first,
                api_arg={"close": False},
            )
            session_id = str(started.get("session_id") or "")
            if not session_id:
                raise DropboxPublishError("Dropbox 업로드 세션 ID를 받지 못했습니다.")
            offset = len(first)
            remaining = path.stat().st_size - offset
            while remaining > DROPBOX_UPLOAD_CHUNK:
                chunk = stream.read(DROPBOX_UPLOAD_CHUNK)
                self._request(
                    f"{DROPBOX_CONTENT_URL}/files/upload_session/append_v2",
                    body=chunk,
                    api_arg={
                        "cursor": {"session_id": session_id, "offset": offset},
                        "close": False,
                    },
                )
                offset += len(chunk)
                remaining -= len(chunk)
            final_chunk = stream.read()
            self._request(
                f"{DROPBOX_CONTENT_URL}/files/upload_session/finish",
                body=final_chunk,
                api_arg={
                    "cursor": {"session_id": session_id, "offset": offset},
                    "commit": {
                        "path": self._remote_path(remote_name),
                        "mode": "overwrite",
                        "autorename": False,
                        "mute": True,
                        "strict_conflict": False,
                    },
                },
            )

    def shared_link(self, remote_name: str) -> str:
        remote_path = self._remote_path(remote_name)
        listed = self._request(
            f"{DROPBOX_API_URL}/sharing/list_shared_links",
            json_body={"path": remote_path, "direct_only": True},
        )
        links = listed.get("links")
        if isinstance(links, list) and links:
            url = str(links[0].get("url") or "").strip()
            if url:
                return url
        created = self._request(
            f"{DROPBOX_API_URL}/sharing/create_shared_link_with_settings",
            json_body={
                "path": remote_path,
                "settings": {"requested_visibility": "public"},
            },
        )
        url = str(created.get("url") or "").strip()
        if not url:
            raise DropboxPublishError("Dropbox 공개 공유 링크를 만들지 못했습니다.")
        return url

    @staticmethod
    def _direct_download_url(shared_url: str) -> str:
        parsed = urlsplit(str(shared_url or "").strip())
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise DropboxPublishError("Dropbox 공유 링크가 HTTPS URL이 아닙니다.")
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["dl"] = "1"
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
        )

    def _verify_remote_payload(
        self,
        shared_url: str,
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        request = Request(
            self._direct_download_url(shared_url),
            headers={"User-Agent": "NinetyNineSellerReleaseVerifier/1.0"},
            method="GET",
        )
        digest = hashlib.sha256()
        received = 0
        try:
            with urlopen(request, timeout=180) as response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    received += len(chunk)
        except (HTTPError, URLError, OSError) as exc:
            raise DropboxPublishError(
                "Dropbox 원격 산출물 재다운로드 검증에 실패했습니다."
            ) from exc
        actual_sha256 = digest.hexdigest().upper()
        if received != int(expected_size) or actual_sha256 != expected_sha256.upper():
            raise DropboxPublishError(
                "Dropbox 원격 산출물의 크기 또는 SHA-256이 로컬 파일과 다릅니다."
            )

    def verify_remote_file(self, source: Path, shared_url: str) -> None:
        path = source.expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"원격 검증할 로컬 파일이 없습니다: {path}")
        self._verify_remote_payload(
            shared_url,
            expected_size=path.stat().st_size,
            expected_sha256=sha256(path),
        )

    def prepare_update_channel(self) -> str:
        self.ensure_release_folder()
        remote_path = self._remote_path("version.json")
        try:
            return self.shared_link("version.json")
        except DropboxPublishError as exc:
            if exc.status != 409:
                raise
        # First release only: create a harmless manifest to obtain its stable link.
        placeholder = {
            "version": "0.0.0",
            "download_url": "https://www.dropbox.com/",
            "release_notes": "초기 배포 준비 중",
            "sha256": "0" * 64,
            "size": 0,
        }
        self.upload_bytes(
            (json.dumps(placeholder, ensure_ascii=False) + "\n").encode("utf-8"),
            Path(remote_path).name,
        )
        return self.shared_link("version.json")

    def publish_release(
        self,
        executable: Path,
        *,
        version: str,
        release_notes: str = "",
        installer: Path | None = None,
        installer_url: str = "",
    ) -> tuple[str, str]:
        normalized_version = str(version).strip().lstrip("vV")
        if not VERSION_PATTERN.fullmatch(normalized_version):
            raise ValueError(f"올바르지 않은 앱 버전입니다: {version!r}")
        validate_packaged_update_channel(executable, expected_version=normalized_version,
                                        expected_source=self.shared_link("version.json"), require_https=True)
        executable_name = f"NinetyNineSeller-{normalized_version}.exe"
        self.upload_file(executable, executable_name)
        executable_url = self.shared_link(executable_name)
        self.verify_remote_file(executable, executable_url)
        manifest = {
            "version": normalized_version,
            "download_url": executable_url,
            "release_notes": str(release_notes or "").strip(),
            "sha256": sha256(executable),
            "size": executable.stat().st_size,
        }
        if installer is not None:
            installer_path = installer.expanduser().resolve()
            if not installer_path.is_file():
                raise FileNotFoundError(f"배포할 설치 파일이 없습니다: {installer_path}")
            manifest.update(
                {
                    "installer_url": str(installer_url or "").strip(),
                    "installer_sha256": sha256(installer_path),
                    "installer_size": installer_path.stat().st_size,
                }
            )
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        self.upload_bytes(manifest_bytes, "version.json")
        manifest_url = self.shared_link("version.json")
        self._verify_remote_payload(
            manifest_url,
            expected_size=len(manifest_bytes),
            expected_sha256=hashlib.sha256(manifest_bytes).hexdigest().upper(),
        )
        return executable_url, manifest_url

    def publish_installer(self, installer: Path) -> str:
        path = installer.expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Dropbox에 올릴 설치 파일이 없습니다: {path}")
        self.upload_file(path, path.name)
        installer_url = self.shared_link(path.name)
        self.verify_remote_file(path, installer_url)
        return installer_url

    def prune_old_releases(self, current_version: str) -> list[str]:
        """Keep current and immediately preceding Windows versions after publication.

        Only exact versioned EXE/setup names in the release folder qualify.
        Gather every page before deleting; never touch unknown files.
        """
        from core.updater import _version_key

        current = str(current_version).strip().lstrip("vV")
        current_key = _version_key(current)
        pattern = re.compile(
            r"NinetyNineSeller-(?:Setup-)?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\.exe",
            re.IGNORECASE,
        )
        page = self._request(
            f"{DROPBOX_API_URL}/files/list_folder",
            json_body={"path": self.remote_dir, "recursive": False, "include_deleted": False},
        )
        releases: list[tuple[str, str]] = []
        cursors: set[str] = set()
        while True:
            entries = page.get("entries")
            if not isinstance(entries, list):
                raise DropboxPublishError("Dropbox 배포 폴더 목록 형식이 올바르지 않습니다.")
            for entry in entries:
                if not isinstance(entry, Mapping) or entry.get(".tag") != "file":
                    continue
                name = str(entry.get("name") or "")
                match = pattern.fullmatch(name)
                if match:
                    releases.append((name, match.group(1)))
            if not page.get("has_more"):
                break
            cursor = str(page.get("cursor") or "")
            if not cursor or cursor in cursors:
                raise DropboxPublishError("Dropbox 배포 폴더 페이지 정보가 올바르지 않습니다.")
            cursors.add(cursor)
            page = self._request(
                f"{DROPBOX_API_URL}/files/list_folder/continue",
                json_body={"cursor": cursor},
            )
        versions = {version for _, version in releases}
        if current not in versions:
            raise DropboxPublishError("최신 배포 파일을 찾지 못해 이전 빌드 정리를 중단했습니다.")
        if any(_version_key(version) > current_key for version in versions):
            raise DropboxPublishError("더 최신 배포가 있어 이전 빌드 정리를 중단했습니다.")
        previous = sorted((v for v in versions if v != current), key=_version_key, reverse=True)
        keep = {current, *previous[:1]}
        deleted: list[str] = []
        for name, version in sorted(releases):
            if version in keep:
                continue
            remote_path = self._remote_path(name)
            self._request(f"{DROPBOX_API_URL}/files/delete_v2", json_body={"path": remote_path})
            deleted.append(remote_path)
        return deleted

    def prune_old_installers(self, current_installer_name: str) -> list[str]:
        """Compatibility entry point; retention now covers both release artifacts."""
        match = re.fullmatch(
            r"NinetyNineSeller-Setup-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\.exe",
            Path(current_installer_name).name,
            re.IGNORECASE,
        )
        if not match:
            raise ValueError("유지할 설치 파일명이 올바르지 않습니다.")
        return self.prune_old_releases(match.group(1))


def run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    print(">", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, cwd=PROJECT_ROOT, env=env, check=True)


def smoke_test_executable(executable: Path, *, timeout: float = 30.0) -> None:
    path = executable.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"실행 검증할 EXE가 없습니다: {path}")
    with tempfile.TemporaryDirectory(prefix="ninety-nine-qt-smoke-") as profile:
        environment = os.environ.copy()
        environment["LOCALAPPDATA"] = str(Path(profile) / "Local")
        environment["APPDATA"] = str(Path(profile) / "Roaming")
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        process = subprocess.Popen([str(path), "--smoke-test"], cwd=path.parent, env=environment)
        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
            raise RuntimeError(
                "패키징 EXE가 제한 시간 안에 실제 Qt 창 실행 검증을 끝내지 못했습니다."
            ) from exc
        if return_code != 0:
            raise RuntimeError(f"패키징 EXE 실행 검증 실패(종료 코드 {return_code})")


def smoke_test_update_replacement(
    previous_executable: Path,
    new_executable: Path,
    *,
    timeout: float = 90.0,
) -> None:
    """Reproduce the PyInstaller parent/child lock and verify replacement."""

    previous = previous_executable.expanduser().resolve()
    new = new_executable.expanduser().resolve()
    if not previous.is_file() or not new.is_file():
        raise FileNotFoundError("업데이트 교체 검증에 필요한 이전/새 EXE가 없습니다.")
    with tempfile.TemporaryDirectory(prefix="ninety-nine-update-smoke-") as raw_root:
        root = Path(raw_root)
        target = root / "NinetyNineSeller.exe"
        source = root / "NinetyNineSeller-new.exe"
        log = root / "last-update.log"
        restarted_pid: int | None = None
        shutil.copy2(previous, target)
        shutil.copy2(new, source)
        test_environment = os.environ.copy()
        test_environment["LOCALAPPDATA"] = str(root / "profile" / "Local")
        test_environment["APPDATA"] = str(root / "profile" / "Roaming")
        test_environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        running = subprocess.Popen([str(target)], cwd=root, env=test_environment)
        try:
            time.sleep(5)
            if running.poll() is not None:
                raise RuntimeError("이전 PyInstaller EXE가 교체 검증 전에 종료되었습니다.")
            script = create_replacement_script(
                source,
                target,
                version="9.9.9",
                restart=True,
                log_path=log,
            )
            inherited_environment = test_environment.copy()
            inherited_environment.update(
                {
                    "_PYI_ARCHIVE_FILE": str(target),
                    "_PYI_PARENT_PROCESS_LEVEL": "1",
                    "_PYI_APPLICATION_HOME_DIR": str(root / "_MEI-stale"),
                }
            )
            inherited_environment.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
            applied = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script),
                ],
                cwd=root,
                env=inherited_environment,
                timeout=timeout,
                check=False,
            )
            if applied.returncode != 0:
                detail = log.read_text(encoding="utf-8-sig") if log.is_file() else ""
                raise RuntimeError("실제 PyInstaller 업데이트 교체 실패: " + detail)
            if sha256(target) != sha256(new):
                raise RuntimeError("업데이트 교체 후 EXE SHA-256이 새 빌드와 다릅니다.")
            status = log.read_text(encoding="utf-8-sig")
            if "\tsuccess\t" not in status:
                raise RuntimeError("업데이트 교체 성공 로그가 없습니다.")
            match = re.search(r"restart_pid=(\d+)", status)
            if match is None:
                raise RuntimeError("업데이트 재시작 프로세스 ID가 기록되지 않았습니다.")
            restarted_pid = int(match.group(1))
            time.sleep(3)
            restart_probe = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    (
                        f"if (Get-Process -Id {restarted_pid} "
                        "-ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
                    ),
                ],
                capture_output=True,
                check=False,
            )
            if restart_probe.returncode != 0:
                raise RuntimeError(
                    "PyInstaller 환경 초기화 후 새 EXE가 정상 재시작되지 않았습니다."
                )
        finally:
            if running.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(running.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            if restarted_pid is not None:
                subprocess.run(
                    ["taskkill", "/PID", str(restarted_pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
                # A onefile parent can hold the replaced executable briefly
                # while its child and temporary extraction directory finish
                # shutting down. Wait for that exact test file to unlock so
                # TemporaryDirectory cleanup does not turn a passed smoke test
                # into a false failure.
                cleanup_deadline = time.monotonic() + 15
                while target.exists() and time.monotonic() < cleanup_deadline:
                    try:
                        target.unlink()
                    except PermissionError:
                        time.sleep(0.1)
                    else:
                        break


def find_inno_compiler() -> Path:
    discovered = shutil.which("ISCC.exe") or shutil.which("ISCC")
    candidates = [Path(discovered)] if discovered else []
    for root_name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        root = os.getenv(root_name, "").strip()
        if not root:
            continue
        base = Path(root)
        if root_name == "LOCALAPPDATA":
            base /= "Programs"
        candidates.append(base / "Inno Setup 6" / "ISCC.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        "Inno Setup 6 컴파일러(ISCC.exe)를 찾지 못했습니다. "
        "winget install --id JRSoftware.InnoSetup 로 설치하세요."
    )


def build_windows_installer(version: str, *, smoke: bool = False) -> Path:
    normalized_version = str(version or "").strip().lstrip("vV")
    if not VERSION_PATTERN.fullmatch(normalized_version):
        raise ValueError(f"올바르지 않은 설치 파일 버전입니다: {version!r}")
    if not OUTPUT_EXE.is_file():
        raise FileNotFoundError(f"설치 파일에 넣을 EXE가 없습니다: {OUTPUT_EXE}")
    if not INSTALLER_SCRIPT.is_file():
        raise FileNotFoundError(f"Inno Setup 스크립트가 없습니다: {INSTALLER_SCRIPT}")
    INSTALLER_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    expected = (
        PROJECT_ROOT / "build" / "installer-smoke" / f"NinetyNineSeller-Smoke-{normalized_version}.exe"
        if smoke else INSTALLER_OUTPUT_DIR / f"NinetyNineSeller-Setup-{normalized_version}.exe"
    )
    run(
        [
            str(find_inno_compiler()),
            f"/DMyAppVersion={normalized_version}",
            *(["/DSmokeTest=1"] if smoke else []),
            str(INSTALLER_SCRIPT),
        ]
    )
    if not expected.is_file():
        raise FileNotFoundError(f"설치 파일 빌드 결과가 없습니다: {expected}")
    return expected


def smoke_test_installer(installer: Path, *, timeout: float = 240.0) -> None:
    """Compile a no-registration/no-shortcut variant; never execute release setup.

    /DIR alone is not isolation: Inno Setup shares AppId, shortcut names and
    uninstall registration with a real installation. The dedicated variant
    also disables application shutdown and has no uninstaller to run.
    """

    setup = installer.expanduser().resolve()
    if not setup.is_file():
        raise FileNotFoundError(f"실행 검증할 설치 파일이 없습니다: {setup}")
    prefix = "NinetyNineSeller-Setup-"
    if not setup.stem.startswith(prefix):
        raise ValueError("검증할 정식 설치 파일 이름에서 버전을 확인할 수 없습니다.")
    setup = build_windows_installer(setup.stem[len(prefix):], smoke=True)
    root = Path(tempfile.mkdtemp(prefix="ninety-nine-installer-smoke-"))
    install_dir = root / "app"
    try:
        install = subprocess.run(
            [
                str(setup),
                "/VERYSILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART",
                f"/DIR={install_dir}",
            ],
            cwd=setup.parent,
            timeout=timeout,
            check=False,
        )
        if install.returncode != 0:
            raise RuntimeError(
                f"격리 설치 검증 실패(종료 코드 {install.returncode})"
            )
        installed_exe = install_dir / "NinetyNineSeller.exe"
        installed_model = (
            install_dir / "models" / "rembg" / "models" / "u2net" / "u2net.onnx"
        )
        if not installed_exe.is_file() or not installed_model.is_file():
            raise FileNotFoundError("설치 결과에 EXE 또는 U2Net 모델이 없습니다.")
        if (
            installed_model.stat().st_size != U2NET_MODEL_SIZE
            or sha256(installed_model) != U2NET_MODEL_SHA256
        ):
            raise RuntimeError("설치된 U2Net 모델의 해시 검증에 실패했습니다.")
        smoke_test_executable(installed_exe, timeout=60.0)
        studio = subprocess.run(
            [str(installed_exe), "--studio-smoke-test"],
            cwd=install_dir,
            timeout=timeout,
            check=False,
        )
        if studio.returncode != 0:
            raise RuntimeError(
                f"설치된 U2Net 실제 추론 검증 실패(종료 코드 {studio.returncode})"
            )
    finally:
        if root.is_dir():
            shutil.rmtree(root, ignore_errors=True)


def ensure_project_venv() -> bool:
    """Create/use the isolated release environment and re-enter it when needed."""

    if not VENV_PYTHON.is_file():
        uv = shutil.which("uv")
        if uv:
            print(f"릴리스 전용 가상환경 생성: {VENV_PYTHON.parent}", flush=True)
            run([uv, "python", "install", RELEASE_PYTHON_VERSION])
            run(
                [
                    uv,
                    "venv",
                    "--python",
                    RELEASE_PYTHON_VERSION,
                    str(VENV_PYTHON.parent),
                ]
            )
        else:
            if "codex-runtimes" in str(sys.base_prefix).casefold():
                raise RuntimeError(
                    "Codex 번들 Python으로 릴리스 가상환경을 만들 수 없습니다. "
                    "uv를 설치하거나 일반 Python 3.12를 사용하세요."
                )
            print(f"릴리스 전용 가상환경 생성: {VENV_PYTHON.parent}", flush=True)
            venv.EnvBuilder(with_pip=True).create(VENV_PYTHON.parent)
    if Path(sys.executable).resolve() == VENV_PYTHON.resolve():
        return False
    command = [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]]
    raise SystemExit(subprocess.call(command, cwd=PROJECT_ROOT))


def installer_prefix() -> list[str]:
    pip_check = subprocess.run(
        [sys.executable, "-m", "pip", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if pip_check.returncode == 0:
        return [sys.executable, "-m", "pip", "install"]
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--python", sys.executable]
    raise RuntimeError("가상환경에 pip가 없고 PATH에서 uv도 찾지 못했습니다.")


def install_requirements(path: Path) -> None:
    run([*installer_prefix(), "-r", str(path)])


def install_ocr(torch_index_url: str) -> None:
    # Installing CPU wheels first avoids unintentionally bundling CUDA runtimes.
    run(
        [
            *installer_prefix(),
            "torch",
            "torchvision",
            "--index-url",
            torch_index_url,
        ]
    )
    install_requirements(PROJECT_ROOT / "requirements-ocr.txt")


def prepare_studio_native_runtime() -> None:
    """Replace Qt's stale VC runtime and verify Qt/ONNX can share one process."""

    if os.name != "nt":
        return
    pyqt_spec = importlib.util.find_spec("PyQt6")
    if pyqt_spec is None or not pyqt_spec.submodule_search_locations:
        raise RuntimeError("PyQt6 설치 경로를 찾지 못했습니다.")
    qt_bin = Path(next(iter(pyqt_spec.submodule_search_locations))) / "Qt6" / "bin"
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    system_runtime = system_root / "System32"
    missing = [
        str(system_runtime / name)
        for name in MSVC_RUNTIME_NAMES
        if not (system_runtime / name).is_file()
    ]
    if missing:
        raise FileNotFoundError(
            "Windows VC++ 런타임 파일이 없습니다: " + ", ".join(missing)
        )
    qt_bin.mkdir(parents=True, exist_ok=True)
    for name in MSVC_RUNTIME_NAMES:
        shutil.copy2(system_runtime / name, qt_bin / name)

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from PyQt6 import QtCore; import onnxruntime; "
                "print(QtCore.QT_VERSION_STR, onnxruntime.__version__)"
            ),
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise RuntimeError(
            "Qt와 ONNX Runtime의 DLL 호환성 검사에 실패했습니다. " + detail[-1000:]
        )
    print(f"Qt/ONNX 네이티브 런타임 호환성 확인: {probe.stdout.strip()}", flush=True)


def create_default_icon(path: Path) -> Path:
    """Generate a deterministic multi-resolution Windows icon with Pillow."""

    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 8, 248, 248), radius=52, fill="#121212")
    draw.rounded_rectangle((24, 24, 232, 232), radius=42, outline="#52525B", width=6)
    # Simple clothes-hanger mark that stays legible at 16 px.
    draw.arc((91, 46, 165, 116), 190, 350, fill="white", width=13)
    draw.line((128, 82, 128, 112), fill="white", width=13)
    draw.line((128, 110, 58, 176), fill="white", width=13)
    draw.line((128, 110, 198, 176), fill="white", width=13)
    draw.line((58, 176, 198, 176), fill="white", width=13)
    draw.ellipse((183, 44, 217, 78), fill="#10B981")
    image.save(
        path,
        format="ICO",
        sizes=[
            (16, 16),
            (24, 24),
            (32, 32),
            (48, 48),
            (64, 64),
            (128, 128),
            (256, 256),
        ],
    )
    return path


def validate_release_configuration() -> None:
    """Fail early when the one-file/windowed release contract drifts."""

    spec = SPEC_PATH.read_text(encoding="utf-8")
    if 'name="NinetyNineSeller"' not in spec or "console=console_mode" not in spec:
        raise RuntimeError("PyInstaller spec의 단일 GUI 실행 파일 설정이 올바르지 않습니다.")
    if not OFFICIAL_TEMPLATE.is_file():
        raise FileNotFoundError(
            f"번개장터 공식 엑셀 템플릿이 없습니다: {OFFICIAL_TEMPLATE}"
        )
    if not STUDIO_MODEL.is_file():
        raise FileNotFoundError(f"U2Net 스튜디오 모델이 없습니다: {STUDIO_MODEL}")
    if (
        STUDIO_MODEL.stat().st_size != U2NET_MODEL_SIZE
        or sha256(STUDIO_MODEL) != U2NET_MODEL_SHA256
    ):
        raise RuntimeError("U2Net 스튜디오 모델의 크기 또는 SHA-256이 올바르지 않습니다.")
    missing_release_assets = [
        path
        for path in (
            APP_VERSION_ASSET,
            UPDATE_CHANNEL_ASSET,
        )
        if not path.is_file()
    ]
    if missing_release_assets:
        raise FileNotFoundError(
            "업데이트 메타데이터 파일이 없습니다: "
            + ", ".join(str(path) for path in missing_release_assets)
        )
    for asset_name in (
        "app_version.json",
        "update_channel.json",
    ):
        if asset_name not in spec:
            raise RuntimeError(f"PyInstaller spec에 {asset_name} 패키징이 누락되었습니다.")
    if "data/config.json" in spec.replace("\\", "/"):
        raise RuntimeError("API 키가 포함될 수 있는 data/config.json은 EXE에 넣을 수 없습니다.")
    missing_studio_imports = [
        name for name in STUDIO_HIDDENIMPORTS if f'"{name}"' not in spec
    ]
    if missing_studio_imports:
        raise RuntimeError(
            "스튜디오 PyInstaller hidden import가 누락되었습니다: "
            + ", ".join(missing_studio_imports)
        )
    theme = (PROJECT_ROOT / "ui" / "theme.py").read_text(encoding="utf-8")
    missing_colors = [
        color
        for color in ("#121212", "#1e1e1e", "#2d2d2d", "#f4f4f5")
        if color not in theme
    ]
    if missing_colors:
        raise RuntimeError(
            "차콜 그레이 테마 색상이 누락되었습니다: " + ", ".join(missing_colors)
        )
    forbidden_blue_tokens = (
        "#0f172a",
        "#1e293b",
        "#334155",
        "#312e81",
        "#4f46e5",
        "#6366f1",
        "#3b82f6",
    )
    found = [token for token in forbidden_blue_tokens if token in theme.casefold()]
    if found:
        raise RuntimeError("테마에 블루/인디고 색상이 남아 있습니다: " + ", ".join(found))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _write_json_atomic(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.writing")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def write_release_metadata(
    version: str,
    update_source: str,
    *,
    version_path: Path = APP_VERSION_ASSET,
    channel_path: Path = UPDATE_CHANNEL_ASSET,
) -> tuple[Path, Path]:
    """Synchronize the compiled app version and its update channel."""

    normalized_version = str(version or "").strip().lstrip("vV")
    if not VERSION_PATTERN.fullmatch(normalized_version):
        raise ValueError(f"올바르지 않은 앱 버전입니다: {version!r}")
    source = str(update_source or "").strip()
    _write_json_atomic(version_path, {"version": normalized_version})
    _write_json_atomic(channel_path, {"source": source})
    return version_path, channel_path


def resolve_release_update_source(explicit_source: str, *, publisher=None, dropbox_path=None,
                                  channel_path: Path = UPDATE_CHANNEL_ASSET) -> str:
    """A local build disables publication, not the packaged update channel."""
    if publisher is not None:
        return publisher.prepare_update_channel()
    if str(explicit_source or "").strip():
        return str(explicit_source).strip()
    if dropbox_path is not None:
        return str((Path(dropbox_path) / "version.json").resolve())
    if not channel_path.is_file():
        return ""
    value = json.loads(channel_path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict) or not isinstance(value.get('source', ''), str):
        raise ValueError("기존 업데이트 채널 설정 형식이 올바르지 않습니다.")
    return value.get('source', '').strip()


def validate_packaged_update_channel(executable: Path, *, expected_version: str,
                                    expected_source: str | None = None, require_https: bool = False) -> dict:
    """Read the actual EXE assets before it can become a public release."""
    from PyInstaller.archive.readers import CArchiveReader
    try:
        archive = CArchiveReader(str(executable))
        def asset(filename):
            names = [name for name in archive.toc if name.replace('\\', '/').endswith('assets/' + filename)]
            if len(names) != 1:
                raise ValueError(f"내장 파일 누락 또는 중복: {filename}")
            return json.loads(archive.extract(names[0]).decode('utf-8-sig'))
        version = str(asset('app_version.json').get('version') or '').strip()
        source = str(asset('update_channel.json').get('source') or '').strip()
    except Exception as exc:
        raise RuntimeError("배포 EXE의 내장 업데이트 설정을 읽지 못했습니다.") from exc
    if version != str(expected_version).strip().lstrip('vV'):
        raise RuntimeError("배포 EXE 내부 버전이 릴리스 버전과 다릅니다.")
    if not source:
        raise RuntimeError("배포 EXE 내부 업데이트 채널 주소가 비어 있습니다.")
    if require_https and (urlsplit(source).scheme != 'https' or not urlsplit(source).netloc):
        raise RuntimeError("배포 EXE 업데이트 채널은 공개 HTTPS 주소여야 합니다.")
    if expected_source is not None:
        actual = DropboxReleasePublisher._direct_download_url(source) if source.startswith('https://') else source
        expected = DropboxReleasePublisher._direct_download_url(expected_source) if expected_source.startswith('https://') else expected_source
        if actual != expected:
            raise RuntimeError("배포 EXE 업데이트 채널이 게시 대상 매니페스트와 다릅니다.")
    return {'version': version, 'source': source}


def discover_dropbox_root(
    *,
    local_appdata: str | Path | None = None,
    roaming_appdata: str | Path | None = None,
    home: str | Path | None = None,
) -> Path | None:
    """Find the local Dropbox root from Dropbox's official info.json files."""

    info_candidates: list[Path] = []
    local_root = local_appdata or os.getenv("LOCALAPPDATA")
    roaming_root = roaming_appdata or os.getenv("APPDATA")
    if local_root:
        info_candidates.append(Path(local_root).expanduser() / "Dropbox" / "info.json")
    if roaming_root:
        info_candidates.append(Path(roaming_root).expanduser() / "Dropbox" / "info.json")
    for info_path in info_candidates:
        try:
            value = json.loads(info_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict):
            continue
        for account in ("personal", "business"):
            account_value = value.get(account)
            if not isinstance(account_value, dict):
                continue
            candidate = Path(str(account_value.get("path") or "")).expanduser()
            if candidate.is_dir():
                return candidate.resolve()
    fallback = Path(home or Path.home()).expanduser() / "Dropbox"
    return fallback.resolve() if fallback.is_dir() else None


def resolve_dropbox_release_path(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser().resolve()
    environment = os.getenv("NINETY_NINE_DROPBOX_PATH", "").strip()
    if environment:
        return Path(environment).expanduser().resolve()
    root = discover_dropbox_root()
    return root / "NinetyNineSeller" if root else None


def validate_update_urls(update_source: str, download_url: str, *, require_download: bool = True) -> None:
    remote_source = update_source.casefold().startswith(("https://", "http://"))
    remote_download = download_url.casefold().startswith(("https://", "http://"))
    if remote_source and not update_source.casefold().startswith("https://"):
        raise ValueError("원격 업데이트 채널은 HTTPS 주소만 사용할 수 있습니다.")
    if require_download and remote_source and not remote_download:
        raise ValueError(
            "공유 링크 업데이트에는 --download-url로 EXE의 HTTPS Dropbox 공유 링크도 지정해야 합니다."
        )
    if remote_download and not download_url.casefold().startswith("https://"):
        raise ValueError("원격 EXE 다운로드 주소는 HTTPS여야 합니다.")


def publish_to_dropbox(
    executable: Path,
    dropbox_path: Path,
    *,
    version: str = APP_VERSION,
    download_url: str = "NinetyNineSeller.exe",
    release_notes: str = "",
) -> tuple[Path, Path]:
    """Atomically publish the EXE and its update manifest to a synced folder."""

    source = executable.expanduser().resolve()
    target_dir = dropbox_path.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"배포할 EXE가 없습니다: {source}")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_exe = target_dir / "NinetyNineSeller.exe"
    temporary_exe = target_dir / ".NinetyNineSeller.exe.uploading"
    shutil.copy2(source, temporary_exe)
    temporary_exe.replace(target_exe)
    manifest = {
        "version": str(version).strip().lstrip("vV"),
        "download_url": download_url.strip() or "NinetyNineSeller.exe",
        "release_notes": release_notes.strip(),
        "sha256": sha256(target_exe),
        "size": target_exe.stat().st_size,
    }
    target_manifest = target_dir / "version.json"
    temporary_manifest = target_dir / ".version.json.uploading"
    temporary_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_manifest.replace(target_manifest)
    return target_exe, target_manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ninety-Nine Seller Windows one-file EXE builder"
    )
    parser.add_argument(
        "--include-ocr",
        action="store_true",
        help="EasyOCR, CPU Torch, torchvision, OpenCV를 EXE에 포함합니다.",
    )
    parser.add_argument(
        "--include-studio",
        action="store_true",
        help="rembg와 ONNX Runtime을 포함해 고품질 스튜디오 마스크 EXE를 만듭니다.",
    )
    parser.add_argument(
        "--torch-index-url",
        default=os.getenv("NINETY_NINE_TORCH_INDEX", DEFAULT_TORCH_INDEX),
        help="OCR 빌드에 사용할 공식 PyTorch wheel index URL입니다.",
    )
    parser.add_argument(
        "--debug-console",
        action="store_true",
        help="문제 해결용 콘솔 창이 표시되는 EXE를 만듭니다.",
    )
    parser.add_argument(
        "--use-upx",
        action="store_true",
        help="설치된 UPX로 바이너리를 압축합니다. Torch 빌드에는 권장하지 않습니다.",
    )
    parser.add_argument("--skip-install", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument(
        "--skip-exe-smoke",
        action="store_true",
        help="패키징된 EXE의 실제 Qt 창 생성 검증을 건너뜁니다.",
    )
    parser.add_argument(
        "--previous-exe",
        type=Path,
        help="새 빌드의 실제 PyInstaller 자동 교체 검증에 사용할 이전 EXE입니다.",
    )
    parser.add_argument(
        "--build-installer",
        action="store_true",
        help="EXE 빌드 후 사용자별 Windows 설치 파일을 함께 만듭니다.",
    )
    parser.add_argument(
        "--icon",
        type=Path,
        help="사용자 지정 .ico 파일. 생략하면 assets/app.ico를 자동 생성합니다.",
    )
    parser.add_argument(
        "--dropbox-path",
        type=Path,
        help=(
            "빌드 완료 후 EXE와 version.json을 복사할 Dropbox 동기화 폴더. "
            "생략하면 Dropbox info.json 또는 NINETY_NINE_DROPBOX_PATH를 탐색합니다."
        ),
    )
    parser.add_argument(
        "--publish-dropbox-api",
        action="store_true",
        help=(
            "Dropbox 데스크톱 앱 없이 API로 EXE/version.json을 업로드하고 "
            "공개 자동 업데이트 채널을 구성합니다."
        ),
    )
    parser.add_argument(
        "--dropbox-remote-dir",
        default=os.getenv("DROPBOX_RELEASE_DIR", "/NinetyNineSeller"),
        help="Dropbox API 배포 폴더 (기본값: /NinetyNineSeller)",
    )
    parser.add_argument(
        "--no-dropbox-publish",
        action="store_true",
        help="Dropbox가 감지되어도 로컬 dist에만 빌드합니다.",
    )
    parser.add_argument(
        "--update-source",
        default=os.getenv("NINETY_NINE_UPDATE_SOURCE", ""),
        help="앱이 확인할 version.json의 HTTPS 공유 링크 또는 로컬 경로",
    )
    parser.add_argument(
        "--app-version",
        default=APP_VERSION,
        help=f"배포 매니페스트 버전 (기본값: {APP_VERSION})",
    )
    parser.add_argument(
        "--download-url",
        default=os.getenv("NINETY_NINE_RELEASE_DOWNLOAD_URL", "NinetyNineSeller.exe"),
        help="version.json에 기록할 EXE 다운로드 URL 또는 로컬 상대 경로",
    )
    parser.add_argument(
        "--release-notes",
        default="",
        help="version.json에 포함할 짧은 릴리스 노트",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if ensure_project_venv():
        return 0
    if args.publish_dropbox_api and args.dropbox_path:
        raise ValueError("--publish-dropbox-api와 --dropbox-path는 함께 사용할 수 없습니다.")
    publisher = (
        DropboxReleasePublisher.from_environment(args.dropbox_remote_dir)
        if args.publish_dropbox_api
        else None
    )
    dropbox_path = None
    if publisher is None:
        dropbox_path = (
            None
            if args.no_dropbox_publish
            else resolve_dropbox_release_path(args.dropbox_path)
        )
    update_source = resolve_release_update_source(args.update_source, publisher=publisher, dropbox_path=dropbox_path)
    if publisher is not None:
        print("Dropbox 원격 업데이트 채널을 준비합니다...", flush=True)
        print("Dropbox version.json 공개 링크를 EXE에 내장합니다.", flush=True)
    elif not update_source and dropbox_path is not None:
        update_source = str((dropbox_path / "version.json").resolve())
    if publisher is None:
        validate_update_urls(update_source, args.download_url, require_download=dropbox_path is not None)
    write_release_metadata(args.app_version, update_source)
    validate_release_configuration()
    if not args.skip_install:
        install_requirements(PROJECT_ROOT / "requirements-dev.txt")
        if args.include_ocr:
            install_ocr(args.torch_index_url)
        if args.include_studio:
            install_requirements(PROJECT_ROOT / "requirements-studio.txt")

    required = ["PyInstaller", "PyQt6", "aiohttp", "bs4", "openpyxl", "PIL"]
    missing = [name for name in required if importlib.util.find_spec(name) is None]
    if args.include_studio:
        missing.extend(
            name
            for name in STUDIO_HIDDENIMPORTS
            if importlib.util.find_spec(name) is None
        )
    if missing:
        raise RuntimeError("빌드 의존성이 없습니다: " + ", ".join(missing))
    if args.include_studio:
        prepare_studio_native_runtime()

    if args.icon:
        icon = args.icon.expanduser().resolve()
        if not icon.is_file():
            raise FileNotFoundError(f"아이콘 파일을 찾을 수 없습니다: {icon}")
    else:
        icon = create_default_icon(PROJECT_ROOT / "assets" / "app.ico")

    if not args.skip_tests:
        run([sys.executable, "-m", "pytest", str(PROJECT_ROOT / "tests")])

    build_env = os.environ.copy()
    build_env.update(
        {
            "NINETY_NINE_BUILD_OCR": "1" if args.include_ocr else "0",
            "NINETY_NINE_BUILD_STUDIO": "1" if args.include_studio else "0",
            "NINETY_NINE_BUILD_CONSOLE": "1" if args.debug_console else "0",
            "NINETY_NINE_BUILD_UPX": "1" if args.use_upx else "0",
            "NINETY_NINE_BUILD_ICON": str(icon),
        }
    )
    run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            str(SPEC_PATH),
        ],
        env=build_env,
    )
    if not OUTPUT_EXE.is_file():
        raise FileNotFoundError(f"빌드 결과가 없습니다: {OUTPUT_EXE}")
    if update_source:
        validate_packaged_update_channel(OUTPUT_EXE, expected_version=args.app_version,
                                        expected_source=update_source)
    if not args.skip_exe_smoke:
        print("패키징 EXE에서 실제 Qt 메인 창을 검증합니다...", flush=True)
        smoke_test_executable(OUTPUT_EXE)
        if args.previous_exe is not None:
            print("실행 중인 이전 PyInstaller EXE의 자동 교체를 검증합니다...", flush=True)
            smoke_test_update_replacement(args.previous_exe, OUTPUT_EXE)
    print(
        f"완료: {OUTPUT_EXE}\n"
        f"크기: {OUTPUT_EXE.stat().st_size / (1024 * 1024):.2f} MB\n"
        f"SHA-256: {sha256(OUTPUT_EXE)}",
        flush=True,
    )
    installer = None
    if args.build_installer:
        print("Windows 최초 설치 파일을 만듭니다...", flush=True)
        installer = build_windows_installer(args.app_version)
        print(
            f"설치 파일: {installer}\n"
            f"크기: {installer.stat().st_size / (1024 * 1024):.2f} MB\n"
            f"SHA-256: {sha256(installer)}",
            flush=True,
        )
        if not args.skip_exe_smoke:
            print("격리 설치 후 Qt와 실제 U2Net 추론을 검증합니다...", flush=True)
            smoke_test_installer(installer)
    if publisher is not None:
        installer_url = ""
        if installer is not None:
            print("Dropbox에 최초 설치 파일을 업로드합니다...", flush=True)
            installer_url = publisher.publish_installer(installer)
        print("Dropbox에 새 EXE를 업로드합니다...", flush=True)
        executable_url, manifest_url = publisher.publish_release(
            OUTPUT_EXE,
            version=args.app_version,
            release_notes=args.release_notes,
            installer=installer,
            installer_url=installer_url,
        )
        removed_installers = publisher.prune_old_releases(args.app_version)
        print(
            "Dropbox API 배포 완료\n"
            f"EXE 공유 링크: {executable_url}\n"
            + (f"최초 설치 파일: {installer_url}\n" if installer_url else "")
            + f"업데이트 채널: {manifest_url}",
            flush=True,
        )
        if removed_installers:
            print(
                "보존 대상보다 오래된 빌드 삭제 완료: " + ", ".join(removed_installers),
                flush=True,
            )
    elif dropbox_path:
        deployed_exe, manifest = publish_to_dropbox(
            OUTPUT_EXE,
            dropbox_path,
            version=args.app_version,
            download_url=args.download_url,
            release_notes=args.release_notes,
        )
        print(
            f"Dropbox 배포 완료: {deployed_exe}\n매니페스트: {manifest}",
            flush=True,
        )
    else:
        print(
            "클라우드 배포 옵션이 없어 dist에만 빌드했습니다. "
            "양산형 자동 업데이트 배포에는 --publish-dropbox-api를 사용하세요.",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
