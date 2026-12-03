# -*- coding: utf-8 -*-
"""Continuous association matcher and online draft editor handlers."""
from app.handlers.output import dispatch_tracked_paste, handle_output_copy
from app.handlers.words import serialize_block
from app.protocol import AppError, CommandSpec
from core.continuous_matcher import ContinuousMatcher


def handle_continuous_match(ctx, args, warnings):
    before = str(args.get("before", ""))
    after = str(args.get("after", ""))
    limit = max(1, min(int(args.get("limit", 20)), 200))
    matcher = ContinuousMatcher(ctx.word_manager, ctx.settings)
    fragment, matches = matcher.automatic_match(before, after)
    return {
        "fragment": fragment,
        "total": len(matches),
        "items": [serialize_block(b) for b in matches[:limit]],
    }


def handle_continuous_lookup(ctx, args, warnings):
    query = str(args.get("query", ""))
    limit = max(1, min(int(args.get("limit", 20)), 200))
    matcher = ContinuousMatcher(ctx.word_manager, ctx.settings)
    matches = matcher.lookup(query)
    return {
        "query": query,
        "total": len(matches),
        "items": [serialize_block(b) for b in matches[:limit]],
    }


def _get_continuous_editor(ctx):
    ctx.require_online("continuous.draft")
    popup = getattr(ctx.controller, "popup", None)
    editor_widget = getattr(popup, "continuous_editor", None)
    if editor_widget is None:
        raise AppError("INSTANCE_NOT_RUNNING", "连续联想编辑器未初始化。", mutated=False)
    return editor_widget


def handle_continuous_draft_get(ctx, args, warnings):
    widget = _get_continuous_editor(ctx)
    text = widget.editor.toPlainText()
    cursor = widget.editor.textCursor().position()
    return {"text": text, "cursor": cursor, "length": len(text)}


def handle_continuous_draft_set(ctx, args, warnings):
    if args.get("text") is None:
        raise AppError("INVALID_ARGUMENT", "text 不能为空。", mutated=False)
    widget = _get_continuous_editor(ctx)
    text = str(args["text"])
    widget.editor.setPlainText(text)
    return {"updated": True, "length": len(text)}


def handle_continuous_draft_append(ctx, args, warnings):
    if args.get("text") is None:
        raise AppError("INVALID_ARGUMENT", "text 不能为空。", mutated=False)
    widget = _get_continuous_editor(ctx)
    current = widget.editor.toPlainText()
    updated = current + str(args["text"])
    widget.editor.setPlainText(updated)
    return {"appended": True, "length": len(updated)}


def handle_continuous_draft_clear(ctx, args, warnings):
    widget = _get_continuous_editor(ctx)
    prev_len = len(widget.editor.toPlainText())
    widget.editor.clear()
    return {"cleared": True, "previous_length": prev_len}


def handle_continuous_draft_copy(ctx, args, warnings):
    widget = _get_continuous_editor(ctx)
    text = widget.editor.toPlainText()
    if not text:
        raise AppError("VALIDATION_ERROR", "连续联想草稿为空。", mutated=False)
    return handle_output_copy(ctx, {"text": text, "apply_transcription": True, "record_use": False}, warnings)


def handle_continuous_draft_submit(ctx, args, warnings):
    widget = _get_continuous_editor(ctx)
    text = widget.editor.toPlainText()
    if not text:
        raise AppError("VALIDATION_ERROR", "连续联想草稿为空。", mutated=False)
    paste_args = {
        "text": text,
        "apply_transcription": True,
        "mode": args.get("mode"),
        "target_hwnd": args.get("target_hwnd"),
        "allow_inject": args.get("allow_inject"),
        "grace_ms": args.get("grace_ms"),
        "record_use": False,
    }
    clear_after = bool(args.get("clear_after_submit", False))

    def _clear_if_unchanged():
        if clear_after and widget.editor.toPlainText() == text:
            widget.editor.clear()

    return dispatch_tracked_paste(
        ctx,
        paste_args,
        warnings,
        origin="cli_continuous_submit",
        on_keys_sent=_clear_if_unchanged if clear_after else None,
    )


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="continuous.match",
        summary="模拟连续联想光标前自动匹配（含精确快捷码优先）",
        handler=handle_continuous_match,
        params_schema={"type": "object", "required": ["before"], "properties": {"before": {"type": "string"}, "after": {"type": "string"}, "limit": {"type": "integer", "default": 20}}},
    ))
    dispatcher.register(CommandSpec(
        op="continuous.lookup",
        summary="模拟连续联想主动找词（Ctrl+J）",
        handler=handle_continuous_lookup,
        params_schema={"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 20}}},
    ))
    dispatcher.register(CommandSpec(op="continuous.draft.get", summary="读取运行中桌面端连续联想草稿", handler=handle_continuous_draft_get, online_only=True))
    dispatcher.register(CommandSpec(op="continuous.draft.set", summary="设置连续联想草稿内容", handler=handle_continuous_draft_set, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(op="continuous.draft.append", summary="向连续联想草稿追加文本", handler=handle_continuous_draft_append, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(op="continuous.draft.clear", summary="清空连续联想草稿", handler=handle_continuous_draft_clear, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(op="continuous.draft.copy", summary="复制当前连续联想草稿（含转写）", handler=handle_continuous_draft_copy, online_only=True, mutating=True))
    dispatcher.register(CommandSpec(
        op="continuous.draft.submit",
        summary="将当前连续联想草稿落字到已确认的目标窗口，返回可查询的 operation_id（共用 output.paste_status 反馈，需授权）",
        handler=handle_continuous_draft_submit,
        online_only=True,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["ctrl_v", "ctrl_shift_v", "typing"]},
                "target_hwnd": {"type": "integer"},
                "allow_inject": {"type": "boolean"},
                "clear_after_submit": {"type": "boolean", "default": False},
                "grace_ms": {"type": "integer"},
                "wait": {"type": "boolean", "default": False},
                "wait_timeout_ms": {"type": "integer", "default": 4000},
            },
        },
    ))
