# -*- coding: utf-8 -*-
"""Word search, CRUD, ranking, and batch handlers."""
import os

from app.protocol import AppError, CommandSpec
from core.config import (
    is_eligible_library_file,
    list_eligible_md_files,
    normalize_library_path,
)
from core.word_source import WordSource


def _writable_targets(ctx):
    targets = []
    seen = set()
    for lib in list(ctx.settings.libraries) + list(ctx.settings.auto_libraries):
        lib_path = lib.get("path")
        lib_kind = lib.get("kind", "file")
        if lib_kind == "folder":
            candidates = list_eligible_md_files(lib_path)
        else:
            candidates = [os.path.abspath(lib_path)] if is_eligible_library_file(lib_path) else []
        for path in candidates:
            norm = normalize_library_path(path)
            if norm in seen:
                continue
            seen.add(norm)
            targets.append({
                "name": os.path.basename(path),
                "directory": os.path.dirname(path),
                "path": path,
            })
    return sorted(targets, key=lambda item: (item["name"].lower(), item["path"].lower()))


def resolve_writable_target(ctx, target_spec=None):
    targets = _writable_targets(ctx)
    if not target_spec:
        default_norm = normalize_library_path(ctx.paths.word_file)
        for item in targets:
            if normalize_library_path(item["path"]) == default_norm:
                return item["path"]
        if len(targets) == 1:
            return targets[0]["path"]
        if os.path.isfile(ctx.paths.word_file) and is_eligible_library_file(ctx.paths.word_file):
            return os.path.abspath(ctx.paths.word_file)
        raise AppError(
            "INVALID_ARGUMENT",
            "未指定目标词库，且无法唯一确定默认可写词库。",
            mutated=False,
            details={"writable_targets": targets},
            hint="请通过 target 指定目标词库的绝对路径或唯一文件名。",
        )

    raw = str(target_spec).strip()
    if os.path.isabs(raw):
        norm = normalize_library_path(raw)
        for item in targets:
            if normalize_library_path(item["path"]) == norm:
                return item["path"]
        raise AppError(
            "NOT_FOUND",
            f"目标词库不在当前已配置的可写词库列表中：{raw}",
            mutated=False,
            details={"writable_targets": targets},
            hint="请先通过 library.add_file 注册词库，或从 library.writable_targets 中选择。",
        )

    matches = [item for item in targets if item["name"].casefold() == raw.casefold()]
    if len(matches) == 1:
        return matches[0]["path"]
    if len(matches) > 1:
        raise AppError(
            "INVALID_ARGUMENT",
            f"存在多个同名可写词库“{raw}”，请改用绝对路径指定。",
            mutated=False,
            details={"matches": matches},
        )
    raise AppError(
        "NOT_FOUND",
        f"未找到可写词库“{raw}”。",
        mutated=False,
        details={"writable_targets": targets},
    )


