from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen


DEFAULT_TIMEOUT_SECONDS = 8.0
UPDATE_USER_AGENT = "NinetyNineSeller-Updater/1.0"
FALLBACK_APP_VERSION = "1.0.0"
UPDATE_START_TIMEOUT_SECONDS = 10.0


class UpdateError(RuntimeError):
    pass


def _version_key(
    value: object,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    text = str(value or "").strip().lstrip("vV")
    match = re.fullmatch(
        r"(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
        r"(?:[-+](?P<suffix>[0-9A-Za-z.-]+))?",
        text,
    )
    if match is None:
        raise UpdateError(f"올바르지 않은 버전 문자열입니다: {value!r}")
    suffix = tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"[.-]", match.group("suffix") or "")
        if part
    )
    # Stable releases sort after prereleases with the same numeric version.
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        1 if not suffix else 0,
        suffix,
    )


def _runtime_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    return Path(frozen_root) if frozen_root else Path(__file__).resolve().parents[1]


def load_app_version(version_path: str | Path | None = None) -> str:
    path = (
        Path(version_path).expanduser().resolve()
        if version_path
        else _runtime_root() / "assets" / "app_version.json"
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        version = str(value.get("version") or "").strip().lstrip("vV")
        _version_key(version)
        return version
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, UpdateError):
        return FALLBACK_APP_VERSION


APP_VERSION = load_app_version()


def is_newer_version(candidate: object, current: object = APP_VERSION) -> bool:
    return _version_key(candidate) > _version_key(current)


def _dropbox_direct_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return url
    if "dropbox.com" not in parsed.netloc.casefold():
        return url
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.pop("raw", None)
    query["dl"] = "1"
    return urlunparse(parsed._replace(query=urlencode(query)))


def _read_json_source(source: str, timeout: float) -> tuple[dict[str, Any], str]:
    parsed = urlparse(source)
    if parsed.scheme in {"http", "https"}:
        url = _dropbox_direct_url(source)
        request = Request(url, headers={"User-Agent": UPDATE_USER_AGENT})
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = response.read(256 * 1024)
        except OSError as exc:
            raise UpdateError(f"업데이트 정보를 가져오지 못했습니다: {exc}") from exc
        try:
            decoded = json.loads(payload.decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            if b"<html" in payload[:4096].lower() or b"<!doctype html" in payload[:4096].lower():
                raise UpdateError("업데이트 링크가 version.json 대신 웹페이지를 반환했습니다. 공유 링크 만료·접근 제한 또는 다운로드 주소를 확인해 주세요.") from exc
            raise UpdateError("version.json 형식이 올바르지 않습니다.") from exc
        if not isinstance(decoded, Mapping):
            raise UpdateError("version.json 최상위 값은 객체여야 합니다.")
        return dict(decoded), url

    path = Path(source).expanduser()
    if path.is_dir():
        path /= "version.json"
    path = path.resolve()
    if not path.is_file():
        raise UpdateError(f"version.json을 찾을 수 없습니다: {path}")
    try:
        decoded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"version.json을 읽지 못했습니다: {path}") from exc
    if not isinstance(decoded, Mapping):
        raise UpdateError("version.json 최상위 값은 객체여야 합니다.")
    return dict(decoded), str(path)


