# -*- coding: utf-8 -*-
"""Library management handlers (manual files/folders and auto-load directory)."""
import copy
import os

from app.handlers.words import _writable_targets
from app.protocol import AppError, CommandSpec
from core.config import (
    is_eligible_library_file,
    list_eligible_md_files,
    normalize_library_path,
)


def _save_and_reload(ctx, *, previous_libraries=None, previous_auto=None):
    if not ctx.settings.save():
        if previous_libraries is not None:
            ctx.settings.libraries = previous_libraries
        if previous_auto is not None:
            ctx.settings.auto_libraries = previous_auto
        raise AppError("STORAGE_ERROR", "保存词库配置失败，已回滚内存状态。", mutated=False)
    if ctx.controller is not None:
        ctx.controller.restart_file_observer()
    ctx.reload_libraries()


def _count_blocks_by_path(ctx):
    counts = {}
    for block in ctx.word_manager.word_blocks:
        norm = normalize_library_path(block.get("source_path", ""))
        counts[norm] = counts.get(norm, 0) + 1
    return counts


def handle_library_list(ctx, args, warnings):
    kind_filter = args.get("type", "all")
    counts = _count_blocks_by_path(ctx)

    def _format_entry(lib, source_type):
        path = lib.get("path", "")
        kind = lib.get("kind", "file")
        files = list_eligible_md_files(path) if kind == "folder" else ([path] if is_eligible_library_file(path) else [])
        word_count = sum(counts.get(normalize_library_path(f), 0) for f in files)
        return {
            "source_type": source_type,
            "kind": kind,
            "path": path,
            "name": os.path.basename(path),
            "enabled": bool(lib.get("enabled", True)),
            "exists": os.path.isdir(path) if kind == "folder" else os.path.isfile(path),
            "file_count": len(files),
            "word_count": word_count,
        }

    items = []
    if kind_filter in ("all", "manual"):
        items.extend(_format_entry(lib, "manual") for lib in ctx.settings.libraries)
    if kind_filter in ("all", "auto"):
        items.extend(_format_entry(lib, "auto") for lib in ctx.settings.auto_libraries)
    return {
        "auto_load_dir": ctx.paths.auto_load_dir,
        "total": len(items),
        "items": items,
    }


def handle_library_writable_targets(ctx, args, warnings):
    targets = _writable_targets(ctx)
    return {"total": len(targets), "items": targets}


def handle_library_add_file(ctx, args, warnings):
    raw_path = args.get("path")
    if not raw_path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    abs_path = os.path.abspath(str(raw_path))
    if not is_eligible_library_file(abs_path):
        raise AppError("VALIDATION_ERROR", f"不是有效的 Markdown 词库文件：{abs_path}", mutated=False)
    norm = normalize_library_path(abs_path)
    for lib in ctx.settings.libraries:
        if lib.get("kind", "file") == "file" and normalize_library_path(lib.get("path", "")) == norm:
            return {"added": False, "already_exists": True, "path": abs_path}

    prev = copy.deepcopy(ctx.settings.libraries)
    ctx.settings.libraries.append({"path": abs_path, "enabled": bool(args.get("enabled", True)), "kind": "file"})
    _save_and_reload(ctx, previous_libraries=prev)
    return {"added": True, "path": abs_path, "kind": "file"}


def handle_library_add_folder(ctx, args, warnings):
    raw_path = args.get("path")
    if not raw_path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    abs_path = os.path.abspath(str(raw_path))
    if not os.path.isdir(abs_path):
        raise AppError("NOT_FOUND", f"目录不存在：{abs_path}", mutated=False)
    norm = normalize_library_path(abs_path)
    for lib in ctx.settings.libraries:
        if lib.get("kind", "file") == "folder" and normalize_library_path(lib.get("path", "")) == norm:
            return {"added": False, "already_exists": True, "path": abs_path}

    prev = copy.deepcopy(ctx.settings.libraries)
    ctx.settings.libraries.append({"path": abs_path, "enabled": bool(args.get("enabled", True)), "kind": "folder"})
    _save_and_reload(ctx, previous_libraries=prev)
    return {"added": True, "path": abs_path, "kind": "folder", "file_count": len(list_eligible_md_files(abs_path))}


def _set_enabled(ctx, path, enabled):
    if not path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    norm = normalize_library_path(path) if os.path.isabs(str(path)) else None
    prev_manual = copy.deepcopy(ctx.settings.libraries)
    prev_auto = copy.deepcopy(ctx.settings.auto_libraries)

    matched = []
    for bucket_name, bucket in (("manual", ctx.settings.libraries), ("auto", ctx.settings.auto_libraries)):
        for lib in bucket:
            lib_path = lib.get("path", "")
            if (norm and normalize_library_path(lib_path) == norm) or (
                not norm and os.path.basename(lib_path).casefold() == str(path).casefold()
            ):
                matched.append((bucket_name, lib))

    if not matched:
        raise AppError("NOT_FOUND", f"未找到词库：{path}", mutated=False)
    if len(matched) > 1 and not norm:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个同名词库“{path}”，请传入绝对路径。",
            mutated=False,
            details={"matches": [m[1]["path"] for m in matched]},
        )

    for _, lib in matched:
        lib["enabled"] = bool(enabled)
    _save_and_reload(ctx, previous_libraries=prev_manual, previous_auto=prev_auto)
    return {"path": matched[0][1]["path"], "enabled": bool(enabled), "source_type": matched[0][0]}


