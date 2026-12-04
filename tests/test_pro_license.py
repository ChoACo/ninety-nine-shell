from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from core.pro_license import LicenseError, ProLicenseManager, verify_license_token
from core.secure_store import SecureStore


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _license_fixture(tmp_path, profile_id="junhyeok", display_name="준혁"):
    private = ec.generate_private_key(ec.SECP256R1())
    public_path = tmp_path / "public.pem"
    public_path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    payload = json.dumps(
        {
            "version": 1,
            "tier": "pro",
            "profile_id": profile_id,
            "display_name": display_name,
            "permanent": True,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_part = _b64url(payload)
    signed = f"NNS1.{payload_part}".encode("ascii")
    signature = private.sign(signed, ec.ECDSA(hashes.SHA256()))
    return public_path, f"NNS1.{payload_part}.{_b64url(signature)}"


def test_signed_license_selects_fixed_profile_and_rejects_tampering(tmp_path):
    public_path, token = _license_fixture(tmp_path)
    license_value = verify_license_token(token, public_key_path=public_path)
    assert license_value.profile_id == "junhyeok"
    assert license_value.display_name == "준혁"

    payload, signature = token.rsplit(".", 1)
    with pytest.raises(LicenseError, match="서명"):
        verify_license_token(f"{payload[:-1]}A.{signature}", public_key_path=public_path)


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows DPAPI")
def test_license_manager_persists_encrypted_and_can_deactivate(tmp_path):
    public_path, token = _license_fixture(tmp_path, "minseung", "민승")
    secure_path = tmp_path / "secrets.json"
    manager = ProLicenseManager(
        public_key_path=public_path,
        store=SecureStore(secure_path, service="test-pro-license"),
    )
    assert manager.activate(token).profile_id == "minseung"
    assert manager.load().display_name == "민승"
    assert token not in secure_path.read_text(encoding="utf-8")
    manager.deactivate()
    assert manager.load() is None
