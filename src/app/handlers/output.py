# -*- coding: utf-8 -*-
"""Template inspection/rendering, transcription rules, and output dispatch handlers."""
import os

from app.handlers.words import find_block_by_entry_id
from app.protocol import AppError, CommandSpec
from core.config import (
    PASTE_MODE_CTRL_SHIFT_V,
    PASTE_MODE_CTRL_V,
    PASTE_MODE_TYPING,
    SUPPORTED_PASTE_MODES,
)
from core.transcription import parse_rules, transcribe


def _extract_output_base_text(ctx, args):
    entry_id = args.get("entry_id")
    raw_text = args.get("text")
    if entry_id is not None and raw_text is not None:
        raise AppError("INVALID_ARGUMENT", "entry_id 与 text 不能同时传入。", mutated=False)
    if entry_id is not None:
        block = find_block_by_entry_id(ctx, entry_id)
        full_content = block.get("full_content", "")
        if block.get("exclude_parent"):
            lines = full_content.split("\n")
            base = "\n".join(lines[1:]) if len(lines) > 1 else ""
        else:
            base = block.get("parent", "")
            lines = full_content.split("\n")
            if len(lines) > 1:
                base = base + "\n" + "\n".join(lines[1:])
        return base, block
    if raw_text is not None:
        return str(raw_text), None
    raise AppError("INVALID_ARGUMENT", "必须提供 entry_id 或 text。", mutated=False)


def _render_text_pipeline(ctx, base_text, *, variables=None, clipboard_text=None, apply_transcription=True):
    prepared = ctx.template_renderer.prepare(base_text)
    provided = dict(variables) if isinstance(variables, dict) else {}
    input_values = {}
    missing = []
    for field in prepared.input_fields:
        if field.label in provided:
            val = str(provided[field.label])
        elif field.key in provided:
            val = str(provided[field.key])
        elif field.default:
            val = field.default
        else:
            missing.append({"key": field.key, "label": field.label, "default": field.default})
            continue
        input_values[field.key] = val

    if missing:
        labels = "、".join(item["label"] for item in missing)
        raise AppError(
            "TEMPLATE_INPUT_REQUIRED",
            f"模板缺少必填输入字段：{labels}",
            mutated=False,
            details={"missing_fields": missing},
            hint="请先调用 template.inspect 查看所需字段，并通过 variables / --var 传入值。",
        )

    clip_val = ""
    if prepared.uses_clipboard:
        if clipboard_text is not None:
            clip_val = str(clipboard_text)
        else:
            import pyperclip
            try:
                clip_val = pyperclip.paste() or ""
            except Exception as exc:
                raise AppError("STORAGE_ERROR", f"读取系统剪贴板失败：{exc}", mutated=False) from exc

    rendered = ctx.template_renderer.render(prepared, input_values=input_values, clipboard_text=clip_val)
    final_text = rendered
    transcribed = False
    if apply_transcription and ctx.settings.transcription_enabled and ctx.settings.transcription_rules:
        final_text = transcribe(rendered, ctx.settings.transcription_rules)
        transcribed = final_text != rendered
    return {
        "rendered": rendered,
        "text": final_text,
        "transcribed": transcribed,
        "uses_clipboard": prepared.uses_clipboard,
        "input_fields": [{"key": f.key, "label": f.label, "default": f.default} for f in prepared.input_fields],
    }


def handle_template_inspect(ctx, args, warnings):
    base_text, block = _extract_output_base_text(ctx, args)
    prepared = ctx.template_renderer.prepare(base_text)
    return {
        "entry_id": block.get("entry_id") if block else None,
        "has_template": ctx.template_renderer.contains_template(base_text),
        "uses_clipboard": prepared.uses_clipboard,
        "input_fields": [
            {"key": f.key, "label": f.label, "default": f.default, "required": not bool(f.default)}
            for f in prepared.input_fields
        ],
    }


def handle_template_render(ctx, args, warnings):
    base_text, block = _extract_output_base_text(ctx, args)
    result = _render_text_pipeline(
        ctx,
        base_text,
        variables=args.get("variables"),
        clipboard_text=args.get("clipboard"),
        apply_transcription=bool(args.get("apply_transcription", False)),
    )
    if block:
        result["entry_id"] = block.get("entry_id")
    return result


def handle_transcribe_get(ctx, args, warnings):
    rules_text = ctx.settings.transcription_rules or ""
    parsed = parse_rules(rules_text) if rules_text.strip() else ()
    return {
        "enabled": bool(ctx.settings.transcription_enabled),
        "rules": rules_text,
        "rule_count": len(parsed),
    }


