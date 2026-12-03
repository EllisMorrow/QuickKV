# -*- coding: utf-8 -*-
import os
import sys

from core.logging_utils import emit_log
from core.runtime_paths import RuntimePaths
from utils.paths import get_base_path, get_data_root, resource_path, set_data_root


def _apply_runtime_paths(paths):
    global BASE_PATH, USER_DATA_DIR, AUTO_LOAD_DIR, WORD_FILE, CONFIG_FILE
    global COMPOSITION_DB, COMPOSITION_LIBRARY, COMPOSITION_BACKUPS_DIR
    global CLIPBOARD_HISTORY_FILE, CLIPBOARD_TIMESTAMP_FILE, CACHE_FILE
    global RANKING_STATE_FILE, ICON_PATH
    BASE_PATH = paths.base_path
    USER_DATA_DIR = paths.user_data_dir
    AUTO_LOAD_DIR = paths.auto_load_dir
    WORD_FILE = paths.word_file
    CONFIG_FILE = paths.config_file
    COMPOSITION_DB = paths.composition_db
    COMPOSITION_LIBRARY = paths.composition_library
    COMPOSITION_BACKUPS_DIR = paths.composition_backups_dir
    CLIPBOARD_HISTORY_FILE = paths.clipboard_history_file
    CLIPBOARD_TIMESTAMP_FILE = paths.clipboard_timestamp_file
    CACHE_FILE = paths.cache_file
    RANKING_STATE_FILE = paths.ranking_state_file
    ICON_PATH = paths.icon_path
    return paths


def refresh_paths(data_root=None):
    """Recompute module-level path constants after changing the active data root."""
    if data_root is not None:
        set_data_root(data_root)
    return _apply_runtime_paths(RuntimePaths.from_root(get_data_root()))


_apply_runtime_paths(RuntimePaths.from_root(get_data_root()))
CLIPBOARD_TEXT_MAX_BYTES = 1 * 1024 * 1024

DEBUG_MODE = True
from version import VERSION
DISCLAIMER_REVISION = "3"

PASTE_MODE_CTRL_V = "ctrl_v"
PASTE_MODE_CTRL_SHIFT_V = "ctrl_shift_v"
PASTE_MODE_TYPING = "typing"
SUPPORTED_PASTE_MODES = {
    PASTE_MODE_CTRL_V,
    PASTE_MODE_CTRL_SHIFT_V,
    PASTE_MODE_TYPING,
}

def log(message):
    if DEBUG_MODE:
        emit_log(message)

def normalize_library_path(path):
    """统一词库路径格式，避免大小写和相对路径导致的重复判断失真。"""
    return os.path.normcase(os.path.abspath(path))

def get_internal_library_paths():
    """返回所有不应混入普通词库池的内部专用文件路径。"""
    return {
        normalize_library_path(CLIPBOARD_HISTORY_FILE),
    }

def is_internal_library_file(path):
    if not path:
        return False
    return normalize_library_path(path) in get_internal_library_paths()

def is_eligible_library_file(path):
    """判断一个文件是否可以作为普通词库文件参与加载。"""
    return (
        bool(path)
        and os.path.isfile(path)
        and path.lower().endswith(".md")
        and not is_internal_library_file(path)
    )

def list_eligible_md_files(folder_path):
    """列出目录首层可参与普通词库加载的 md 文件。"""
    files, _ = list_eligible_md_files_with_status(folder_path)
    return files


def list_eligible_md_files_with_status(folder_path):
    """列出目录首层可参与普通词库加载的 md 文件及枚举是否成功。"""
    if not folder_path or not os.path.isdir(folder_path):
        return [], False

    files = []
    try:
        for name in os.listdir(folder_path):
            full_path = os.path.join(folder_path, name)
            if is_eligible_library_file(full_path):
                files.append(os.path.abspath(full_path))
    except Exception as e:
        log(f"扫描目录 {folder_path} 时列出 md 文件失败: {e}")
        return [], False

    return sorted(files, key=lambda path: os.path.basename(path).lower()), True

# --- 主题颜色定义 ---
THEMES = {
    "dark": {
        "bg_color": "#21252b", "border_color": "#3c424b", "text_color": "#d1d5db",
        "title_color": "#8c929c",
        "input_bg_color": "#2c313a", "item_hover_bg": "#3a3f4b",
        "item_selected_bg": "#405061", "item_selected_text": "#d1d5db",
        "highlight_color": "#5294e2" # 新增：高亮颜色
    },
    "light": {
        "bg_color": "#fdfdfd", "border_color": "#cccccc", "text_color": "#202020",
        "title_color": "#a0a0a0",
        "input_bg_color": "#ffffff", "item_hover_bg": "#f0f0f0",
        "item_selected_bg": "#dbe4ee", "item_selected_text": "#202020",
        "highlight_color": "#007acc" # 新增：高亮颜色
    }
}

# --- 自定义列表项绘制代理 ---
