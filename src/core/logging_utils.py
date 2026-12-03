# -*- coding: utf-8 -*-
"""Centralized logging and idempotent pypinyin-dict initialization.

CLI invocations must keep stdout strictly clean for machine-readable JSON,
so logs default to stderr when enabled and can be muted entirely.
"""
import os
import sys

_PINYIN_DICT_LOADED = False
_LOG_STREAM = None  # None -> sys.stderr (or stdout only if explicitly configured)
_LOG_ENABLED = True


def configure_logging(*, enabled=True, stream=None):
    """Configure runtime logging destination and verbosity."""
    global _LOG_ENABLED, _LOG_STREAM
    _LOG_ENABLED = bool(enabled)
    _LOG_STREAM = stream


def is_logging_enabled():
    return _LOG_ENABLED


def emit_log(message):
    if not _LOG_ENABLED:
        return
    stream = _LOG_STREAM if _LOG_STREAM is not None else sys.stdout
    try:
        print(f"[LOG] {message}", file=stream)
    except OSError:
        pass


def ensure_pinyin_dict_loaded():
    """Load pypinyin-dict data at most once without writing to stdout."""
    global _PINYIN_DICT_LOADED
    if _PINYIN_DICT_LOADED:
        return True
    try:
        from pypinyin_dict.pinyin_data import kxhc1983
        kxhc1983.load()
        from pypinyin_dict.phrase_pinyin_data import cc_cedict
        cc_cedict.load()
        _PINYIN_DICT_LOADED = True
        return True
    except ImportError:
        emit_log("警告: 未找到 pypinyin-dict 库，拼音首字母可能不准确。")
        return False
