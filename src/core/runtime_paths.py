# -*- coding: utf-8 -*-
"""Structured runtime paths for a resolved QuickKV data root."""
from dataclasses import dataclass
import os
from pathlib import Path

from utils.paths import get_base_path, get_data_root, resource_path


@dataclass(frozen=True)
class RuntimePaths:
    base_path: str
    data_root: str
    user_data_dir: str
    auto_load_dir: str
    word_file: str
    config_file: str
    composition_db: str
    composition_library: str
    composition_backups_dir: str
    clipboard_history_file: str
    clipboard_timestamp_file: str
    cache_file: str
    ranking_state_file: str
    icon_path: str

    @classmethod
    def from_root(cls, data_root=None):
        root = os.path.abspath(os.fspath(data_root)) if data_root is not None else os.path.abspath(get_data_root())
        user_data_dir = os.path.join(root, "用户数据")
        auto_load_dir = os.path.join(root, "MD词库-需自动载入的请放入")
        return cls(
            base_path=get_base_path(),
            data_root=root,
            user_data_dir=user_data_dir,
            auto_load_dir=auto_load_dir,
            word_file=os.path.join(auto_load_dir, "词库.md"),
            config_file=os.path.join(user_data_dir, "config.ini"),
            composition_db=os.path.join(user_data_dir, "组合输入.sqlite3"),
            composition_library=os.path.join(auto_load_dir, "组合输入.md"),
            composition_backups_dir=os.path.join(user_data_dir, "组合输入备份"),
            clipboard_history_file=os.path.join(auto_load_dir, "剪贴板词库-勿删.md"),
            clipboard_timestamp_file=os.path.join(user_data_dir, "clipboard_timestamps.json"),
            cache_file=os.path.join(user_data_dir, "cache.json"),
            ranking_state_file=os.path.join(user_data_dir, "ranking_state.json"),
            icon_path=resource_path("icon.png"),
        )


def resolve_local_app_data_root():
    """Return Windows per-user local data root without requiring PySide6."""
    override = os.environ.get("QUICKKV_PROFILE_BASE")
    if override is not None:
        return override
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data and Path(local_app_data).is_absolute():
            return local_app_data
    try:
        from PySide6.QtCore import QStandardPaths
        return QStandardPaths.writableLocation(QStandardPaths.GenericDataLocation)
    except Exception:
        return ""
