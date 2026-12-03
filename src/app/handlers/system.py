# -*- coding: utf-8 -*-
"""System introspection, diagnostics, desktop lifecycle, and UI control handlers."""
import os
import sqlite3

from app.protocol import AppError, CommandSpec, SCHEMA_VERSION
from app.target_resolver import LiveInstanceInfo, discover_live_instances
from core.composition.mode import InputMode
from core.config import DISCLAIMER_REVISION, VERSION
from core.single_instance import compute_instance_names
from core.transcription import parse_rules


def _make_capabilities_handler(dispatcher):
    def handle_capabilities(ctx, args, warnings):
        specs = dispatcher.list_specs()
        return {
            "version": VERSION,
            "schema_version": SCHEMA_VERSION,
            "mode": ctx.mode,
            "online": ctx.is_online,
            "permissions": {
                "cli_enabled": bool(ctx.settings.cli_enabled),
                "paste_injection": bool(ctx.settings.cli_allow_paste_injection),
                "key_simulation": bool(ctx.settings.cli_allow_key_simulation),
                "clipboard_history_read": bool(ctx.settings.cli_allow_clipboard_history_read),
            },
            "commands": [spec.to_public_dict() for spec in specs],
        }
    return handle_capabilities


def _make_schema_handler(dispatcher):
    def handle_schema(ctx, args, warnings):
        op = args.get("command")
        if op:
            spec = dispatcher.get(str(op))
            if spec is None:
                raise AppError("NOT_FOUND", f"未找到命令：{op}", mutated=False)
            return spec.to_public_dict()
        return {
            "schema_version": SCHEMA_VERSION,
            "commands": {spec.op: spec.to_public_dict() for spec in dispatcher.list_specs()},
        }
    return handle_schema


def handle_status(ctx, args, warnings):
    store = ctx.get_composition_store(create=False)
    comp_info = {"initialized": store is not None, "library_pending": False, "module_count": 0, "group_count": 0}
    if store is not None:
        from core.composition.groups import Catalog
        catalog = Catalog.load(store.get("catalog"))
        comp_info = {
            "initialized": True,
            "library_pending": store.library_pending(),
            "module_count": len(catalog.modules),
            "group_count": len(catalog.groups),
            "selected_module": catalog.selected_module,
        }

    self_info = None
    if ctx.is_online:
        srv_name, _ = compute_instance_names(ctx.paths.user_data_dir)
        self_info = LiveInstanceInfo(
            pid=os.getpid(),
            data_root=ctx.data_root,
            user_data_dir=ctx.paths.user_data_dir,
            profile_name=ctx.profile_dict.get("name", ""),
            profile_kind=ctx.profile_dict.get("kind", ""),
            server_name=srv_name,
            ready=True,
            legacy=False,
        )
    live = discover_live_instances(profile_manager=ctx.profile_manager, self_instance=self_info)
    return {
        "version": VERSION,
        "mode": ctx.mode,
        "online": ctx.is_online,
        "pid": os.getpid() if ctx.is_online else None,
        "profile": ctx.profile_dict,
        "disclaimer_accepted": ctx.check_disclaimer_accepted(),
        "disclaimer_revision": DISCLAIMER_REVISION,
        "permissions": {
            "cli_enabled": bool(ctx.settings.cli_enabled),
            "paste_injection": bool(ctx.settings.cli_allow_paste_injection),
            "key_simulation": bool(ctx.settings.cli_allow_key_simulation),
            "clipboard_history_read": bool(ctx.settings.cli_allow_clipboard_history_read),
        },
        "features": {
            "hotkeys_enabled": bool(ctx.settings.hotkeys_enabled),
            "hotkey": ctx.settings.hotkey,
            "shortcut_code_enabled": bool(ctx.settings.shortcut_code_enabled),
            "string_trigger_enabled": bool(ctx.settings.string_trigger_enabled),
            "paste_mode": ctx.settings.paste_mode,
            "clipboard_memory_enabled": bool(ctx.settings.clipboard_memory_enabled),
            "transcription_enabled": bool(ctx.settings.transcription_enabled),
            "theme": ctx.settings.theme,
        },
        "counts": {
            "words": len(ctx.word_manager.word_blocks),
            "active_library_files": len(ctx.word_manager.active_file_paths),
            "manual_libraries": len(ctx.settings.libraries),
            "auto_libraries": len(ctx.settings.auto_libraries),
            "clipboard_history": len(ctx.word_manager.clipboard_history),
        },
        "composition": comp_info,
        "live_instances": [item.to_dict() for item in live],
    }