def format_word_markdown(*, raw=None, parent=None, body=None, exclude_parent=False, shortcut_code=None, aliases=None):
    """Build a valid QuickKV Markdown word block from structured fields or raw text."""
    if raw is not None:
        text = str(raw).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if not text.strip():
            raise AppError("VALIDATION_ERROR", "词条内容不能为空。", mutated=False)
        if not text.startswith("- "):
            text = "- " + text
        lines = text.split("\n")
        if any(line.startswith("- ") for line in lines[1:]):
            raise AppError(
                "VALIDATION_ERROR",
                "单条词条的子内容中不能出现顶层 '- ' 开头行（会被解析为多条词条）。如需列表请缩进两格。",
                mutated=False,
            )
        return text

    parent_text = str(parent or "").strip()
    if not parent_text or "\n" in parent_text or "\r" in parent_text:
        raise AppError("VALIDATION_ERROR", "词条父级标题（parent）必须为非空单行文本。", mutated=False)

    parts = [parent_text]
    if exclude_parent:
        parts.append("``不出现``")
    if shortcut_code is not None and str(shortcut_code).strip():
        code = str(shortcut_code).strip()
        if "``" in code or "\n" in code or "\r" in code:
            raise AppError("VALIDATION_ERROR", "快捷码不能包含换行或双反引号。", mutated=False)
        parts.append(f"``k:{code}``")
    if aliases:
        cleaned = [str(a).strip() for a in aliases if str(a).strip()]
        if any("``" in a or "\n" in a or "\r" in a for a in cleaned):
            raise AppError("VALIDATION_ERROR", "别名不能包含换行或双反引号。", mutated=False)
        if cleaned:
            parts.append(f"``bm:{'、'.join(cleaned)}``")

    header = "- " + " ".join(parts)
    if body is None or body == "":
        return header
    body_text = str(body).replace("\r\n", "\n").replace("\r", "\n")
    body_lines = body_text.split("\n")
    if any(line.startswith("- ") for line in body_lines):
        raise AppError(
            "VALIDATION_ERROR",
            "子内容中不能包含以顶层 '- ' 开头的行，请使用缩进（如 '  - '）。",
            mutated=False,
        )
    return header + "\n" + body_text


def extract_block_body(block):
    lines = block.get("full_content", "").split("\n")
    return "\n".join(lines[1:]) if len(lines) > 1 else ""


def serialize_block(block, *, fields=None, include_full=True):
    item = {
        "entry_id": block.get("entry_id"),
        "parent": block.get("parent", ""),
        "body": extract_block_body(block),
        "exclude_parent": bool(block.get("exclude_parent", False)),
        "shortcut_code": block.get("shortcut_code"),
        "aliases": list(block.get("aliases", [])),
        "is_favorite": bool(block.get("is_favorite", False)),
        "usage_meta": dict(block.get("usage_meta", {"count": 0, "last_used_at": ""})),
        "source_path": block.get("source_path", ""),
        "source_name": os.path.basename(block.get("source_path", "")),
        "block_index": block.get("block_index"),
        "source_revision": block.get("source_revision"),
        "is_clipboard": bool(block.get("is_clipboard", False)),
    }
    if include_full:
        item["full_content"] = block.get("full_content", "")
    if fields:
        allowed = set(fields)
        return {k: v for k, v in item.items() if k in allowed}
    return item


def find_block_by_entry_id(ctx, entry_id):
    target_id = str(entry_id or "").strip()
    if not target_id:
        raise AppError("INVALID_ARGUMENT", "entry_id 不能为空。", mutated=False)
    for block in ctx.word_manager.word_blocks:
        if block.get("entry_id") == target_id:
            return block
    raise AppError("NOT_FOUND", f"未找到 entry_id 为 '{target_id}' 的词条。", mutated=False)


def _get_writable_source(ctx, file_path):
    source = ctx.word_manager.get_source_by_path(file_path)
    if source is None:
        source = WordSource(file_path)
        writer = getattr(ctx.word_manager, "composition_writer", None)
        if writer is not None and normalize_library_path(file_path) == normalize_library_path(ctx.paths.composition_library):
            source.publisher = writer
    return source


