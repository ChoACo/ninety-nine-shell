"""Validate external names before they become Windows workspace paths."""
from __future__ import annotations

import re


def safe_path_component(value: object) -> str:
    name = str(value or "")
    if (not name or name in {".", ".."} or name != name.strip()
            or name.endswith(".") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", name.split('.')[0])):
        raise ValueError("외부 파일/배치 이름에 허용되지 않는 경로 문자가 있습니다.")
    return name