@dataclass(frozen=True, slots=True)
class UpdateManifest:
    version: str
    download_url: str
    release_notes: str = ""
    sha256: str = ""
    size: int = 0
    source: str = ""

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any], *, source: str) -> UpdateManifest:
        version = str(value.get("version") or "").strip().lstrip("vV")
        _version_key(version)
        download_url = str(value.get("download_url") or "").strip()
        if not download_url:
            raise UpdateError("version.json에 download_url이 없습니다.")
        parsed_source = urlparse(source)
        parsed_download = urlparse(download_url)
        if parsed_source.scheme in {"http", "https"}:
            if not parsed_download.scheme:
                download_url = urljoin(source, download_url)
            download_url = _dropbox_direct_url(download_url)
            if urlparse(download_url).scheme != "https":
                raise UpdateError("원격 업데이트 파일은 HTTPS 주소만 허용됩니다.")
        elif not parsed_download.scheme:
            download_url = str((Path(source).parent / download_url).resolve())
        sha_value = re.sub(r"[^0-9A-Fa-f]", "", str(value.get("sha256") or ""))
        if sha_value and len(sha_value) != 64:
            raise UpdateError("sha256 값은 64자리 16진수여야 합니다.")
        if parsed_source.scheme in {"http", "https"} and not sha_value:
            raise UpdateError("원격 자동 업데이트에는 sha256 검증값이 필요합니다.")
        try:
            size = max(0, int(value.get("size") or 0))
        except (TypeError, ValueError) as exc:
            raise UpdateError("업데이트 파일 size 값이 올바르지 않습니다.") from exc
        return cls(
            version=version,
            download_url=download_url,
            release_notes=str(value.get("release_notes") or "").strip(),
            sha256=sha_value.upper(),
            size=size,
            source=source,
        )


