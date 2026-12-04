from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import build as build_module
from build import (
    DropboxPublishError,
    DropboxReleasePublisher,
    discover_dropbox_root,
    publish_to_dropbox,
    write_release_metadata,
)
from core.updater import (
    UpdateError,
    check_for_update,
    configured_update_source,
    create_replacement_script,
    download_update,
    is_newer_version,
    load_app_version,
    schedule_update_replacement,
)


def test_semantic_version_comparison_handles_stable_and_prerelease():
    assert is_newer_version("1.1.0", "1.0.9")
    assert is_newer_version("1.1.0", "1.1.0-rc.1")
    assert not is_newer_version("1.0.0", "1.0.0")
    assert not is_newer_version("1.0.0-rc.1", "1.0.0")


def test_packaged_version_and_update_channel_are_loaded_safely(tmp_path, monkeypatch):
    version_path = tmp_path / "app_version.json"
    version_path.write_text('{"version":"2.4.1"}', encoding="utf-8")
    assert load_app_version(version_path) == "2.4.1"
    version_path.write_text('{"version":"broken"}', encoding="utf-8")
    assert load_app_version(version_path) == "1.0.0"

    user_config = tmp_path / "missing-config.json"
    channel = tmp_path / "update_channel.json"
    channel.write_text(
        json.dumps({"source": "D:/Dropbox/NinetyNineSeller/version.json"}),
        encoding="utf-8",
    )
    monkeypatch.delenv("NINETY_NINE_UPDATE_SOURCE", raising=False)
    assert configured_update_source(user_config, channel_path=channel).endswith(
        "version.json"
    )
    monkeypatch.setenv(
        "NINETY_NINE_UPDATE_SOURCE", "https://example.test/version.json"
    )
    assert (
        configured_update_source(user_config, channel_path=channel)
        == "https://example.test/version.json"
    )


def test_build_metadata_and_dropbox_info_discovery(tmp_path):
    version_path = tmp_path / "assets" / "app_version.json"
    channel_path = tmp_path / "assets" / "update_channel.json"
    write_release_metadata(
        "1.7.0",
        "https://www.dropbox.com/s/example/version.json?dl=0",
        version_path=version_path,
        channel_path=channel_path,
    )
    assert json.loads(version_path.read_text(encoding="utf-8")) == {
        "version": "1.7.0"
    }
    assert json.loads(channel_path.read_text(encoding="utf-8"))["source"].endswith(
        "version.json?dl=0"
    )

    dropbox_root = tmp_path / "Dropbox"
    dropbox_root.mkdir()
    info_dir = tmp_path / "LocalAppData" / "Dropbox"
    info_dir.mkdir(parents=True)
    (info_dir / "info.json").write_text(
        json.dumps({"personal": {"path": str(dropbox_root)}}), encoding="utf-8"
    )
    assert discover_dropbox_root(local_appdata=tmp_path / "LocalAppData") == (
        dropbox_root.resolve()
    )