def handle_transcribe_validate(ctx, args, warnings):
    rules_text = str(args.get("rules", ""))
    parsed = parse_rules(rules_text)
    return {
        "valid": True,
        "rule_count": len(parsed),
        "rules": [{"source": src, "target": dst} for src, dst in parsed],
    }


def handle_transcribe_set(ctx, args, warnings):
    rules_text = ctx.settings.transcription_rules if "rules" not in args or args["rules"] is None else str(args["rules"])
    enabled = ctx.settings.transcription_enabled if "enabled" not in args or args["enabled"] is None else bool(args["enabled"])
    parsed = parse_rules(rules_text) if rules_text.strip() else ()

    prev_rules = ctx.settings.transcription_rules
    prev_enabled = ctx.settings.transcription_enabled
    ctx.settings.transcription_rules = rules_text
    ctx.settings.transcription_enabled = enabled
    if not ctx.settings.save():
        ctx.settings.transcription_rules = prev_rules
        ctx.settings.transcription_enabled = prev_enabled
        raise AppError("STORAGE_ERROR", "保存转写设置失败，已回滚原配置。", mutated=False)
    return {
        "saved": True,
        "enabled": bool(enabled),
        "rule_count": len(parsed),
    }


def handle_transcribe_test(ctx, args, warnings):
    text = str(args.get("text", ""))
    rules_text = args.get("rules")
    if rules_text is None:
        rules_text = ctx.settings.transcription_rules or ""
    result = transcribe(text, str(rules_text))
    return {"input": text, "output": result, "changed": result != text}


def handle_output_preview(ctx, args, warnings):
    base_text, block = _extract_output_base_text(ctx, args)
    result = _render_text_pipeline(
        ctx,
        base_text,
        variables=args.get("variables"),
        clipboard_text=args.get("clipboard"),
        apply_transcription=bool(args.get("apply_transcription", True)),
    )
    if block:
        result["entry_id"] = block.get("entry_id")
    return result


def handle_output_copy(ctx, args, warnings):
    base_text, block = _extract_output_base_text(ctx, args)
    result = _render_text_pipeline(
        ctx,
        base_text,
        variables=args.get("variables"),
        clipboard_text=args.get("clipboard"),
        apply_transcription=bool(args.get("apply_transcription", True)),
    )
    import pyperclip
    if ctx.controller is not None:
        prev_ignore = ctx.controller.ignore_next_clipboard_change
        ctx.controller.ignore_next_clipboard_change = True
        try:
            pyperclip.copy(result["text"])
        except Exception as exc:
            ctx.controller.ignore_next_clipboard_change = prev_ignore
            raise AppError("STORAGE_ERROR", f"写入剪贴板失败：{exc}", mutated=False) from exc
    else:
        try:
            pyperclip.copy(result["text"])
        except Exception as exc:
            raise AppError("STORAGE_ERROR", f"写入剪贴板失败：{exc}", mutated=False) from exc

    if block and args.get("record_use", True):
        ctx.ranking_state.record_use(block.get("entry_id"))
        ctx.word_manager.refresh_ranking_metadata()
    return {
        "copied": True,
        "entry_id": block.get("entry_id") if block else None,
        "text": result["text"],
        "utf8_bytes": len(result["text"].encode("utf-8")),
    }


def _resolve_valid_target_hwnd(controller, requested_hwnd=None):
    """Require an explicit, valid, non-QuickKV target window before injecting text."""
    candidate = int(requested_hwnd or 0)
    if candidate <= 0:
        # Use foreground window only if it is clearly an external non-QuickKV window;
        # otherwise fall back to last_popup_target_hwnd only if still foreground.
        fg = int(controller._get_foreground_hwnd() or 0)
        if fg and not controller._is_quickkv_foreground(fg):
            candidate = fg
        else:
            last_hwnd = int(getattr(controller, "last_popup_target_hwnd", 0) or 0)
            if last_hwnd and not controller._is_quickkv_foreground(last_hwnd) and fg == last_hwnd:
                candidate = last_hwnd

    if candidate <= 0:
        raise AppError(
            "TARGET_WINDOW_UNRESOLVED",
            "无法确认有效的外部目标窗口，已取消落字。",
            mutated=False,
            hint="请先聚焦目标外部应用窗口，或显式传入 --target-hwnd <窗口句柄>。",
        )

    if os.name == "nt":
        is_window = bool(controller.user32.IsWindow(candidate))
        if not is_window:
            raise AppError(
                "TARGET_WINDOW_UNRESOLVED",
                f"指定的目标窗口句柄无效或已关闭：{candidate}",
                mutated=False,
            )
    if controller._is_quickkv_foreground(candidate):
        raise AppError(
            "TARGET_WINDOW_UNRESOLVED",
            "目标窗口指向 QuickKV 自身，不允许向自身落字。",
            mutated=False,
        )
    pid = controller._get_window_process_id(candidate)
    if not pid:
        raise AppError(
            "TARGET_WINDOW_UNRESOLVED",
            f"无法确认目标窗口进程：{candidate}",
            mutated=False,
        )
    return candidate, pid