def handle_library_enable(ctx, args, warnings):
    return _set_enabled(ctx, args.get("path"), True)


def handle_library_disable(ctx, args, warnings):
    return _set_enabled(ctx, args.get("path"), False)


def handle_library_remove(ctx, args, warnings):
    raw_path = args.get("path")
    if not raw_path:
        raise AppError("INVALID_ARGUMENT", "path 不能为空。", mutated=False)
    norm = normalize_library_path(raw_path) if os.path.isabs(str(raw_path)) else None
    prev = copy.deepcopy(ctx.settings.libraries)
    remaining = []
    removed = []
    for lib in ctx.settings.libraries:
        lib_path = lib.get("path", "")
        if (norm and normalize_library_path(lib_path) == norm) or (
            not norm and os.path.basename(lib_path).casefold() == str(raw_path).casefold()
        ):
            removed.append(lib_path)
        else:
            remaining.append(lib)
    if not removed:
        raise AppError("NOT_FOUND", f"手动词库列表中未找到：{raw_path}", mutated=False)
    if len(removed) > 1 and not norm:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个同名手动词库“{raw_path}”，请传入绝对路径。",
            mutated=False,
            details={"matches": removed},
        )
    ctx.settings.libraries = remaining
    _save_and_reload(ctx, previous_libraries=prev)
    return {"removed": True, "paths": removed}


def handle_library_scan_auto(ctx, args, warnings):
    auto_dir = ctx.paths.auto_load_dir
    os.makedirs(auto_dir, exist_ok=True)
    disk_files = list_eligible_md_files(auto_dir)
    disk_by_norm = {normalize_library_path(p): p for p in disk_files}
    prev_auto = copy.deepcopy(ctx.settings.auto_libraries)
    existing_enabled = {
        normalize_library_path(item.get("path", "")): bool(item.get("enabled", True))
        for item in ctx.settings.auto_libraries
        if item.get("path")
    }
    updated = [
        {"path": path, "enabled": existing_enabled.get(norm, True), "kind": "file"}
        for norm, path in sorted(disk_by_norm.items(), key=lambda kv: os.path.basename(kv[1]).lower())
    ]
    changed = updated != ctx.settings.auto_libraries
    if changed:
        ctx.settings.auto_libraries = updated
        _save_and_reload(ctx, previous_auto=prev_auto)
    else:
        ctx.reload_libraries()
    return {
        "changed": changed,
        "auto_load_dir": auto_dir,
        "count": len(updated),
        "items": updated,
    }


def handle_library_reload(ctx, args, warnings):
    ctx.reload_libraries()
    return {
        "reloaded": True,
        "word_count": len(ctx.word_manager.word_blocks),
        "active_file_count": len(ctx.word_manager.active_file_paths),
    }


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="library.list",
        summary="列出所有手动与自动加载的词库及其状态",
        handler=handle_library_list,
        params_schema={
            "type": "object",
            "properties": {"type": {"type": "string", "enum": ["all", "manual", "auto"], "default": "all"}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="library.writable_targets",
        summary="列出当前可写入的目标 Markdown 词库文件",
        handler=handle_library_writable_targets,
    ))
    dispatcher.register(CommandSpec(
        op="library.add_file",
        summary="添加单个手动 Markdown 词库文件",
        handler=handle_library_add_file,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}, "enabled": {"type": "boolean", "default": True}}},
    ))
    dispatcher.register(CommandSpec(
        op="library.add_folder",
        summary="添加手动词库文件夹（自动加载其首层 .md 文件）",
        handler=handle_library_add_folder,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}, "enabled": {"type": "boolean", "default": True}}},
    ))
    dispatcher.register(CommandSpec(
        op="library.enable",
        summary="启用指定词库",
        handler=handle_library_enable,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="library.disable",
        summary="禁用指定词库",
        handler=handle_library_disable,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="library.remove",
        summary="从配置中移除手动词库（不删除磁盘文件）",
        handler=handle_library_remove,
        mutating=True,
        params_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="library.scan_auto",
        summary="扫描自动载入词库目录并更新索引",
        handler=handle_library_scan_auto,
        mutating=True,
    ))
    dispatcher.register(CommandSpec(
        op="library.reload",
        summary="重载全部已启用词库并刷新桌面视图",
        handler=handle_library_reload,
    ))