def test_local_manifest_check_download_and_hash_validation(tmp_path):
    release = tmp_path / "dropbox"
    release.mkdir()
    executable = release / "NinetyNineSeller.exe"
    executable.write_bytes(b"safe-release-binary")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    (release / "version.json").write_text(
        json.dumps(
            {
                "version": "1.1.0",
                "download_url": "NinetyNineSeller.exe",
                "release_notes": "삭제 및 업데이트 UX",
                "sha256": digest,
                "size": executable.stat().st_size,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    manifest = check_for_update(str(release), "1.0.0")
    assert manifest is not None
    assert manifest.version == "1.1.0"
    downloaded = download_update(manifest, destination_dir=tmp_path / "downloads")
    assert downloaded.read_bytes() == executable.read_bytes()

    executable.write_bytes(b"tampered")
    with pytest.raises(UpdateError, match="크기 검증 실패|SHA-256"):
        download_update(manifest, destination_dir=tmp_path / "tampered")


def test_replacement_script_uses_literal_paths_and_restart(tmp_path):
    downloaded = tmp_path / "new seller.exe"
    target = tmp_path / "NinetyNineSeller.exe"
    downloaded.write_bytes(b"new")
    target.write_bytes(b"old")

    script = create_replacement_script(downloaded, target, version="1.2.3")
    content = script.read_text(encoding="utf-8-sig")
    assert "Copy-Item -LiteralPath" in content
    assert "Start-Process -FilePath $target" in content
    assert "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'" in content
    assert "-WorkingDirectory (Split-Path -Parent $target)" in content
    assert "-PassThru" in content
    assert content.index("PYINSTALLER_RESET_ENVIRONMENT") < content.index(
        "Start-Process -FilePath $target"
    )
    assert "Stop-Process -Force" in content
    assert "[Security.Cryptography.SHA256]::Create()" in content
    assert "$target.previous" in content
    assert "--update-applied" in content
    assert "Write-UpdateStatus 'success'" in content
    assert "restart_pid=$restartPid" in content
    assert str(downloaded.resolve()) in content
    assert str(target.resolve()) in content


@pytest.mark.skipif(os.name != "nt", reason="Windows updater integration")
def test_replacement_script_stops_locked_app_and_atomically_replaces_it(tmp_path):
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    target = tmp_path / "NinetyNineSeller.exe"
    downloaded = tmp_path / "new.exe"
    shutil.copy2(system32 / "cmd.exe", target)
    shutil.copy2(system32 / "where.exe", downloaded)
    expected = hashlib.sha256(downloaded.read_bytes()).hexdigest().upper()
    log = tmp_path / "last-update.log"
    script = create_replacement_script(
        downloaded,
        target,
        version="9.9.9",
        restart=False,
        log_path=log,
    )
    locked = subprocess.Popen(
        [str(target), "/c", "ping 127.0.0.1 -n 60 >nul"],
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )
    try:
        time.sleep(0.5)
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
            timeout=30,
            check=False,
        )
        assert applied.returncode == 0
        assert locked.wait(timeout=5) != 0
        assert hashlib.sha256(target.read_bytes()).hexdigest().upper() == expected
        assert not downloaded.exists()
        assert not target.with_name(f"{target.name}.previous").exists()
        assert "\tsuccess\t" in log.read_text(encoding="utf-8-sig")
    finally:
        if locked.poll() is None:
            locked.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows updater launch integration")
def test_real_schedule_path_waits_for_handshake_and_replaces(tmp_path, monkeypatch):
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    target = tmp_path / "NinetyNineSeller.exe"
    downloaded = tmp_path / "new.exe"
    shutil.copy2(system32 / "cmd.exe", target)
    shutil.copy2(system32 / "where.exe", downloaded)
    expected = hashlib.sha256(downloaded.read_bytes()).hexdigest().upper()
    log = tmp_path / "schedule-update.log"
    monkeypatch.setattr("core.updater.default_update_log_path", lambda: log)

    schedule_update_replacement(
        downloaded,
        executable_path=target,
        version="9.9.9",
        restart=False,
    )

    deadline = time.monotonic() + 20
    success_logged = False
    while time.monotonic() < deadline:
        try:
            success_logged = "\tsuccess\t" in log.read_text(encoding="utf-8-sig")
        except (FileNotFoundError, PermissionError):
            # The background updater may still hold the log while flushing it.
            success_logged = False
        if success_logged and target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest().upper() == expected:
            break
        time.sleep(0.1)
    assert hashlib.sha256(target.read_bytes()).hexdigest().upper() == expected
    assert success_logged


def test_build_publish_writes_exe_and_version_manifest(tmp_path):
    source = tmp_path / "source.exe"
    source.write_bytes(b"release-v1.2.0")

    deployed, manifest_path = publish_to_dropbox(
        source,
        tmp_path / "Dropbox" / "NinetyNineSeller",
        version="1.2.0",
        download_url="https://www.dropbox.com/s/example/NinetyNineSeller.exe?dl=0",
        release_notes="프로페셔널 UI",
    )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert deployed.read_bytes() == source.read_bytes()
    assert manifest["version"] == "1.2.0"
    assert manifest["size"] == source.stat().st_size
    assert manifest["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest().upper()
    assert not list(manifest_path.parent.glob("*.uploading"))


def test_dropbox_api_release_uses_public_exe_link_and_verified_manifest(
    tmp_path, monkeypatch
):
    monkeypatch.setattr('build.validate_packaged_update_channel', lambda *a, **k: None)
    executable = tmp_path / "NinetyNineSeller.exe"
    executable.write_bytes(b"cloud-release")
    publisher = DropboxReleasePublisher("test-token")
    uploaded: dict[str, bytes] = {}

    monkeypatch.setattr(
        publisher,
        "upload_file",
        lambda source, remote_name: uploaded.__setitem__(remote_name, source.read_bytes()),
    )
    monkeypatch.setattr(
        publisher,
        "upload_bytes",
        lambda value, remote_name: uploaded.__setitem__(remote_name, value),
    )
    monkeypatch.setattr(
        publisher,
        "shared_link",
        lambda name: f"https://www.dropbox.com/s/test/{name}?dl=0",
    )
    monkeypatch.setattr(publisher, "verify_remote_file", lambda *_args: None)
    monkeypatch.setattr(publisher, "_verify_remote_payload", lambda *_args, **_kwargs: None)

    executable_url, manifest_url = publisher.publish_release(
        executable, version="3.0.0", release_notes="자동 업데이트"
    )
    manifest = json.loads(uploaded["version.json"].decode("utf-8"))
    assert executable_url.endswith("NinetyNineSeller-3.0.0.exe?dl=0")
    assert manifest_url.endswith("version.json?dl=0")
    assert uploaded["NinetyNineSeller-3.0.0.exe"] == executable.read_bytes()
    assert manifest["download_url"] == executable_url
    assert manifest["version"] == "3.0.0"
    assert manifest["sha256"] == hashlib.sha256(b"cloud-release").hexdigest().upper()
    assert "test-token" not in uploaded["version.json"].decode("utf-8")


def test_dropbox_api_release_publishes_installer_before_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr('build.validate_packaged_update_channel', lambda *a, **k: None)
    executable = tmp_path / "NinetyNineSeller.exe"
    installer = tmp_path / "NinetyNineSeller-Setup-1.1.0.exe"
    executable.write_bytes(b"cloud-release")
    installer.write_bytes(b"installer-release")
    publisher = DropboxReleasePublisher("test-token")
    uploaded: dict[str, bytes] = {}

    monkeypatch.setattr(
        publisher,
        "upload_file",
        lambda source, remote_name: uploaded.__setitem__(remote_name, source.read_bytes()),
    )
    monkeypatch.setattr(
        publisher,
        "upload_bytes",
        lambda value, remote_name: uploaded.__setitem__(remote_name, value),
    )
    monkeypatch.setattr(
        publisher,
        "shared_link",
        lambda name: f"https://www.dropbox.com/s/test/{name}?dl=0",
    )
    monkeypatch.setattr(publisher, "verify_remote_file", lambda *_args: None)
    monkeypatch.setattr(publisher, "_verify_remote_payload", lambda *_args, **_kwargs: None)

    installer_url = publisher.publish_installer(installer)
    publisher.publish_release(
        executable,
        version="1.1.0",
        release_notes="최초 설치 파일 제공",
        installer=installer,
        installer_url=installer_url,
    )

    manifest = json.loads(uploaded["version.json"].decode("utf-8"))
    assert uploaded[installer.name] == installer.read_bytes()
    assert manifest["installer_url"] == installer_url
    assert manifest["installer_size"] == installer.stat().st_size
    assert manifest["installer_sha256"] == hashlib.sha256(
        installer.read_bytes()
    ).hexdigest().upper()


def test_dropbox_api_release_rejects_invalid_version_before_upload(
    tmp_path, monkeypatch
):
    executable = tmp_path / "NinetyNineSeller.exe"
    executable.write_bytes(b"cloud-release")
    publisher = DropboxReleasePublisher("test-token")
    uploads: list[str] = []
    monkeypatch.setattr(
        publisher,
        "upload_file",
        lambda _source, remote_name: uploads.append(remote_name),
    )

    with pytest.raises(ValueError, match="올바르지 않은 앱 버전"):
        publisher.publish_release(executable, version="latest")

    assert uploads == []


def test_dropbox_remote_verification_streams_and_checks_hash(tmp_path, monkeypatch):
    source = tmp_path / "release.exe"
    source.write_bytes(b"verified-remote-release")
    publisher = DropboxReleasePublisher("test-token")
    requested: list[str] = []

    class Response:
        def __init__(self):
            self._chunks = iter((b"verified-", b"remote-release", b""))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            return next(self._chunks)

    def fake_urlopen(request, timeout):
        requested.append(request.full_url)
        assert timeout == 180
        return Response()

    monkeypatch.setattr(build_module, "urlopen", fake_urlopen)
    publisher.verify_remote_file(
        source, "https://www.dropbox.com/s/test/release.exe?dl=0"
    )

    assert requested == ["https://www.dropbox.com/s/test/release.exe?dl=1"]


def test_dropbox_remote_verification_rejects_mismatch(monkeypatch):
    publisher = DropboxReleasePublisher("test-token")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            return b""

    monkeypatch.setattr(build_module, "urlopen", lambda *_args, **_kwargs: Response())
    with pytest.raises(DropboxPublishError, match="크기 또는 SHA-256"):
        publisher._verify_remote_payload(
            "https://www.dropbox.com/s/test/release.exe?dl=0",
            expected_size=1,
            expected_sha256="0" * 64,
        )


def test_dropbox_cleanup_keeps_current_and_previous_versioned_installers(monkeypatch):
    publisher = DropboxReleasePublisher("test-token")
    deleted: list[str] = []

    def fake_request(url, *, json_body=None, **_kwargs):
        if url.endswith("/list_folder"):
            return {
                "entries": [
                    {".tag": "file", "name": "NinetyNineSeller-Setup-1.1.1.exe"},
                    {".tag": "file", "name": "NinetyNineSeller-Setup-1.1.2.exe"},
                    {".tag": "file", "name": "NinetyNineSeller-Setup-1.1.3.exe"},
                    {".tag": "file", "name": "NinetyNineSeller.exe"},
                    {".tag": "file", "name": "notes.txt"},
                ]
            }
        if url.endswith("/delete_v2"):
            deleted.append(str((json_body or {}).get("path") or ""))
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(publisher, "_request", fake_request)
    removed = publisher.prune_old_installers(
        "NinetyNineSeller-Setup-1.1.3.exe"
    )

    assert removed == [
        "/NinetyNineSeller/NinetyNineSeller-Setup-1.1.1.exe",
    ]
    assert deleted == removed


def test_dropbox_large_file_uses_chunked_upload_session(tmp_path, monkeypatch):
    source = tmp_path / "large.exe"
    source.write_bytes(b"0123456789ABCDEFGHIJ")
    publisher = DropboxReleasePublisher("test-token")
    calls: list[tuple[str, bytes, dict]] = []

    monkeypatch.setattr(build_module, "DROPBOX_SIMPLE_UPLOAD_LIMIT", 10)
    monkeypatch.setattr(build_module, "DROPBOX_UPLOAD_CHUNK", 8)

    def fake_request(url, *, body=b"", api_arg=None, **_kwargs):
        calls.append((url, body, dict(api_arg or {})))
        return {"session_id": "session-1"} if url.endswith("/start") else {}

    monkeypatch.setattr(publisher, "_request", fake_request)
    publisher.upload_file(source, "NinetyNineSeller.exe")

    assert [url.rsplit("/", 1)[-1] for url, _body, _arg in calls] == [
        "start",
        "append_v2",
        "finish",
    ]
    assert calls[1][2]["cursor"]["offset"] == 8
    assert calls[2][2]["cursor"]["offset"] == 16
    assert b"".join(body for _url, body, _arg in calls) == source.read_bytes()


def test_dropbox_api_accepts_null_success_response(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b"null"

    monkeypatch.setattr(build_module, "urlopen", lambda *_args, **_kwargs: Response())
    publisher = DropboxReleasePublisher("test-token")
    assert publisher._request("https://example.test/append") == {}


def test_first_dropbox_release_bootstraps_stable_manifest_link(monkeypatch):
    publisher = DropboxReleasePublisher("test-token")
    uploaded: dict[str, bytes] = {}
    attempts = {"count": 0}
    monkeypatch.setattr(publisher, "ensure_release_folder", lambda: None)

    def fake_shared_link(name):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise DropboxPublishError("not found", status=409)
        return f"https://www.dropbox.com/s/test/{name}?dl=0"

    monkeypatch.setattr(publisher, "shared_link", fake_shared_link)
    monkeypatch.setattr(
        publisher,
        "upload_bytes",
        lambda value, remote_name: uploaded.__setitem__(remote_name, value),
    )
    link = publisher.prepare_update_channel()
    placeholder = json.loads(uploaded["version.json"].decode("utf-8"))
    assert link.endswith("version.json?dl=0")
    assert placeholder["version"] == "0.0.0"


def test_dropbox_retention_pages_keeps_two_versions_and_unknown_files(monkeypatch):
    publisher = DropboxReleasePublisher('test-token')
    deleted = []
    def entry(name):
        return {'.tag': 'file', 'name': name}
    def request(url, *, json_body=None, **kwargs):
        if url.endswith('/list_folder'):
            return {'entries': [entry('NinetyNineSeller-1.1.8.exe'), entry('NinetyNineSeller-Setup-1.1.8.exe')], 'has_more': True, 'cursor': 'page2'}
        if url.endswith('/continue'):
            assert json_body == {'cursor': 'page2'}
            return {'entries': [entry(name) for name in ['NinetyNineSeller-1.1.9.exe', 'NinetyNineSeller-Setup-1.1.9.exe', 'NinetyNineSeller-1.1.10.exe', 'NinetyNineSeller-Setup-1.1.10.exe', 'version.json', 'NinetyNineSeller.exe', 'notes.txt']], 'has_more': False}
        if url.endswith('/delete_v2'):
            deleted.append(json_body['path'])
            return {}
        raise AssertionError(url)
    monkeypatch.setattr(publisher, '_request', request)
    assert publisher.prune_old_releases('1.1.10') == deleted
    assert set(deleted) == {'/NinetyNineSeller/NinetyNineSeller-1.1.8.exe', '/NinetyNineSeller/NinetyNineSeller-Setup-1.1.8.exe'}


@pytest.mark.parametrize('names', [
    ['NinetyNineSeller-1.1.8.exe'],
    ['NinetyNineSeller-1.1.10.exe', 'NinetyNineSeller-1.1.11.exe'],
])
def test_dropbox_retention_rejects_missing_or_superseded_release(monkeypatch, names):
    publisher = DropboxReleasePublisher('test-token')
    def request(url, **kwargs):
        assert url.endswith('/list_folder'), 'No deletions allowed'
        return {'entries': [{'.tag': 'file', 'name': name} for name in names]}
    monkeypatch.setattr(publisher, '_request', request)
    with pytest.raises(DropboxPublishError):
        publisher.prune_old_releases('1.1.10')
