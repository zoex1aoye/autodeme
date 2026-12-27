"""跨平台持久用户数据目录解析（零新增依赖，严格对齐 Windows / macOS / Linux 规范）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "autodeme"


def get_user_data_dir(*, platform_name: str | None = None) -> Path:
    """返回应用级持久用户数据根目录（关机/升级安装包绝不丢失）。

    - Windows: ``%LOCALAPPDATA%\\autodeme``（回退 ``~/AppData/Local/autodeme``）
    - macOS: ``~/Library/Application Support/autodeme``
    - Linux / 其他: ``${XDG_DATA_HOME:-~/.local/share}/autodeme``
    """
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / APP_DIR_NAME
    if plat == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / APP_DIR_NAME


def default_db_path() -> Path:
    return get_user_data_dir() / "ledger.sqlite3"


def default_vault_dir() -> Path:
    return get_user_data_dir() / "vault"


def default_logs_dir() -> Path:
    return get_user_data_dir() / "logs"


def default_artifacts_dir() -> Path:
    return get_user_data_dir() / "artifacts"


def default_knowledge_dir() -> Path:
    return get_user_data_dir() / "knowledge"
