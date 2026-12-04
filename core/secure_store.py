from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from pathlib import Path
from threading import RLock
from typing import Any, Mapping


class SecureStoreError(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(value: bytes) -> tuple[_DataBlob, Any]:
    buffer = ctypes.create_string_buffer(value)
    return (
        _DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))),
        buffer,
    )


def _crypt_protect(value: bytes, *, entropy: bytes) -> bytes:
    if os.name != "nt":
        raise SecureStoreError("보안 저장소는 Windows DPAPI 환경에서만 사용할 수 있습니다.")
    input_blob, input_buffer = _blob(value)
    entropy_blob, entropy_buffer = _blob(entropy)
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    success = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "Ninety-Nine Seller secret",
        ctypes.byref(entropy_blob),
        None,
        None,
        0x01,
        ctypes.byref(output_blob),
    )
    _ = input_buffer, entropy_buffer
    if not success:
        raise SecureStoreError("Windows DPAPI 암호화에 실패했습니다.")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def _crypt_unprotect(value: bytes, *, entropy: bytes) -> bytes:
    if os.name != "nt":
        raise SecureStoreError("보안 저장소는 Windows DPAPI 환경에서만 사용할 수 있습니다.")
    input_blob, input_buffer = _blob(value)
    entropy_blob, entropy_buffer = _blob(entropy)
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    success = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        0x01,
        ctypes.byref(output_blob),
    )
    _ = input_buffer, entropy_buffer
    if not success:
        raise SecureStoreError("Windows DPAPI 복호화에 실패했습니다.")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def default_secure_store_path() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "NinetyNineSeller" / "security" / "secrets.json"


class SecureStore:
    """Small DPAPI-backed key/value store; ciphertext is bound to this Windows user."""

    _process_lock = RLock()

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        service: str = "NinetyNineSeller",
    ) -> None:
        self.path = (
            Path(path).expanduser().resolve()
            if path is not None
            else default_secure_store_path().resolve()
        )
        self._entropy = f"{service}:v1".encode("utf-8")
        # UI/settings/Drive clients can own separate instances of the same file.
        self._lock = self._process_lock

    def _read(self, *, strict: bool = False) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if strict:
                raise SecureStoreError("손상된 보안 저장소를 덮어쓰지 않았습니다.") from exc
            return {}
        if not isinstance(payload, Mapping) or payload.get("version") != 1:
            if strict:
                raise SecureStoreError("지원하지 않는 보안 저장소를 덮어쓰지 않았습니다.")
            return {}
        values = payload.get("values")
        if not isinstance(values, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in values.items()):
            if strict:
                raise SecureStoreError("손상된 보안 저장소 항목을 덮어쓰지 않았습니다.")
            return {}
        return {
            str(key): str(value)
            for key, value in dict(values or {}).items()
            if isinstance(key, str) and isinstance(value, str)
        }

    def _write(self, values: Mapping[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"version": 1, "values": dict(values)}
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def set(self, name: str, value: str) -> None:
        key = str(name).strip()
        if not key:
            raise ValueError("보안 저장소 키 이름이 비어 있습니다.")
        with self._lock:
            values = self._read(strict=True)
            if value:
                protected = _crypt_protect(value.encode("utf-8"), entropy=self._entropy)
                values[key] = base64.b64encode(protected).decode("ascii")
            else:
                values.pop(key, None)
            self._write(values)

    def get(self, name: str) -> str:
        with self._lock:
            encoded = self._read().get(str(name).strip(), "")
        if not encoded:
            return ""
        try:
            protected = base64.b64decode(encoded, validate=True)
            return _crypt_unprotect(protected, entropy=self._entropy).decode("utf-8")
        except (ValueError, UnicodeError, SecureStoreError):
            return ""

    def delete(self, name: str) -> None:
        self.set(name, "")


def temporary_secure_store_path(prefix: str = "nns-secure-") -> Path:
    """Return a test-only location without creating a plaintext secret file."""

    return Path(tempfile.gettempdir()) / f"{prefix}{os.getpid()}.json"


__all__ = [
    "SecureStore",
    "SecureStoreError",
    "default_secure_store_path",
]