def _source_from_config(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    if not isinstance(value, Mapping):
        return ""
    updater = value.get("updater")
    if isinstance(updater, Mapping):
        return str(updater.get("source") or "").strip()
    return str(value.get("update_source") or value.get("source") or "").strip()


def configured_update_source(
    config_path: str | Path | None = None,
    *,
    channel_path: str | Path | None = None,
) -> str:
    environment = os.getenv("NINETY_NINE_UPDATE_SOURCE", "").strip()
    if environment:
        return environment
    user_config = (
        Path(config_path).expanduser().resolve()
        if config_path
        else Path(__file__).resolve().parents[1] / "data" / "config.json"
    )
    configured = _source_from_config(user_config)
    if configured:
        return configured
    packaged_channel = (
        Path(channel_path).expanduser().resolve()
        if channel_path
        else _runtime_root() / "assets" / "update_channel.json"
    )
    return _source_from_config(packaged_channel)


def check_for_update(
    source: str,
    current_version: str = APP_VERSION,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    progress_callback: Any = None,
) -> UpdateManifest | None:
    if progress_callback:
        progress_callback(15)
    if not str(source or "").strip():
        return None
    value, resolved_source = _read_json_source(str(source).strip(), timeout)
    manifest = UpdateManifest.from_mapping(value, source=resolved_source)
    if progress_callback:
        progress_callback(100)
    return manifest if is_newer_version(manifest.version, current_version) else None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def download_update(
    manifest: UpdateManifest,
    *,
    destination_dir: str | Path | None = None,
    timeout: float = 60.0,
    progress_callback: Any = None,
) -> Path:
    base = (
        Path(destination_dir).expanduser().resolve()
        if destination_dir
        else Path(tempfile.gettempdir()) / "NinetyNineSeller" / "updates"
    )
    base.mkdir(parents=True, exist_ok=True)
    destination = base / f"NinetyNineSeller-{manifest.version}.exe"
    partial = destination.with_suffix(".exe.part")
    parsed = urlparse(manifest.download_url)
    try:
        if progress_callback:
            progress_callback(10)
        if parsed.scheme in {"http", "https"}:
            if parsed.scheme != "https":
                raise UpdateError("원격 업데이트 파일은 HTTPS 주소만 허용됩니다.")
            request = Request(
                _dropbox_direct_url(manifest.download_url),
                headers={"User-Agent": UPDATE_USER_AGENT},
            )
            with urlopen(request, timeout=timeout) as response, partial.open("wb") as out:
                shutil.copyfileobj(response, out, length=1024 * 1024)
        else:
            source_path = Path(manifest.download_url).expanduser().resolve()
            if not source_path.is_file():
                raise UpdateError(f"업데이트 실행 파일이 없습니다: {source_path}")
            shutil.copyfile(source_path, partial)
        if progress_callback:
            progress_callback(75)
        actual_size = partial.stat().st_size
        if manifest.size and actual_size != manifest.size:
            raise UpdateError(
                f"업데이트 크기 검증 실패: expected={manifest.size}, actual={actual_size}"
            )
        if manifest.sha256:
            actual_hash = _sha256_file(partial)
            if actual_hash != manifest.sha256:
                raise UpdateError("업데이트 SHA-256 검증에 실패했습니다.")
        partial.replace(destination)
        if progress_callback:
            progress_callback(100)
        return destination
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def create_replacement_script(
    downloaded_exe: str | Path,
    target_exe: str | Path,
    *,
    script_path: str | Path | None = None,
    version: str = "",
    restart: bool = True,
    log_path: str | Path | None = None,
) -> Path:
    source = Path(downloaded_exe).expanduser().resolve()
    target = Path(target_exe).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".exe":
        raise UpdateError(f"교체할 업데이트 EXE가 올바르지 않습니다: {source}")
    if target.suffix.casefold() != ".exe":
        raise UpdateError(f"현재 실행 파일 경로가 올바르지 않습니다: {target}")
    script = (
        Path(script_path).expanduser().resolve()
        if script_path
        else source.with_name(f"apply-update-{os.getpid()}.ps1")
    )
    normalized_version = str(version or "").strip().lstrip("vV")
    if normalized_version:
        _version_key(normalized_version)
    expected_hash = _sha256_file(source)
    expected_size = source.stat().st_size
    status_log = (
        Path(log_path).expanduser().resolve()
        if log_path
        else Path(os.getenv("LOCALAPPDATA", source.parent))
        / "NinetyNineSeller"
        / "updates"
        / "last-update.log"
    )
    restart_literal = "$true" if restart else "$false"
    content = f"""$ErrorActionPreference = 'Stop'
$source = {_powershell_literal(str(source))}
$target = {_powershell_literal(str(target))}
$staged = "$target.update"
$backup = "$target.previous"
$statusLog = {_powershell_literal(str(status_log))}
$expectedHash = {_powershell_literal(expected_hash)}
$expectedSize = {expected_size}
$version = {_powershell_literal(normalized_version)}
$restart = {restart_literal}

function Write-UpdateStatus([string]$status, [string]$message) {{
    $directory = Split-Path -Parent $statusLog
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $timestamp = [DateTimeOffset]::Now.ToString('o')
    "$timestamp`t$status`t$message" | Set-Content -LiteralPath $statusLog -Encoding UTF8
}}

function Get-TargetProcesses {{
    # Resolve paths only for the target executable name; enumerating every
    # process path on each wait iteration can exceed the replacement timeout.
    $targetProcessName = [WildcardPattern]::Escape([IO.Path]::GetFileNameWithoutExtension($target))
    @(Get-Process -Name $targetProcessName -ErrorAction SilentlyContinue | Where-Object {{
        try {{
            $_.Path -and ([IO.Path]::GetFullPath($_.Path) -eq $target)
        }} catch {{
            $false
        }}
    }})
}}

function Get-UpdateHash([string]$path) {{
    $algorithm = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($path)
    try {{
        ([BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '')
    }} finally {{
        $stream.Dispose()
        $algorithm.Dispose()
    }}
}}

try {{
    Write-UpdateStatus 'started' "version=$version"
    Copy-Item -LiteralPath $source -Destination $staged -Force
    if ((Get-Item -LiteralPath $staged).Length -ne $expectedSize) {{
        throw 'staged update size mismatch'
    }}
    if ((Get-UpdateHash $staged) -ne $expectedHash) {{
        throw 'staged update hash mismatch'
    }}

    Start-Sleep -Seconds 2
    for ($attempt = 0; $attempt -lt 20; $attempt++) {{
        $running = @(Get-TargetProcesses)
        if ($running.Count -eq 0) {{ break }}
        Start-Sleep -Milliseconds 500
    }}
    $running = @(Get-TargetProcesses)
    if ($running.Count -gt 0) {{
        $running | Stop-Process -Force -ErrorAction Stop
        Start-Sleep -Seconds 1
    }}
    if (@(Get-TargetProcesses).Count -gt 0) {{
        throw 'running application could not be stopped'
    }}

    Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $target) {{
        Move-Item -LiteralPath $target -Destination $backup -Force
    }}
    Move-Item -LiteralPath $staged -Destination $target -Force
    if ((Get-Item -LiteralPath $target).Length -ne $expectedSize -or
        (Get-UpdateHash $target) -ne $expectedHash) {{
        throw 'installed update verification failed'
    }}
    $restartPid = 0
    if ($restart) {{
        # The updater process inherits PyInstaller's private environment from
        # the old onefile application. Mark the replacement as a fresh
        # top-level instance before launching it; otherwise PyInstaller 6.22+
        # rejects PowerShell as a mismatched parent executable.
        $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
        $restarted = Start-Process -FilePath $target -ArgumentList @('--update-applied', $version) -WorkingDirectory (Split-Path -Parent $target) -PassThru
        $restartPid = $restarted.Id
    }}
    Write-UpdateStatus 'success' "version=$version hash=$expectedHash restart_pid=$restartPid"
    Remove-Item -LiteralPath $source -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
}} catch {{
    $detail = $_.Exception.Message
    Remove-Item -LiteralPath $staged -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $backup) {{
        Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue
        Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction SilentlyContinue
    }}
    Write-UpdateStatus 'failed' $detail
    try {{
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "업데이트 적용에 실패했습니다.`n`n$detail`n`n새 설치 파일을 실행해 주세요.",
            'Ninety-Nine Seller 업데이트 실패',
            'OK',
            'Error'
        ) | Out-Null
    }} catch {{}}
    exit 1
}}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
    script.write_text(content, encoding="utf-8-sig")
    return script


def default_update_log_path() -> Path:
    """Return the per-user updater handshake and result log path."""

    base = Path(os.getenv("LOCALAPPDATA", tempfile.gettempdir()))
    return (base / "NinetyNineSeller" / "updates" / "last-update.log").resolve()


def _wait_for_update_start(
    process: subprocess.Popen[Any],
    log_path: Path,
    *,
    timeout_seconds: float,
) -> None:
    """Fail closed unless the replacement process confirms it actually started."""

    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    last_status = ""
    while time.monotonic() < deadline:
        if log_path.is_file():
            try:
                last_status = log_path.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeError):
                last_status = ""
            if "\tstarted\t" in last_status:
                return
            if "\tfailed\t" in last_status:
                raise UpdateError(f"업데이트 교체 준비에 실패했습니다: {last_status}")
        return_code = process.poll()
        if return_code is not None:
            raise UpdateError(
                "업데이트 교체 프로세스가 준비 신호 없이 종료되었습니다. "
                f"종료 코드: {return_code}"
            )
        time.sleep(0.05)
    try:
        process.terminate()
        process.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass
    detail = f" 마지막 상태: {last_status}" if last_status else ""
    raise UpdateError(
        "업데이트 교체 프로세스의 시작 확인 시간이 초과되었습니다." + detail
    )


def schedule_update_replacement(
    downloaded_exe: str | Path,
    *,
    executable_path: str | Path | None = None,
    version: str = "",
    start_timeout_seconds: float = UPDATE_START_TIMEOUT_SECONDS,
    restart: bool = True,
) -> Path:
    if os.name != "nt":
        raise UpdateError("자동 실행 파일 교체는 Windows에서만 지원됩니다.")
    if executable_path is None and not getattr(sys, "frozen", False):
        raise UpdateError("개발 실행 중에는 EXE 자동 교체를 수행할 수 없습니다.")
    target = Path(executable_path or sys.executable).expanduser().resolve()
    log_path = default_update_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.unlink(missing_ok=True)
    script = create_replacement_script(
        downloaded_exe,
        target,
        version=version,
        log_path=log_path,
        restart=restart,
    )
    # DETACHED_PROCESS caused PowerShell to report a successful launch without
    # executing the replacement script on affected Windows installations.
    creation_flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    process = subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ],
        close_fds=True,
        creationflags=creation_flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_for_update_start(
        process,
        log_path,
        timeout_seconds=start_timeout_seconds,
    )
    return script


__all__ = [
    "APP_VERSION",
    "UpdateError",
    "UpdateManifest",
    "check_for_update",
    "configured_update_source",
    "create_replacement_script",
    "download_update",
    "default_update_log_path",
    "is_newer_version",
    "load_app_version",
    "schedule_update_replacement",
]