def handle_word_search(ctx, args, warnings):
    query = str(args.get("query", ""))
    limit = max(1, min(int(args.get("limit", 50)), 500))
    offset = max(0, int(args.get("offset", 0)))
    multi_word = args.get("multi_word")
    if multi_word is None:
        multi_word = ctx.settings.multi_word_search
    pinyin_search = args.get("pinyin")
    if pinyin_search is None:
        pinyin_search = ctx.settings.pinyin_initial_search
    source_filter = args.get("source")
    fields = args.get("fields")

    if not query:
        # Empty query in QuickKV displays clipboard history only when clipboard memory is enabled;
        # reading clipboard history through CLI is gated separately.
        if ctx.settings.clipboard_memory_enabled:
            ctx.check_permission("clipboard_history_read")
            matches = list(ctx.word_manager.clipboard_history)
        else:
            matches = []
    else:
        candidates = ctx.word_manager.word_blocks
        if source_filter:
            norm_filter = normalize_library_path(source_filter) if os.path.isabs(source_filter) else None
            candidates = [
                b for b in candidates
                if (norm_filter and normalize_library_path(b.get("source_path", "")) == norm_filter)
                or (not norm_filter and os.path.basename(b.get("source_path", "")).casefold() == str(source_filter).casefold())
            ]
        matches = ctx.word_manager.find_matches(
            query,
            bool(multi_word),
            bool(pinyin_search),
            candidates=candidates,
        )

    total = len(matches)
    sliced = matches[offset:offset + limit]
    return {
        "query": query,
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": [serialize_block(b, fields=fields) for b in sliced],
    }


def handle_word_list(ctx, args, warnings):
    limit = max(1, min(int(args.get("limit", 50)), 500))
    offset = max(0, int(args.get("offset", 0)))
    source_filter = args.get("source")
    favorite_only = bool(args.get("favorite", False))
    has_shortcut = bool(args.get("has_shortcut", False))
    has_alias = bool(args.get("has_alias", False))
    fields = args.get("fields")

    blocks = list(ctx.word_manager.word_blocks)
    if source_filter:
        norm_filter = normalize_library_path(source_filter) if os.path.isabs(source_filter) else None
        blocks = [
            b for b in blocks
            if (norm_filter and normalize_library_path(b.get("source_path", "")) == norm_filter)
            or (not norm_filter and os.path.basename(b.get("source_path", "")).casefold() == str(source_filter).casefold())
        ]
    if favorite_only:
        blocks = [b for b in blocks if b.get("is_favorite")]
    if has_shortcut:
        blocks = [b for b in blocks if b.get("shortcut_code")]
    if has_alias:
        blocks = [b for b in blocks if b.get("aliases")]

    total = len(blocks)
    sliced = blocks[offset:offset + limit]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": [serialize_block(b, fields=fields) for b in sliced],
    }


def handle_word_get(ctx, args, warnings):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    return serialize_block(block, fields=args.get("fields"), include_full=True)


def handle_word_add(ctx, args, warnings):
    target_path = resolve_writable_target(ctx, args.get("target"))
    markdown = format_word_markdown(
        raw=args.get("raw"),
        parent=args.get("parent"),
        body=args.get("body"),
        exclude_parent=bool(args.get("exclude_parent", False)),
        shortcut_code=args.get("shortcut_code"),
        aliases=args.get("aliases"),
    )
    if args.get("dry_run"):
        return {
            "dry_run": True,
            "target_path": target_path,
            "preview_markdown": markdown,
            "entry_id": ctx.ranking_state.make_entry_id(target_path, markdown),
        }

    source = _get_writable_source(ctx, target_path)
    if not source.add_entry(markdown):
        raise AppError(
            "STORAGE_ERROR",
            f"向词库写入新词条失败：{target_path}",
            mutated=False,
        )
    ctx.reload_libraries()
    entry_id = ctx.ranking_state.make_entry_id(target_path, markdown)
    created = next((b for b in ctx.word_manager.word_blocks if b.get("entry_id") == entry_id), None)
    return {
        "added": True,
        "target_path": target_path,
        "entry_id": entry_id,
        "item": serialize_block(created) if created else None,
    }