def dispatch_tracked_paste(ctx, args, warnings, *, origin="cli_output_paste", on_keys_sent=None):
    """Shared tracked paste dispatcher for output.paste and continuous.draft.submit.

    Returns a trackable ``operation_id`` and machine-readable status:
    ``pending`` -> ``keys_sent`` | ``cancelled`` | ``failed`` (never reports
    ``text_written`` without target-application confirmation).
    """
    ctx.require_online(origin)
    mode = args.get("mode") or ctx.settings.paste_mode
    if mode not in SUPPORTED_PASTE_MODES:
        raise AppError("INVALID_ARGUMENT", f"不支持的粘贴方式：{mode}", mutated=False)

    if mode == PASTE_MODE_TYPING:
        ctx.check_permission("key_simulation")
    else:
        ctx.check_permission("paste_injection")

    if not args.get("allow_inject"):
        raise AppError(
            "CONFIRMATION_REQUIRED",
            "落字会向外部窗口发送按键/粘贴事件，需显式传入 --allow-inject 确认。",
            mutated=False,
        )

    controller = ctx.controller
    if getattr(controller, "pending_paste_request", None):
        raise AppError(
            "REQUEST_IN_PROGRESS",
            "当前已有另一项落字操作正在等待或执行中，请稍后重试。",
            retryable=True,
            mutated=False,
        )

    target_hwnd, target_pid = _resolve_valid_target_hwnd(controller, args.get("target_hwnd"))

    base_text, block = _extract_output_base_text(ctx, args)
    result = _render_text_pipeline(
        ctx,
        base_text,
        variables=args.get("variables"),
        clipboard_text=args.get("clipboard"),
        apply_transcription=bool(args.get("apply_transcription", True)),
    )

    import pyperclip
    prev_ignore = controller.ignore_next_clipboard_change
    controller.ignore_next_clipboard_change = True
    try:
        pyperclip.copy(result["text"])
    except Exception as exc:
        controller.ignore_next_clipboard_change = prev_ignore
        raise AppError("STORAGE_ERROR", f"写入落字剪贴板失败：{exc}", mutated=False) from exc

    sequence = controller._verify_paste_clipboard(result["text"])
    if not sequence:
        raise AppError(
            "STORAGE_ERROR",
            "剪贴板内容在落字前校验不一致，已取消落字。",
            mutated=False,
        )

    grace_ms = args.get("grace_ms")
    if grace_ms is not None:
        grace_ms = max(0, min(int(grace_ms), 3000))

    record = ctx.create_paste_operation(
        origin=origin,
        target_hwnd=target_hwnd,
        target_pid=target_pid,
        mode=mode,
        entry_id=block.get("entry_id") if block else None,
        utf8_bytes=len(result["text"].encode("utf-8")),
    )
    op_id = record["operation_id"]
    record_use = bool(args.get("record_use", True))

    def _on_outcome(*, status, reason=None, reason_message=None, clipboard_preserved=None, exit_code=None):
        ctx.finish_paste_operation(
            op_id,
            status=status,
            reason=reason,
            reason_message=reason_message,
            clipboard_preserved=clipboard_preserved,
            exit_code=exit_code,
            target_confirmed=False,
        )
        if status == "keys_sent":
            if block and record_use:
                try:
                    controller.record_entry_usage(block)
                except Exception:
                    pass
            if callable(on_keys_sent):
                try:
                    on_keys_sent()
                except Exception:
                    pass

    saved_mode = controller.settings.paste_mode
    try:
        controller.settings.paste_mode = mode
        scheduled = controller.schedule_paste(
            target_hwnd,
            origin="cli",
            grace_ms=grace_ms,
            clipboard_sequence=sequence,
            on_outcome=_on_outcome,
        )
    finally:
        controller.settings.paste_mode = saved_mode

    if not scheduled:
        record = ctx.finish_paste_operation(
            op_id,
            status="cancelled",
            reason="schedule_rejected",
            reason_message="目标窗口被落字安全守卫拒绝（如桌面壳窗口、进程失效或剪贴板序列号已变更）",
            clipboard_preserved=False,
            target_confirmed=False,
        )

    return {
        "dispatched": bool(scheduled),
        **record,
    }


