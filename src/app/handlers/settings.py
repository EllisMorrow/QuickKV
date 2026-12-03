# -*- coding: utf-8 -*-
"""Global settings inspection and validated mutation handlers."""
from app.protocol import AppError, CommandSpec
from core.config import (
    PASTE_MODE_CTRL_SHIFT_V,
    PASTE_MODE_CTRL_V,
    PASTE_MODE_TYPING,
    SUPPORTED_PASTE_MODES,
)


CONFIG_SPEC = {
    "hotkeys_enabled": {"type": "bool", "writable": True, "description": "是否启用全局热键"},
    "hotkey": {"type": "str", "writable": True, "description": "呼出主窗口的全局快捷键"},
    "composition_hotkey": {"type": "str", "writable": True, "description": "组合输入回载全局快捷键（空字符串表示关闭）"},
    "shortcut_code_enabled": {"type": "bool", "writable": True, "requires_disclaimer": True, "description": "是否启用快捷码监听"},
    "string_trigger_enabled": {"type": "bool", "writable": True, "requires_disclaimer": True, "description": "是否启用连续字符串盲打触发"},
    "string_trigger_str": {"type": "str", "writable": True, "description": "连续字符串触发符"},
    "paste_mode": {"type": "enum", "enum": sorted(SUPPORTED_PASTE_MODES), "writable": True, "description": "软件粘贴方式"},
    "width": {"type": "int", "min": 200, "max": 3840, "writable": True, "description": "窗口宽度"},
    "height": {"type": "int", "min": 150, "max": 2160, "writable": True, "description": "窗口高度"},
    "theme": {"type": "enum", "enum": ["dark", "light"], "writable": True, "description": "界面主题"},
    "font_size": {"type": "int", "min": 8, "max": 48, "writable": True, "description": "字体字号"},
    "font_family": {"type": "str", "writable": True, "description": "字体名称"},
    "multi_word_search": {"type": "bool", "writable": True, "description": "空格分隔多词包含搜索"},
    "pinyin_initial_search": {"type": "bool", "writable": True, "description": "拼音首字母匹配"},
    "highlight_matches": {"type": "bool", "writable": True, "description": "高亮匹配字符"},
    "word_wrap_enabled": {"type": "bool", "writable": True, "description": "词条自动换行"},
    "show_source_enabled": {"type": "bool", "writable": True, "description": "词条归属显示"},
    "clipboard_memory_enabled": {"type": "bool", "writable": True, "description": "剪贴板文字记忆开关"},
    "clipboard_memory_count": {"type": "int", "min": 1, "max": 1000, "writable": True, "description": "剪贴板记忆最大条数"},
    "clipboard_auto_clear_enabled": {"type": "bool", "writable": True, "description": "剪贴板定时清除开关"},
    "clipboard_auto_clear_minutes": {"type": "int", "min": 1, "max": 1440, "writable": True, "description": "剪贴板定时清除分钟数"},
    "auto_restart_enabled": {"type": "bool", "writable": True, "description": "定时自动重启开关"},
    "auto_restart_interval": {"type": "int", "min": 1, "max": 1440, "writable": True, "description": "自动重启间隔分钟数"},
    "transcription_enabled": {"type": "bool", "writable": True, "description": "输出转写开关"},
    # Read-only security / consent settings (never self-escalated by AI/CLI)
    "accepted_disclaimer_info": {"type": "object", "writable": False, "description": "用户声明确认记录（只读，须由用户本人在桌面确认）"},
    "cli_enabled": {"type": "bool", "writable": False, "description": "CLI 控制总开关（只读，由用户在配置/托盘修改）"},
    "cli_allow_paste_injection": {"type": "bool", "writable": False, "description": "CLI 落字授权（只读，须由用户主动开启）"},
    "cli_allow_key_simulation": {"type": "bool", "writable": False, "description": "CLI 模拟按键授权（只读，须由用户主动开启）"},
    "cli_allow_clipboard_history_read": {"type": "bool", "writable": False, "description": "CLI 读取剪贴板历史授权（只读，须由用户主动开启）"},
    "cli_allow_unattended_destructive": {"type": "bool", "writable": False, "description": "高影响操作免人工二次确认（只读，默认关闭，须由用户主动开启）"},
    "cli_allow_tty_confirm": {"type": "bool", "writable": False, "description": "允许交互终端审批高影响操作（只读，默认关闭，默认仅允许桌面托盘审批）"},
}


