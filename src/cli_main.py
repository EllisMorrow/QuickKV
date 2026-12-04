# -*- coding: utf-8 -*-
"""Entry point for QuickKV CLI (qkv.exe and ``python src/cli_main.py``)."""
import os
from pathlib import Path
import sys


def _configure_stdio_utf8():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _ensure_src_on_path():
    if not getattr(sys, "frozen", False):
        src_dir = str(Path(__file__).resolve().parent)
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)


def run_cli(argv=None):
    _configure_stdio_utf8()
    _ensure_src_on_path()

    # Silence core logging onto stderr BEFORE importing any core module so stdout stays pure.
    from core.logging_utils import configure_logging
    configure_logging(enabled=False, stream=sys.stderr)

    from app.protocol import AppError, build_error_envelope
    from cli.client import execute_batch, execute_command
    from cli.formatter import write_envelope
    from cli.parser import (
        _read_jsonl_or_json_requests,
        build_parser,
        hoist_global_flags,
        translate_namespace,
    )

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    as_json_default = not sys.stdout.isatty()
    want_json = ("--json" in raw_argv) or (as_json_default and "--human" not in raw_argv)
    compact = "--compact" in raw_argv

    parser = build_parser()
    try:
        ns = parser.parse_args(hoist_global_flags(raw_argv))
        configure_logging(enabled=bool(ns.verbose), stream=sys.stderr)
        want_json = bool(ns.force_json) or (not ns.force_human and not sys.stdout.isatty())
        compact = bool(ns.compact)
        read_only_arg = True if ns.read_only else None

        if ns._cmd_group == "mcp":
            from mcp.server import run_mcp_stdio_server
            return run_mcp_stdio_server(
                default_mode=ns.default_mode,
                profile_selector=ns.profile,
                data_root=ns.data_root,
                timeout_ms=ns.timeout_ms,
                read_only=read_only_arg,
            )

        if ns._cmd_group == "confirm":
            envelope = _run_human_confirm_command(ns, read_only=read_only_arg)
            return write_envelope(envelope, as_json=want_json, compact=compact)

        if ns._cmd_group == "batch":
            requests = _read_jsonl_or_json_requests(ns.json_ops, ns.file, ns.stdin)
            envelope = execute_batch(
                requests,
                mode=ns.mode,
                profile_selector=ns.profile,
                data_root=ns.data_root,
                timeout_ms=ns.timeout_ms,
                auto_start=ns.auto_start,
                read_only=read_only_arg,
                stop_on_error=bool(ns.stop_on_error),
            )
            return write_envelope(envelope, as_json=want_json, compact=compact)

        op, args = translate_namespace(ns)
        if getattr(ns, "confirmation_id", None):
            args["confirmation_id"] = ns.confirmation_id
        envelope = execute_command(
            op,
            args,
            mode=ns.mode,
            profile_selector=ns.profile,
            data_root=ns.data_root,
            request_id=ns.request_id,
            timeout_ms=ns.timeout_ms,
            auto_start=ns.auto_start,
            read_only=read_only_arg,
        )
    except SystemExit as exc:
        # argparse --help exits cleanly with code 0.
        return int(exc.code) if isinstance(exc.code, int) else 0
    except AppError as err:
        envelope = build_error_envelope(
            command="cli",
            mode="local",
            profile=None,
            error=err,
        )

    return write_envelope(envelope, as_json=want_json, compact=compact)


def _run_human_confirm_command(ns, *, read_only=None):
    """Handle human-only TTY confirmation commands (never exposed to MCP/call)."""
    import os
    from app.confirmations import ConfirmationStore
    from app.protocol import AppError, build_error_envelope, build_success_envelope
    from app.target_resolver import is_env_read_only, resolve_target
    from core.settings import SettingsManager

    target = resolve_target(profile_selector=ns.profile, data_root_override=ns.data_root)
    store = ConfirmationStore(os.path.join(target.user_data_dir, ".cli_confirmations.json"))
    action = getattr(ns, "_cmd_action", None) or getattr(ns, "action", None)

    if action == "list":
        pending = store.list_pending()
        return build_success_envelope(
            command="confirm.list",
            mode="local",
            profile=target.to_profile_dict(),
            data={"total": len(pending), "items": pending},
        )

    if read_only is True or is_env_read_only():
        return build_error_envelope(
            command=f"confirm.{action}",
            mode="local",
            profile=target.to_profile_dict(),
            error=AppError(
                "POLICY_DENIED",
                f"当前处于只读模式（QKV_READ_ONLY=1 / --read-only），已拒绝 confirm.{action}。",
                mutated=False,
                details={"read_only": True, "op": f"confirm.{action}"},
            ),
        )

    settings = SettingsManager(target.paths.config_file, word_file=target.paths.word_file)
    if not getattr(settings, "cli_allow_tty_confirm", False):
        return build_error_envelope(
            command=f"confirm.{action}",
            mode="local",
            profile=target.to_profile_dict(),
            error=AppError(
                "POLICY_DENIED",
                "终端审批默认关闭，默认仅允许在 QuickKV 系统托盘「AI / CLI 控制权限 → 审核待确认的高影响操作…」中审批。",
                mutated=False,
                details={"required_setting": "cli_allow_tty_confirm"},
                hint="如需启用终端审批，请由用户在桌面托盘或 config.ini 的 [CLI] 节中主动开启 allow_tty_confirm = True。",
            ),
        )

    if not (sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty()):
        return build_error_envelope(
            command=f"confirm.{action}",
            mode="local",
            profile=target.to_profile_dict(),
            error=AppError(
                "POLICY_DENIED",
                "高影响操作终端审批需要真实交互式终端（TTY），禁止由无交互脚本或 AI 管道调用。",
                mutated=False,
            ),
        )

    cid = ns.confirmation_id
    rec = store.get(cid)
    if rec is None:
        raise AppError("NOT_FOUND", f"未找到待确认请求：{cid}", mutated=False)

    if action == "reject":
        updated = store.reject_by_user(cid, approver="interactive_tty")
        return build_success_envelope(
            command="confirm.reject",
            mode="local",
            profile=target.to_profile_dict(),
            data={"rejected": True, "record": updated},
        )

    sys.stderr.write(
        f"\n[QuickKV 高影响操作人工确认]\n"
        f"  资料库：{target.name} ({target.data_root})\n"
        f"  操作：{rec.get('op')}\n"
        f"  影响：{rec.get('impact_summary')}\n"
        f"请输入 APPROVE 确认批准（其他输入将取消）："
    )
    sys.stderr.flush()
    answer = sys.stdin.readline().strip()
    if answer != "APPROVE":
        return build_error_envelope(
            command="confirm.approve",
            mode="local",
            profile=target.to_profile_dict(),
            error=AppError("CONFIRMATION_REQUIRED", "用户取消了批准。", mutated=False),
        )
    updated = store.approve_by_user(cid, approver="interactive_tty")
    return build_success_envelope(
        command="confirm.approve",
        mode="local",
        profile=target.to_profile_dict(),
        data={"approved": True, "record": updated},
    )


if __name__ == "__main__":
    sys.exit(run_cli())