def handle_word_update(ctx, args, warnings):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    expected_revision = args.get("expected_revision")
    current_revision = block.get("source_revision")
    if expected_revision and expected_revision != current_revision:
        raise AppError(
            "REVISION_CONFLICT",
            "词库文件已被修改，expected_revision 与当前版本不一致。",
            retryable=True,
            mutated=False,
            details={"expected_revision": expected_revision, "current_revision": current_revision},
            hint="请重新调用 word.get 获取最新 source_revision 后再更新。",
        )

    if args.get("raw") is not None:
        new_markdown = format_word_markdown(raw=args.get("raw"))
    else:
        new_parent = args["parent"] if "parent" in args and args["parent"] is not None else block.get("parent", "")
        new_body = args["body"] if "body" in args and args["body"] is not None else extract_block_body(block)
        new_exclude = args["exclude_parent"] if "exclude_parent" in args and args["exclude_parent"] is not None else bool(block.get("exclude_parent", False))
        new_shortcut = args["shortcut_code"] if "shortcut_code" in args else block.get("shortcut_code")
        new_aliases = args["aliases"] if "aliases" in args and args["aliases"] is not None else block.get("aliases", [])
        new_markdown = format_word_markdown(
            parent=new_parent,
            body=new_body,
            exclude_parent=new_exclude,
            shortcut_code=new_shortcut,
            aliases=new_aliases,
        )

    if args.get("dry_run"):
        return {
            "dry_run": True,
            "entry_id": block.get("entry_id"),
            "source_path": block.get("source_path"),
            "before_markdown": block.get("full_content"),
            "after_markdown": new_markdown,
            "new_entry_id": ctx.ranking_state.make_entry_id(block.get("source_path"), new_markdown),
        }

    source_path = block.get("source_path")
    source = _get_writable_source(ctx, source_path)
    ok = source.update_entry(
        block["full_content"],
        new_markdown,
        block_index=block.get("block_index"),
        source_revision=expected_revision or current_revision,
    )
    if not ok:
        raise AppError(
            "REVISION_CONFLICT",
            f"更新词条失败，文件可能在写入前发生了变化：{source_path}",
            retryable=True,
            mutated=False,
        )
    ctx.reload_libraries()
    new_entry_id = ctx.ranking_state.make_entry_id(source_path, new_markdown)
    updated = next((b for b in ctx.word_manager.word_blocks if b.get("entry_id") == new_entry_id), None)
    return {
        "updated": True,
        "previous_entry_id": block.get("entry_id"),
        "entry_id": new_entry_id,
        "item": serialize_block(updated) if updated else None,
    }


def handle_word_delete(ctx, args, warnings):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    expected_revision = args.get("expected_revision")
    current_revision = block.get("source_revision")
    if expected_revision and expected_revision != current_revision:
        raise AppError(
            "REVISION_CONFLICT",
            "词库文件已被修改，expected_revision 与当前版本不一致。",
            retryable=True,
            mutated=False,
            details={"expected_revision": expected_revision, "current_revision": current_revision},
        )

    if args.get("dry_run"):
        return {
            "dry_run": True,
            "would_delete": serialize_block(block),
        }

    ctx.require_user_confirmation(
        "word.delete",
        args,
        impact_summary=f"将永久删除词条“{block.get('parent', '')}”（来源：{os.path.basename(block.get('source_path', ''))}）",
        impact_details={"target": serialize_block(block, fields=["entry_id", "parent", "source_path"])},
    )

    source_path = block.get("source_path")
    source = _get_writable_source(ctx, source_path)
    ok = source.delete_entry(
        block["full_content"],
        block_index=block.get("block_index"),
        source_revision=expected_revision or current_revision,
    )
    if not ok:
        raise AppError(
            "REVISION_CONFLICT",
            f"删除词条失败，文件可能在写入前发生了变化：{source_path}",
            retryable=True,
            mutated=False,
        )
    ctx.reload_libraries()
    return {
        "deleted": True,
        "entry_id": block.get("entry_id"),
        "source_path": source_path,
        "parent": block.get("parent"),
    }


