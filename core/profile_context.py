from __future__ import annotations

import os
from pathlib import Path

from core.pro_license import ProLicense


def app_data_root() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return (base / "NinetyNineSeller").resolve()


def pro_profile_root(license_value: ProLicense) -> Path:
    return app_data_root() / "pro" / license_value.profile_id


def pro_workspace_path(license_value: ProLicense) -> Path:
    return pro_profile_root(license_value) / "workspace" / "last-session.json"


def pro_knowledge_db_path(license_value: ProLicense) -> Path:
    return pro_profile_root(license_value) / "database" / "app_knowledge.db"


__all__ = [
    "app_data_root",
    "pro_knowledge_db_path",
    "pro_profile_root",
    "pro_workspace_path",
]
