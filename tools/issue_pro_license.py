from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def ensure_issuer_key(private_path: Path, public_path: Path) -> None:
    if private_path.is_file():
        private_key = serialization.load_pem_private_key(
            private_path.read_bytes(), password=None
        )
    else:
        private_path.parent.mkdir(parents=True, exist_ok=True)
        private_key = ec.generate_private_key(ec.SECP256R1())
        private_path.write_bytes(
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    public_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.write_bytes(
        private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )


def issue(private_path: Path, profile_id: str, display_name: str) -> str:
    private_key = serialization.load_pem_private_key(
        private_path.read_bytes(), password=None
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
    signature = private_key.sign(signed, ec.ECDSA(hashes.SHA256()))
    return f"NNS1.{payload_part}.{_b64url(signature)}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--private-key", required=True)
    parser.add_argument("--public-key", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    private_path = Path(args.private_key).expanduser().resolve()
    public_path = Path(args.public_key).expanduser().resolve()
    ensure_issuer_key(private_path, public_path)
    output = Path(args.output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    licenses = {
        "junhyeok": issue(private_path, "junhyeok", "준혁"),
        "minseung": issue(private_path, "minseung", "민승"),
    }
    output.write_text(
        json.dumps(licenses, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