def _execute_word_delete_confirmed(ctx, args):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    expected_revision = args.get("expected_revision")
    current_revision = block.get("source_revision")
    if expected_revision and expected_revision != current_revision:
        raise AppError(
            "REVISION_CONFLICT",
            "词库文件已被修改，expected_revision 与当前版本不一致。",
            retryable=True,
            mutated=False,
            details={"expected_revision": expected_revision, "current_revision": current_revision},
        )
    source_path = block.get("source_path")
    source = _get_writable_source(ctx, source_path)
    ok = source.delete_entry(
        block["full_content"],
        block_index=block.get("block_index"),
        source_revision=expected_revision or current_revision,
    )
    if not ok:
        raise AppError(
            "REVISION_CONFLICT",
            f"删除词条失败，文件可能在写入前发生了变化：{source_path}",
            retryable=True,
            mutated=False,
        )
    ctx.reload_libraries()
    return {
        "deleted": True,
        "entry_id": block.get("entry_id"),
        "source_path": source_path,
        "parent": block.get("parent"),
    }


def handle_word_favorite(ctx, args, warnings):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    entry_id = block["entry_id"]
    state = args.get("state", "toggle")
    if state == "on":
        ctx.ranking_state.set_favorite(entry_id, True)
        is_fav = True
    elif state == "off":
        ctx.ranking_state.set_favorite(entry_id, False)
        is_fav = False
    elif state == "toggle":
        is_fav = ctx.ranking_state.toggle_favorite(entry_id)
    else:
        raise AppError("INVALID_ARGUMENT", "state 必须为 on、off 或 toggle。", mutated=False)
    ctx.word_manager.refresh_ranking_metadata()
    if ctx.controller is not None and getattr(ctx.controller, "popup", None) is not None:
        try:
            popup = ctx.controller.popup
            if popup.isVisible():
                popup.update_list(popup.search_box.text())
        except Exception:
            pass
    return {"entry_id": entry_id, "is_favorite": is_fav}


def handle_word_record_use(ctx, args, warnings):
    block = find_block_by_entry_id(ctx, args.get("entry_id"))
    entry_id = block["entry_id"]
    ctx.ranking_state.record_use(entry_id)
    ctx.word_manager.refresh_ranking_metadata()
    return {"entry_id": entry_id, "usage_meta": ctx.ranking_state.get_usage_meta(entry_id)}


