# -*- coding: utf-8 -*-
"""User data profile management handlers."""
import os
from pathlib import Path

from app.protocol import AppError, CommandSpec, make_profile_id
from app.target_resolver import LiveInstanceInfo, build_profile_manager, discover_live_instances
from core.data_profiles import path_key
from core.single_instance import compute_instance_names


def _require_profile_manager(ctx):
    mgr = ctx.profile_manager or build_profile_manager()
    if mgr is None:
        raise AppError(
            "POLICY_DENIED",
            "当前运行在独立隔离资料库（QUICKKV_DATA_ROOT）模式下，不支持资料库切换管理。",
            mutated=False,
        )
    return mgr


def _serialize_profile(item, *, current_root=None, pinned_roots=(), live_by_key=None):
    key = path_key(item.root)
    live = (live_by_key or {}).get(key)
    return {
        "id": make_profile_id(item.root),
        "name": item.name,
        "kind": item.kind,
        "root": str(item.root),
        "origin": item.origin,
        "blank": bool(item.blank),
        "is_current": bool(current_root and key == path_key(current_root)),
        "is_pinned": str(item.root) in pinned_roots,
        "running_pid": live.pid if live else None,
    }


def _find_profile_item(mgr, target):
    selector = str(target or "").strip()
    if not selector:
        raise AppError("INVALID_ARGUMENT", "target 不能为空。", mutated=False)
    p = Path(selector)
    if p.is_absolute():
        return mgr.profile(p)
    items = mgr.list_profiles()
    id_matches = [item for item in items if make_profile_id(item.root) == selector]
    if len(id_matches) == 1:
        return id_matches[0]
    name_matches = [item for item in items if item.name == selector or item.name.casefold() == selector.casefold()]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个名为“{selector}”的资料库，请使用绝对路径或 profile id。",
            mutated=False,
            details={"matches": [{"id": make_profile_id(x.root), "name": x.name, "root": str(x.root)} for x in name_matches]},
        )
    raise AppError("NOT_FOUND", f"未找到资料库：{selector}", mutated=False)


def handle_profile_list(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    pinned_roots = set(mgr.pinned_paths(mgr.preferences()))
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
    live = discover_live_instances(profile_manager=mgr, self_instance=self_info)
    live_by_key = {path_key(item.data_root): item for item in live}
    items = [
        _serialize_profile(item, current_root=ctx.data_root, pinned_roots=pinned_roots, live_by_key=live_by_key)
        for item in mgr.list_profiles()
    ]
    return {"total": len(items), "items": items}


def handle_profile_current(ctx, args, warnings):
    return dict(ctx.profile_dict)


def handle_profile_create(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    name = str(args.get("name") or "").strip()
    path = args.get("path")
    blank = bool(args.get("blank", False))
    created = mgr.create(name, path=path, blank=blank)
    return {"created": True, "profile": _serialize_profile(created, current_root=ctx.data_root)}


def handle_profile_add_existing(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    path = args.get("path")
    if not path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    added = mgr.add_existing(path)
    return {"added": True, "profile": _serialize_profile(added, current_root=ctx.data_root)}


def handle_profile_rename(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    item = _find_profile_item(mgr, args.get("target"))
    new_name = str(args.get("name") or "").strip()
    mgr.rename(item, new_name)
    updated = mgr.profile(item.root)
    return {"renamed": True, "profile": _serialize_profile(updated, current_root=ctx.data_root)}


def handle_profile_pin(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    item = _find_profile_item(mgr, args.get("target"))
    enabled = bool(args.get("enabled", True))
    mgr.pin(item, enabled)
    return {"pinned": enabled, "profile": _serialize_profile(item, current_root=ctx.data_root)}


def handle_profile_switch(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    item = _find_profile_item(mgr, args.get("target"))
    restart = bool(args.get("restart", False))
    if args.get("dry_run"):
        return {
            "dry_run": True,
            "current": ctx.profile_dict,
            "target": _serialize_profile(item, current_root=ctx.data_root),
            "restart": restart,
        }
    mgr.choose(item)
    restarted = False
    if restart and ctx.is_online:
        restart_fn = ctx.desktop_actions.get("schedule_restart")
        if callable(restart_fn):
            restart_fn()
            restarted = True
        else:
            warnings.append("已切换默认资料库，但当前环境未挂载桌面重启回调，请手动重启桌面端。")
    return {
        "switched": True,
        "selected": _serialize_profile(item, current_root=str(item.root)),
        "restart_scheduled": restarted,
    }


def handle_profile_migrate(ctx, args, warnings):
    mgr = _require_profile_manager(ctx)
    name = str(args.get("name") or "").strip()
    if not name:
        raise AppError("VALIDATION_ERROR", "迁移目标资料库名称不能为空。", mutated=False)
    source = mgr.profile(ctx.data_root)
    if args.get("dry_run"):
        return {
            "dry_run": True,
            "source": _serialize_profile(source, current_root=ctx.data_root),
            "target_name": name,
            "target_parent": str(mgr.managed),
            "switch_after": bool(args.get("switch", False)),
        }
    ctx.require_user_confirmation(
        "profile.migrate",
        args,
        impact_summary=f"将把资料库“{source.name}”迁移复制到 {mgr.managed}（目标名：{name}）",
        impact_details={"source": str(source.root), "target_name": name, "switch_after": bool(args.get("switch", False))},
    )
    ctx.flush_composition_ui()
    store = ctx.get_composition_store(create=False)
    if store is not None:
        store.recover_library()
    migrated = mgr.migrate(source, name)
    switched = False
    if args.get("switch"):
        mgr.choose(migrated)
        switched = True
    return {
        "migrated": True,
        "profile": _serialize_profile(migrated, current_root=str(migrated.root) if switched else ctx.data_root),
        "switched": switched,
    }


def register(dispatcher):
    dispatcher.register(CommandSpec(op="profile.list", summary="列出所有可发现用户资料库及运行状态", handler=handle_profile_list))
    dispatcher.register(CommandSpec(op="profile.current", summary="查看当前命令锁定的资料库信息", handler=handle_profile_current))
    dispatcher.register(CommandSpec(
        op="profile.create",
        summary="新建空白或带预置资源的用户资料库",
        handler=handle_profile_create,
        mutating=True,
        params_schema={"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "path": {"type": "string"}, "blank": {"type": "boolean"}}},
    ))
    dispatcher.register(CommandSpec(
        op="profile.add_existing",
        summary="注册已有自定义资料库目录",
        handler=handle_profile_add_existing,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="profile.rename",
        summary="重命名用户资料库",
        handler=handle_profile_rename,
        mutating=True,
        params_schema={"type": "object", "required": ["target", "name"], "properties": {"target": {"type": "string"}, "name": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="profile.pin",
        summary="固定或取消固定资料库到快速切换菜单",
        handler=handle_profile_pin,
        mutating=True,
        params_schema={"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}, "enabled": {"type": "boolean"}}},
    ))
    dispatcher.register(CommandSpec(
        op="profile.switch",
        summary="切换下次启动使用的默认资料库（在线可选重启）",
        handler=handle_profile_switch,
        mutating=True,
        params_schema={"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}, "restart": {"type": "boolean"}, "dry_run": {"type": "boolean"}}},
    ))
    dispatcher.register(CommandSpec(
        op="profile.migrate",
        summary="将当前资料库迁移到 Windows 本地数据目录（需人工确认）",
        handler=handle_profile_migrate,
        mutating=True,
        params_schema={"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "switch": {"type": "boolean"}, "dry_run": {"type": "boolean"}, "yes": {"type": "boolean"}}},
    ))