def handle_doctor(ctx, args, warnings):
    checks = []

    def add_check(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add_check("user_data_dir", os.path.isdir(ctx.paths.user_data_dir), ctx.paths.user_data_dir)
    add_check("auto_load_dir", os.path.isdir(ctx.paths.auto_load_dir), ctx.paths.auto_load_dir)
    add_check("config_file", os.path.isfile(ctx.paths.config_file), ctx.paths.config_file)

    missing_libs = [
        lib["path"]
        for lib in (list(ctx.settings.libraries) + list(ctx.settings.auto_libraries))
        if lib.get("enabled", True) and not os.path.exists(lib.get("path", ""))
    ]
    add_check("enabled_libraries_exist", not missing_libs, f"缺失 {len(missing_libs)} 个" if missing_libs else "全部存在")

    try:
        if ctx.settings.transcription_rules:
            parse_rules(ctx.settings.transcription_rules)
        add_check("transcription_rules", True, "语法有效")
    except Exception as exc:
        add_check("transcription_rules", False, str(exc))

    if os.path.isfile(ctx.paths.composition_db):
        try:
            conn = sqlite3.connect(ctx.paths.composition_db, timeout=2)
            try:
                res = conn.execute("PRAGMA integrity_check").fetchall()
            finally:
                conn.close()
            add_check("composition_db_integrity", res == [("ok",)], str(res))
        except Exception as exc:
            add_check("composition_db_integrity", False, str(exc))
        store = ctx.get_composition_store(create=False)
        pending = store.library_pending() if store else False
        add_check("composition_library_intent", not pending, "存在待恢复事务" if pending else "无挂起事务")
    else:
        add_check("composition_db_integrity", True, "尚未初始化（正常）")

    return {
        "healthy": all(c["ok"] for c in checks),
        "checks": checks,
    }


def handle_app_stop(ctx, args, warnings):
    ctx.require_online("app.stop")
    stop_fn = ctx.desktop_actions.get("schedule_stop")
    if not callable(stop_fn):
        raise AppError("INTERNAL_ERROR", "桌面实例未注册停止动作。", mutated=False)
    ctx.flush_composition_ui()
    stop_fn()
    return {"stopping": True}


def handle_app_restart(ctx, args, warnings):
    ctx.require_online("app.restart")
    restart_fn = ctx.desktop_actions.get("schedule_restart")
    if not callable(restart_fn):
        raise AppError("INTERNAL_ERROR", "桌面实例未注册重启动作。", mutated=False)
    ctx.flush_composition_ui()
    restart_fn()
    return {"restarting": True}


def handle_ui_show(ctx, args, warnings):
    ctx.require_online("ui.show")
    popup = ctx.controller.popup
    mode_name = str(args.get("mode") or "search").lower()
    mode_map = {
        "search": InputMode.SEARCH,
        "continuous": InputMode.CONTINUOUS,
        "composition": InputMode.COMPOSITION,
    }
    if mode_name not in mode_map:
        raise AppError("INVALID_ARGUMENT", f"不支持的界面模式：{mode_name}", mutated=False)

    if not popup.isVisible():
        ctx.controller.on_hotkey_triggered()
    if popup.input_mode != mode_map[mode_name]:
        popup.set_mode(mode_map[mode_name])
    if mode_name == "search" and args.get("query") is not None:
        popup.search_box.setText(str(args["query"]))
        popup.update_list(popup.search_box.text())
    return {"visible": bool(popup.isVisible()), "mode": popup.input_mode.value}


def handle_ui_hide(ctx, args, warnings):
    ctx.require_online("ui.hide")
    ctx.controller.popup.hide()
    return {"visible": bool(ctx.controller.popup.isVisible())}


def handle_ui_toggle(ctx, args, warnings):
    ctx.require_online("ui.toggle")
    ctx.controller.on_hotkey_triggered()
    return {"visible": bool(ctx.controller.popup.isVisible()), "mode": ctx.controller.popup.input_mode.value}


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="system.capabilities",
        summary="列出全部可用命令、权限状态和当前运行模式",
        handler=_make_capabilities_handler(dispatcher),
        bypass_cli_disabled=True,
    ))
    dispatcher.register(CommandSpec(
        op="system.schema",
        summary="输出指定命令或全部命令的 JSON Schema 定义",
        handler=_make_schema_handler(dispatcher),
        bypass_cli_disabled=True,
        params_schema={"type": "object", "properties": {"command": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="system.status",
        summary="查看当前资料库、运行实例、功能开关、授权与数据统计",
        handler=handle_status,
        bypass_cli_disabled=True,
    ))
    dispatcher.register(CommandSpec(
        op="system.doctor",
        summary="对配置、词库、转写规则和组合输入数据库执行健康检查",
        handler=handle_doctor,
        bypass_cli_disabled=True,
    ))
    dispatcher.register(CommandSpec(op="app.stop", summary="安全退出正在运行的 QuickKV 桌面端", handler=handle_app_stop, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(op="app.restart", summary="重启正在运行的 QuickKV 桌面端", handler=handle_app_restart, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(
        op="ui.show",
        summary="呼出 QuickKV 主弹窗并切换到指定模式（search/continuous/composition）",
        handler=handle_ui_show,
        online_only=True,
        params_schema={"type": "object", "properties": {"mode": {"type": "string", "enum": ["search", "continuous", "composition"]}, "query": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(op="ui.hide", summary="隐藏 QuickKV 主弹窗", handler=handle_ui_hide, online_only=True))
    dispatcher.register(CommandSpec(op="ui.toggle", summary="切换 QuickKV 主弹窗显示状态", handler=handle_ui_toggle, online_only=True))