def handle_output_paste(ctx, args, warnings):
    return dispatch_tracked_paste(ctx, args, warnings, origin="cli_output_paste")


def handle_output_paste_status(ctx, args, warnings):
    ctx.require_online("output.paste_status")
    op_id = args.get("operation_id")
    if not op_id:
        limit = int(args.get("limit", 20))
        items = ctx.list_paste_operations(limit=limit)
        return {"total": len(items), "items": items}
    record = ctx.get_paste_operation(op_id)
    if record is None:
        raise AppError("NOT_FOUND", f"未找到落字操作记录：{op_id}", mutated=False)
    return record


def register(dispatcher):
    dispatcher.register(CommandSpec(
        op="template.inspect",
        summary="检查词条或文本包含的中文模板输入字段和剪贴板依赖",
        handler=handle_template_inspect,
        params_schema={
            "type": "object",
            "properties": {"entry_id": {"type": "string"}, "text": {"type": "string"}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="template.render",
        summary="安全展开中文模板变量，可选应用输出转写规则",
        handler=handle_template_render,
        params_schema={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "text": {"type": "string"},
                "variables": {"type": "object"},
                "clipboard": {"type": "string"},
                "apply_transcription": {"type": "boolean", "default": False},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="transcribe.get",
        summary="读取当前输出转写开关与规则内容",
        handler=handle_transcribe_get,
    ))
    dispatcher.register(CommandSpec(
        op="transcribe.validate",
        summary="校验转写规则语法但不保存",
        handler=handle_transcribe_validate,
        params_schema={"type": "object", "required": ["rules"], "properties": {"rules": {"type": "string"}}},
    ))
    dispatcher.register(CommandSpec(
        op="transcribe.set",
        summary="校验并保存输出转写规则与开关",
        handler=handle_transcribe_set,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {"rules": {"type": "string"}, "enabled": {"type": "boolean"}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="transcribe.test",
        summary="使用当前或指定转写规则预览文本输出",
        handler=handle_transcribe_test,
        params_schema={
            "type": "object",
            "required": ["text"],
            "properties": {"text": {"type": "string"}, "rules": {"type": "string"}},
        },
    ))
    dispatcher.register(CommandSpec(
        op="output.preview",
        summary="完整模拟 QuickKV 真实输出（去隐藏父级 -> 模板渲染 -> 转写）",
        handler=handle_output_preview,
        params_schema={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "text": {"type": "string"},
                "variables": {"type": "object"},
                "clipboard": {"type": "string"},
                "apply_transcription": {"type": "boolean", "default": True},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="output.copy",
        summary="渲染词条或文本并写入系统剪贴板",
        handler=handle_output_copy,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "text": {"type": "string"},
                "variables": {"type": "object"},
                "clipboard": {"type": "string"},
                "apply_transcription": {"type": "boolean", "default": True},
                "record_use": {"type": "boolean", "default": True},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="output.paste",
        summary="通过运行中桌面端向已确认的外部目标窗口落字，返回可查询的 operation_id（需用户主动授权）",
        handler=handle_output_paste,
        online_only=True,
        mutating=True,
        params_schema={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "text": {"type": "string"},
                "variables": {"type": "object"},
                "clipboard": {"type": "string"},
                "apply_transcription": {"type": "boolean", "default": True},
                "mode": {"type": "string", "enum": [PASTE_MODE_CTRL_V, PASTE_MODE_CTRL_SHIFT_V, PASTE_MODE_TYPING]},
                "target_hwnd": {"type": "integer"},
                "allow_inject": {"type": "boolean"},
                "record_use": {"type": "boolean", "default": True},
                "grace_ms": {"type": "integer", "description": "可选：发送前稳定等待毫秒数（0-3000）"},
                "wait": {"type": "boolean", "default": False, "description": "是否等待直到落字进入终态（keys_sent/cancelled/failed）"},
                "wait_timeout_ms": {"type": "integer", "default": 4000, "description": "等待终态最大毫秒数"},
            },
        },
    ))
    dispatcher.register(CommandSpec(
        op="output.paste_status",
        summary="查询指定落字操作 ID（或最近操作列表）的最终结果：pending / keys_sent / cancelled / failed 及具体原因",
        handler=handle_output_paste_status,
        online_only=True,
        params_schema={
            "type": "object",
            "properties": {
                "operation_id": {"type": "string", "description": "落字操作 ID（如 pst-xxxx）；省略则返回最近落字列表"},
                "limit": {"type": "integer", "default": 20},
                "wait": {"type": "boolean", "default": False, "description": "若仍为 pending 是否轮询等待直到进入终态"},
                "wait_timeout_ms": {"type": "integer", "default": 4000},
            },
        },
    ))