def handle_word_batch(ctx, args, warnings):
    operations = args.get("operations")
    if not isinstance(operations, list) or not operations:
        raise AppError("INVALID_ARGUMENT", "operations 必须为非空操作列表。", mutated=False)

    dry_run = bool(args.get("dry_run", False))
    yes = bool(args.get("yes", False))
    delete_targets = []
    for idx, item in enumerate(operations):
        if isinstance(item, dict) and item.get("action") == "delete":
            delete_targets.append({"index": idx, "entry_id": item.get("entry_id")})
    if delete_targets and not dry_run:
        ctx.require_user_confirmation(
            "word.batch",
            args,
            impact_summary=f"批量操作将删除 {len(delete_targets)} 条词条（共 {len(operations)} 项操作）",
            impact_details={"delete_operations": delete_targets, "total_operations": len(operations)},
        )

    results = []
    mutated_any = False
    batch_approved = bool(delete_targets and not dry_run)
    for idx, raw_op in enumerate(operations):
        if not isinstance(raw_op, dict):
            raise AppError(
                "INVALID_ARGUMENT",
                f"第 {idx} 项批处理操作不是合法对象。",
                mutated=mutated_any,
                details={"failed_index": idx, "completed": results},
            )
        action = raw_op.get("action")
        sub_args = dict(raw_op)
        sub_args["dry_run"] = dry_run
        if yes:
            sub_args["yes"] = True
        try:
            if action == "add":
                res = handle_word_add(ctx, sub_args, warnings)
            elif action == "update":
                res = handle_word_update(ctx, sub_args, warnings)
            elif action == "delete":
                if batch_approved:
                    # Batch-level human confirmation already verified and consumed above.
                    res = _execute_word_delete_confirmed(ctx, sub_args)
                else:
                    res = handle_word_delete(ctx, sub_args, warnings)
            elif action == "favorite":
                res = {"dry_run": True, "entry_id": sub_args.get("entry_id"), "state": sub_args.get("state", "toggle")} if dry_run else handle_word_favorite(ctx, sub_args, warnings)
            else:
                raise AppError("INVALID_ARGUMENT", f"不支持的批量操作类型：{action}", mutated=False)
            results.append({"index": idx, "action": action, "ok": True, "result": res})
            if not dry_run:
                mutated_any = True
        except AppError as err:
            raise AppError(
                err.code,
                f"批量操作第 {idx} 项（{action}）失败：{err.message}",
                retryable=err.retryable,
                mutated=True if mutated_any else err.mutated,
                details={
                    "failed_index": idx,
                    "completed_count": len(results),
                    "completed": results,
                    "step_error": err.to_dict(),
                },
                hint=err.hint,
            ) from err

    return {
        "dry_run": dry_run,
        "total": len(results),
        "mutated": mutated_any,
        "results": results,
    }


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="word.search",
        summary="按关键词、拼音首字母、多词包含与别名搜索词条",
        handler=handle_word_search,
        params_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索词，支持中文、拼音首字母、空格分隔多词和别名"},
                "limit": {"type": "integer", "default": 50},
                "offset": {"type": "integer", "default": 0},
                "multi_word": {"type": "boolean"},
                "pinyin": {"type": "boolean"},
                "source": {"type": "string", "description": "按词库文件名或绝对路径筛选"},
                "fields": {"type": "array", "items": {"type": "string"}},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.list",
        summary="分页列出当前已启用词库中的词条",
        handler=handle_word_list,
        params_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 50},
                "offset": {"type": "integer", "default": 0},
                "source": {"type": "string"},
                "favorite": {"type": "boolean"},
                "has_shortcut": {"type": "boolean"},
                "has_alias": {"type": "boolean"},
                "fields": {"type": "array", "items": {"type": "string"}},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.get",
        summary="按 entry_id 获取单条词条完整信息与修订版本",
        handler=handle_word_get,
        params_schema={
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.add",
        summary="向指定词库添加新词条（支持结构化参数或原始 Markdown）",
        handler=handle_word_add,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "目标词库文件名或绝对路径，省略时用默认词库"},
                "parent": {"type": "string"},
                "body": {"type": "string"},
                "exclude_parent": {"type": "boolean"},
                "shortcut_code": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "raw": {"type": "string"},
                "dry_run": {"type": "boolean"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.update",
        summary="更新指定词条，支持 expected_revision 乐观锁防并发覆盖",
        handler=handle_word_update,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "parent": {"type": "string"},
                "body": {"type": "string"},
                "exclude_parent": {"type": "boolean"},
                "shortcut_code": {"type": ["string", "null"]},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "raw": {"type": "string"},
                "expected_revision": {"type": "string"},
                "dry_run": {"type": "boolean"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.delete",
        summary="删除指定词条（破坏性操作，需 --yes 或 --dry-run）",
        handler=handle_word_delete,
        mutating=True,
        destructive=True,
        params_schema={
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "expected_revision": {"type": "string"},
                "dry_run": {"type": "boolean"},
                "yes": {"type": "boolean"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.favorite",
        summary="设置或切换词条收藏状态",
        handler=handle_word_favorite,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "state": {"type": "string", "enum": ["on", "off", "toggle"], "default": "toggle"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.record_use",
        summary="记录词条使用次数与时间",
        handler=handle_word_record_use,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["entry_id"],
            "properties": {"entry_id": {"type": "string"}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="word.batch",
        summary="在锁定的目标资料库上批量执行词条增删改（支持 dry_run 预览）",
        handler=handle_word_batch,
        mutating=True,
        params_schema={
            "type": "object",
            "required": ["operations"],
            "properties": {
                "operations": {"type": "array", "items": {"type": "object"}},
                "dry_run": {"type": "boolean"},
                "yes": {"type": "boolean"},
            },
        },
    ))
