from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from core.secure_store import SecureStore


LICENSE_PREFIX = "NNS1"
SUPPORTED_PROFILES = {
    "junhyeok": "준혁",
    "minseung": "민승",
}


class LicenseError(ValueError):
    pass


def _runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)).resolve()
    return Path(__file__).resolve().parents[1]


def default_public_key_path() -> Path:
    override = os.getenv("NINETY_NINE_LICENSE_PUBLIC_KEY", "").strip()
    return (
        Path(override).expanduser().resolve()
        if override
        else _runtime_root() / "assets" / "pro_license_public.pem"
    )


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (ValueError, TypeError) as exc:
        raise LicenseError("라이선스 키 형식이 올바르지 않습니다.") from exc


@dataclass(frozen=True, slots=True)
class ProLicense:
    profile_id: str
    display_name: str
    token: str
    permanent: bool = True


def verify_license_token(
    token: str,
    *,
    public_key_path: str | Path | None = None,
) -> ProLicense:
    normalized = "".join(str(token or "").split())
    parts = normalized.split(".")
    if len(parts) != 3 or parts[0] != LICENSE_PREFIX:
        raise LicenseError("라이선스 키 형식이 올바르지 않습니다.")
    payload_bytes = _b64url_decode(parts[1])
    signature = _b64url_decode(parts[2])
    key_path = (
        Path(public_key_path).expanduser().resolve()
        if public_key_path is not None
        else default_public_key_path()
    )
    if not key_path.is_file():
        raise LicenseError("라이선스 검증 공개키를 찾을 수 없습니다.")
    try:
        public_key = serialization.load_pem_public_key(key_path.read_bytes())
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            raise TypeError("EC public key required")
        public_key.verify(
            signature,
            f"{LICENSE_PREFIX}.{parts[1]}".encode("ascii"),
            ec.ECDSA(hashes.SHA256()),
        )
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise LicenseError("서명이 올바르지 않은 라이선스 키입니다.") from exc
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise LicenseError("라이선스 정보가 손상되었습니다.") from exc
    if not isinstance(payload, Mapping):
        raise LicenseError("라이선스 정보 형식이 올바르지 않습니다.")
    if payload.get("version") != 1 or payload.get("tier") != "pro":
        raise LicenseError("지원하지 않는 라이선스 종류입니다.")
    profile_id = str(payload.get("profile_id") or "").strip().casefold()
    if profile_id not in SUPPORTED_PROFILES:
        raise LicenseError("허용되지 않은 Pro 프로필입니다.")
    if payload.get("permanent") is not True:
        raise LicenseError("영구 라이선스 키가 아닙니다.")
    display_name = str(payload.get("display_name") or "").strip()
    if display_name != SUPPORTED_PROFILES[profile_id]:
        raise LicenseError("라이선스 프로필 정보가 일치하지 않습니다.")
    return ProLicense(profile_id, display_name, normalized, True)


class ProLicenseManager:
    def __init__(
        self,
        *,
        public_key_path: str | Path | None = None,
        store: SecureStore | None = None,
    ) -> None:
        self.public_key_path = public_key_path
        self.store = store or SecureStore(service="NinetyNineSeller.ProLicense")

    def load(self) -> ProLicense | None:
        token = self.store.get("pro_license")
        if not token:
            return None
        try:
            return verify_license_token(token, public_key_path=self.public_key_path)
        except LicenseError:
            return None

    def activate(self, token: str) -> ProLicense:
        license_value = verify_license_token(
            token,
            public_key_path=self.public_key_path,
        )
        self.store.set("pro_license", license_value.token)
        return license_value

    def deactivate(self) -> None:
        self.store.delete("pro_license")


__all__ = [
    "LICENSE_PREFIX",
    "LicenseError",
    "ProLicense",
    "ProLicenseManager",
    "SUPPORTED_PROFILES",
    "default_public_key_path",
    "verify_license_token",
]
