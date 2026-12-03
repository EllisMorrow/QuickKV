# -*- coding: utf-8 -*-
"""Clipboard memory history handlers (reading gated by explicit user authorization)."""
import time

from app.handlers.words import resolve_writable_target, _get_writable_source
from app.protocol import AppError, CommandSpec
from core.clipboard_timestamps import content_key, utf8_size_at_most
from core.config import CLIPBOARD_TEXT_MAX_BYTES


def handle_clipboard_list(ctx, args, warnings):
    limit = max(1, min(int(args.get("limit", 50)), 500))
    ts_store = ctx.get_clipboard_timestamps()
    items = []
    for idx, block in enumerate(ctx.word_manager.clipboard_history[:limit]):
        full_content = block.get("full_content", "")
        key = content_key(full_content)
        items.append({
            "index": idx,
            "content_hash": key[:16],
            "text": full_content[2:] if full_content.startswith("- ") else full_content,
            "first_seen_at": ts_store.timestamps.get(key),
        })
    return {
        "enabled": bool(ctx.settings.clipboard_memory_enabled),
        "max_count": int(ctx.settings.clipboard_memory_count),
        "total": len(ctx.word_manager.clipboard_history),
        "items": items,
    }


def handle_clipboard_add(ctx, args, warnings):
    text = args.get("text")
    if text is None or not str(text):
        raise AppError("INVALID_ARGUMENT", "text 不能为空。", mutated=False)
    text_str = str(text)
    size, exceeded = utf8_size_at_most(text_str, CLIPBOARD_TEXT_MAX_BYTES)
    if exceeded:
        raise AppError(
            "VALIDATION_ERROR",
            f"剪贴板文本超过最大限制（{CLIPBOARD_TEXT_MAX_BYTES} 字节）。",
            mutated=False,
            details={"utf8_bytes": size},
        )
    added = ctx.word_manager.add_to_clipboard_history(text_str)
    ts_store = ctx.get_clipboard_timestamps()
    ts_store.sync([b["full_content"] for b in ctx.word_manager.clipboard_history], time.time())
    if ctx.controller is not None:
        ctx.reload_libraries()
    return {"added": bool(added), "total": len(ctx.word_manager.clipboard_history)}


def handle_clipboard_move_to_library(ctx, args, warnings):
    target_path = resolve_writable_target(ctx, args.get("target"))
    history = ctx.word_manager.clipboard_history
    block = None
    if args.get("index") is not None:
        idx = int(args["index"])
        if not 0 <= idx < len(history):
            raise AppError("NOT_FOUND", f"剪贴板历史索引越界：{idx}", mutated=False)
        block = history[idx]
    elif args.get("content_hash"):
        prefix = str(args["content_hash"])
        block = next((b for b in history if content_key(b["full_content"]).startswith(prefix)), None)
        if block is None:
            raise AppError("NOT_FOUND", f"未找到哈希匹配的剪贴板条目：{prefix}", mutated=False)
    else:
        raise AppError("INVALID_ARGUMENT", "必须提供 index 或 content_hash。", mutated=False)

    dest = _get_writable_source(ctx, target_path)
    if not dest.add_entry(block["full_content"]):
        raise AppError("STORAGE_ERROR", f"写入目标词库失败：{target_path}", mutated=False)
    if args.get("remove_from_history", True) and ctx.word_manager.clipboard_source is not None:
        ctx.word_manager.clipboard_source.delete_entry(block["full_content"])
    ctx.reload_libraries()
    ts_store = ctx.get_clipboard_timestamps()
    ts_store.sync([b["full_content"] for b in ctx.word_manager.clipboard_history], time.time())
    return {
        "moved": True,
        "target_path": target_path,
        "entry_id": ctx.ranking_state.make_entry_id(target_path, block["full_content"]),
    }


def handle_clipboard_clear(ctx, args, warnings):
    count = len(ctx.word_manager.clipboard_history)
    if args.get("dry_run"):
        return {"dry_run": True, "would_clear_count": count}
    ctx.require_user_confirmation(
        "clipboard.clear",
        args,
        impact_summary=f"将清空全部 {count} 条剪贴板历史记录",
        impact_details={"count": count},
    )
    ok = ctx.word_manager.clear_clipboard_history()
    if not ok:
        raise AppError("STORAGE_ERROR", "清空剪贴板历史失败。", mutated="unknown")
    ts_store = ctx.get_clipboard_timestamps()
    ts_store.sync([], time.time())
    if ctx.controller is not None:
        ctx.reload_libraries()
    return {"cleared": True, "cleared_count": count}


def handle_clipboard_config(ctx, args, warnings):
    from app.handlers.settings import _apply_config_patch
    patch = {}
    if "enabled" in args and args["enabled"] is not None:
        patch["clipboard_memory_enabled"] = args["enabled"]
    if "count" in args and args["count"] is not None:
        patch["clipboard_memory_count"] = args["count"]
    if "auto_clear_enabled" in args and args["auto_clear_enabled"] is not None:
        patch["clipboard_auto_clear_enabled"] = args["auto_clear_enabled"]
    if "auto_clear_minutes" in args and args["auto_clear_minutes"] is not None:
        patch["clipboard_auto_clear_minutes"] = args["auto_clear_minutes"]
    if patch:
        _apply_config_patch(ctx, patch)
    return {
        "enabled": bool(ctx.settings.clipboard_memory_enabled),
        "count": int(ctx.settings.clipboard_memory_count),
        "auto_clear_enabled": bool(ctx.settings.clipboard_auto_clear_enabled),
        "auto_clear_minutes": int(ctx.settings.clipboard_auto_clear_minutes),
    }


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="clipboard.list",
        summary="列出剪贴板记忆历史（需用户主动开启 CLI 剪贴板读取授权）",
        handler=handle_clipboard_list,
        requires_permission="clipboard_history_read",
        params_schema={"type": "object", "properties": {"limit": {"type": "integer", "default": 50}}},
    ))
    dispatcher.register(CommandSpec(
        op="clipboard.add",
        summary="手动写入一条剪贴板历史记录",
        handler=handle_clipboard_add,
        mutating=True,
        params_schema={"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="clipboard.move_to_library",
        summary="将剪贴板历史条目转存到正式词库",
        handler=handle_clipboard_move_to_library,
        mutating=True,
        requires_permission="clipboard_history_read",
    ))
    dispatcher.register(CommandSpec(
        op="clipboard.clear",
        summary="清空剪贴板记忆历史（需 --yes）",
        handler=handle_clipboard_clear,
        mutating=True,
        destructive=True,
    ))
    dispatcher.register(CommandSpec(
        op="clipboard.config",
        summary="查看或修改剪贴板记忆与定时清除配置",
        handler=handle_clipboard_config,
        mutating=True,
    ))