def _coerce_value(key, raw):
    meta = CONFIG_SPEC[key]
    kind = meta["type"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
        raise AppError("VALIDATION_ERROR", f"配置项 '{key}' 需要布尔值。", mutated=False)
    if kind == "int":
        if isinstance(raw, bool):
            raise AppError("VALIDATION_ERROR", f"配置项 '{key}' 需要整数。", mutated=False)
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise AppError("VALIDATION_ERROR", f"配置项 '{key}' 需要整数。", mutated=False) from exc
        if "min" in meta and val < meta["min"]:
            raise AppError("VALIDATION_ERROR", f"配置项 '{key}' 不能小于 {meta['min']}。", mutated=False)
        if "max" in meta and val > meta["max"]:
            raise AppError("VALIDATION_ERROR", f"配置项 '{key}' 不能大于 {meta['max']}。", mutated=False)
        return val
    if kind == "enum":
        val = str(raw)
        if val not in meta["enum"]:
            raise AppError(
                "VALIDATION_ERROR",
                f"配置项 '{key}' 仅支持：{', '.join(meta['enum'])}。",
                mutated=False,
            )
        return val
    return str(raw)


def _snapshot_config(settings):
    return {key: getattr(settings, key) for key in CONFIG_SPEC}


def _sync_online_runtime(ctx, applied_keys):
    controller = ctx.controller
    if controller is None:
        return
    s = ctx.settings
    if "theme" in applied_keys or "font_size" in applied_keys or "font_family" in applied_keys:
        if getattr(controller, "popup", None) is not None:
            controller.popup.apply_theme(s.theme)
            if hasattr(controller.popup, "apply_font"):
                controller.popup.apply_font(s.font_size, s.font_family)
            elif hasattr(controller.popup, "apply_font_size"):
                controller.popup.apply_font_size(s.font_size)
    if "word_wrap_enabled" in applied_keys and getattr(controller, "popup", None) is not None:
        controller.popup.apply_word_wrap(s.word_wrap_enabled)
    if "show_source_enabled" in applied_keys and getattr(controller, "popup", None) is not None:
        controller.popup.apply_show_source(s.show_source_enabled)
    if "width" in applied_keys or "height" in applied_keys:
        if getattr(controller, "popup", None) is not None:
            controller.popup.resize(s.width, s.height)
    if "multi_word_search" in applied_keys or "pinyin_initial_search" in applied_keys or "highlight_matches" in applied_keys:
        if getattr(controller, "popup", None) is not None and controller.popup.isVisible():
            controller.popup.update_list(controller.popup.search_box.text())
    if "hotkeys_enabled" in applied_keys or "hotkey" in applied_keys or "composition_hotkey" in applied_keys:
        if s.hotkeys_enabled:
            controller.hotkey_manager.update_hotkeys(controller._configured_hotkeys())
        else:
            controller.hotkey_manager.stop()
    if "shortcut_code_enabled" in applied_keys:
        if s.shortcut_code_enabled:
            controller.shortcut_listener.start()
        else:
            controller.shortcut_listener.stop()
    if "string_trigger_enabled" in applied_keys or "string_trigger_str" in applied_keys:
        if s.string_trigger_enabled:
            controller.string_trigger_listener.start()
        else:
            controller.string_trigger_listener.stop()
    if "auto_restart_enabled" in applied_keys or "auto_restart_interval" in applied_keys:
        controller.update_auto_restart_timer()
    if "clipboard_auto_clear_enabled" in applied_keys or "clipboard_auto_clear_minutes" in applied_keys:
        if s.clipboard_auto_clear_enabled:
            controller.clipboard_clear_timer.start(60000)
        else:
            controller.clipboard_clear_timer.stop()

    # Keep tray checkmarks synchronized if tray menu actions exist.
    action_map = {
        "hotkeys_enabled": "toggle_hotkeys_action",
        "shortcut_code_enabled": "toggle_shortcut_code_action",
        "auto_restart_enabled": "auto_restart_action",
        "multi_word_search": "multi_word_search_action",
        "pinyin_initial_search": "pinyin_search_action",
        "clipboard_memory_enabled": "clipboard_memory_action",
        "clipboard_auto_clear_enabled": "clipboard_auto_clear_action",
        "highlight_matches": "highlight_matches_action",
        "word_wrap_enabled": "word_wrap_action",
        "show_source_enabled": "show_source_action",
    }
    for key in applied_keys:
        action_attr = action_map.get(key)
        action = getattr(controller, action_attr, None) if action_attr else None
        if action is not None:
            action.setChecked(bool(getattr(s, key)))


def handle_config_get(ctx, args, warnings):
    key = args.get("key")
    if key is not None:
        if key not in CONFIG_SPEC:
            raise AppError("NOT_FOUND", f"未知配置项：{key}", mutated=False)
        return {"key": key, "value": getattr(ctx.settings, key)}
    return {"values": _snapshot_config(ctx.settings)}


def handle_config_schema(ctx, args, warnings):
    return {"fields": CONFIG_SPEC}


def _apply_config_patch(ctx, patch):
    if not isinstance(patch, dict) or not patch:
        raise AppError("INVALID_ARGUMENT", "配置变更不能为空。", mutated=False)

    coerced = {}
    for key, raw in patch.items():
        if key not in CONFIG_SPEC:
            raise AppError("INVALID_ARGUMENT", f"未知配置项：{key}", mutated=False)
        meta = CONFIG_SPEC[key]
        if not meta["writable"]:
            raise AppError(
                "POLICY_DENIED",
                f"配置项 '{key}' 为受保护只读字段，不允许通过 CLI/AI 修改。",
                mutated=False,
                details={"key": key},
            )
        val = _coerce_value(key, raw)
        if meta.get("requires_disclaimer") and val is True and not ctx.check_disclaimer_accepted():
            raise AppError(
                "DISCLAIMER_REQUIRED",
                f"尚未确认当前版本用户声明，不允许开启 '{key}'。",
                mutated=False,
                hint="请先由用户在桌面端启动 QuickKV 并阅读确认启动声明。",
            )
        coerced[key] = val

    previous = {k: getattr(ctx.settings, k) for k in coerced}
    for key, val in coerced.items():
        setattr(ctx.settings, key, val)
    if not ctx.settings.save():
        for key, val in previous.items():
            setattr(ctx.settings, key, val)
        raise AppError("STORAGE_ERROR", "保存配置文件失败，已回滚内存设置。", mutated=False)

    _sync_online_runtime(ctx, set(coerced.keys()))
    return {"updated": coerced, "previous": previous}


def handle_config_set(ctx, args, warnings):
    key = args.get("key")
    if not key or "value" not in args:
        raise AppError("INVALID_ARGUMENT", "必须提供 key 和 value。", mutated=False)
    return _apply_config_patch(ctx, {str(key): args["value"]})


def handle_config_patch(ctx, args, warnings):
    return _apply_config_patch(ctx, args.get("values"))


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="config.get",
        summary="读取全部或指定配置项",
        handler=handle_config_get,
        params_schema={"type": "object", "properties": {"key": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="config.set",
        summary="校验并更新单个配置项（在线时实时同步桌面端）",
        handler=handle_config_set,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["key", "value"],
            "properties": {"key": {"type": "string"}, "value": {}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="config.patch",
        summary="一次校验并更新多个配置项",
        handler=handle_config_patch,
        mutating=True,
        params_schema={"type": "object", "required": ["values"], "properties": {"values": {"type": "object"}}},
    ))
    dispatcher.register(CommandSpec(
        op="config.schema",
        summary="列出全部配置项的类型、范围、只读保护及说明",
        handler=handle_config_schema,
        bypass_cli_disabled=True,
    ))
