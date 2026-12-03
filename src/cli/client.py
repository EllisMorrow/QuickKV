# -*- coding: utf-8 -*-
"""Dual-path (Online IPC / Offline Locked Core) execution client for CLI and MCP."""
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from app.protocol import (
    AppError,
    build_error_envelope,
    build_success_envelope,
)
from app.request_binding import lookup_request_binding, save_request_binding
from app.target_resolver import resolve_target
from core.data_profiles import path_key
from core.single_instance import (
    IPC_PROTOCOL_VERSION,
    IpcCallResult,
    acquire_exclusive_lock,
    probe_ownership_held,
    send_ipc_command,
)
from utils.paths import get_base_path


def _load_offline_runtime(dispatcher=None):
    from app.context import AppContext
    from app.handlers import build_default_dispatcher
    return AppContext, (dispatcher or build_default_dispatcher())


def _find_gui_launch_command():
    """Locate the sibling QuickKV.exe (frozen) or src/main.py (source)."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        gui_exe = exe_dir / "QuickKV.exe"
        if gui_exe.is_file():
            return [str(gui_exe)]
        raise AppError("NOT_FOUND", f"未在同目录找到桌面程序：{gui_exe}", mutated=False)
    main_py = Path(get_base_path()) / "main.py"
    if not main_py.is_file():
        raise AppError("NOT_FOUND", f"未找到桌面入口脚本：{main_py}", mutated=False)
    return [sys.executable, str(main_py)]


def start_desktop_instance(target, *, wait=True, wait_timeout_ms=10000, socket_factory=None):
    """Launch QuickKV desktop targeting ``target`` and optionally wait for IPC readiness."""
    if probe_ownership_held(target.user_data_dir) is True:
        ping = send_ipc_command(
            target.user_data_dir,
            {"v": IPC_PROTOCOL_VERSION, "id": "start-check", "op": "ipc.ping", "args": {}},
            timeout_ms=500,
            socket_factory=socket_factory,
        )
        if ping.status == IpcCallResult.OK:
            return {"started": False, "already_running": True, "instance": ping.response.get("data")}
        if ping.status == IpcCallResult.LEGACY_ACTIVATE_ONLY:
            raise AppError(
                "LEGACY_INSTANCE_UNSUPPORTED",
                "目标资料库已由旧版 QuickKV 运行中（仅支持激活，不支持 CLI IPC）。",
                mutated=False,
            )

    cmd = _find_gui_launch_command()
    env = os.environ.copy()
    if target.resolution_source in ("explicit_data_root", "env_data_root", "explicit_profile"):
        env["QUICKKV_DATA_ROOT"] = target.data_root

    kwargs = {"env": env}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        kwargs["close_fds"] = True
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)

    if not wait:
        return {"started": True, "pid": proc.pid, "ready": False}

    deadline = time.monotonic() + max(0.5, wait_timeout_ms / 1000.0)
    last_data = None
    while time.monotonic() < deadline:
        ping = send_ipc_command(
            target.user_data_dir,
            {"v": IPC_PROTOCOL_VERSION, "id": "start-wait", "op": "ipc.ping", "args": {}},
            timeout_ms=400,
            socket_factory=socket_factory,
        )
        if ping.status == IpcCallResult.OK and isinstance(ping.response, dict) and ping.response.get("ok"):
            last_data = ping.response.get("data") or {}
            if last_data.get("ready"):
                return {"started": True, "pid": last_data.get("pid", proc.pid), "ready": True, "instance": last_data}
        if proc.poll() is not None:
            raise AppError(
                "INSTANCE_NOT_RUNNING",
                f"桌面实例启动后提前退出（退出码 {proc.returncode}），可能是尚未确认启动声明或单实例冲突。",
                mutated=False,
            )
        time.sleep(0.1)

    raise AppError(
        "INSTANCE_STARTING",
        f"桌面实例已启动（PID {proc.pid}），但在 {wait_timeout_ms}ms 内尚未就绪（可能在等待启动声明确认）。",
        retryable=True,
        mutated=False,
        details={"pid": proc.pid, "last_ping": last_data},
    )


def _poll_paste_operation_until_terminal(
    target,
    initial_envelope,
    *,
    wait_timeout_ms=4000,
    timeout_ms=5000,
    socket_factory=None,
    ownership_factory=None,
    registry_dir=None,
):
    """Client-side poll for tracked paste ops so the GUI Qt event loop stays unblocked."""
    if not isinstance(initial_envelope, dict) or not initial_envelope.get("ok"):
        return initial_envelope
    data = initial_envelope.get("data")
    if not isinstance(data, dict):
        return initial_envelope
    op_id = data.get("operation_id")
    if not op_id or data.get("terminal") or data.get("status") != "pending":
        return initial_envelope

    deadline = time.monotonic() + max(0.1, int(wait_timeout_ms) / 1000.0)
    latest = initial_envelope
    while time.monotonic() < deadline:
        time.sleep(0.05)
        poll_env = _send_online_ipc(
            target,
            "output.paste_status",
            {"operation_id": op_id},
            request_id=f"poll-{uuid4().hex[:10]}",
            timeout_ms=min(timeout_ms, 2000),
            socket_factory=socket_factory,
            ownership_factory=ownership_factory,
            registry_dir=registry_dir,
            is_retry=False,
            record_binding=False,
        )
        if not poll_env.get("ok"):
            return latest
        poll_data = poll_env.get("data")
        if isinstance(poll_data, dict):
            merged = dict(latest)
            merged_data = dict(data)
            merged_data.update(poll_data)
            merged["data"] = merged_data
            latest = merged
            if poll_data.get("terminal") or poll_data.get("status") != "pending":
                return latest
    return latest


def _send_online_ipc(
    target,
    op,
    args,
    *,
    request_id,
    timeout_ms,
    socket_factory=None,
    ownership_factory=None,
    registry_dir=None,
    is_retry=False,
    record_binding=True,
):
    if record_binding:
        save_request_binding(
            request_id,
            data_root=target.data_root,
            profile_id=target.profile_id,
            profile_name=target.name,
            op=op,
            status="dispatched",
            registry_dir=registry_dir,
        )
    payload = {
        "v": IPC_PROTOCOL_VERSION,
        "id": request_id,
        "op": op,
        "args": args,
        "expected_data_root": target.data_root,
        "is_retry": bool(is_retry),
    }
    res = send_ipc_command(
        target.user_data_dir,
        payload,
        timeout_ms=timeout_ms,
        socket_factory=socket_factory,
    )
    if res.status == IpcCallResult.OK and isinstance(res.response, dict):
        if record_binding:
            save_request_binding(
                request_id,
                data_root=target.data_root,
                profile_id=target.profile_id,
                profile_name=target.name,
                op=op,
                status="completed",
                registry_dir=registry_dir,
            )
        env = dict(res.response)
        env.setdefault("schema_version", "1")
        env.setdefault("command", op)
        env.setdefault("mode", "ipc")
        env.setdefault("profile", target.to_profile_dict())
        env.setdefault("request_id", request_id)
        if op in ("output.paste", "continuous.draft.submit", "output.paste_status") and args.get("wait"):
            return _poll_paste_operation_until_terminal(
                target,
                env,
                wait_timeout_ms=int(args.get("wait_timeout_ms") or 4000),
                timeout_ms=timeout_ms,
                socket_factory=socket_factory,
                ownership_factory=ownership_factory,
                registry_dir=registry_dir,
            )
        return env

    if res.status == IpcCallResult.TIMEOUT_UNCERTAIN:
        save_request_binding(
            request_id,
            data_root=target.data_root,
            profile_id=target.profile_id,
            profile_name=target.name,
            op=op,
            status="timeout_uncertain",
            registry_dir=registry_dir,
        )
        return build_error_envelope(
            command=op,
            mode="ipc",
            profile=target.to_profile_dict(),
            request_id=request_id,
            error=AppError(
                "IPC_TIMEOUT_UNCERTAIN",
                f"等待桌面实例响应超时（{timeout_ms}ms），请求已送达，桌面端可能已完成写入。",
                retryable=True,
                mutated="unknown",
                state_uncertain=True,
                details={
                    "request_id": request_id,
                    "locked_data_root": target.data_root,
                    "locked_profile_id": target.profile_id,
                    "transport_detail": res.detail,
                    "fallback_offline_blocked": True,
                },
                hint=f"请勿改走离线重复写入；携带相同 --request-id {request_id} 重试时将自动锁定回原资料库（{target.name}），即使桌面已切换资料库也不会错写到新库。",
            ),
        )

    if res.status == IpcCallResult.LEGACY_ACTIVATE_ONLY:
        return build_error_envelope(
            command=op,
            mode="ipc",
            profile=target.to_profile_dict(),
            request_id=request_id,
            error=AppError(
                "LEGACY_INSTANCE_UNSUPPORTED",
                "目标资料库正由旧版 QuickKV 运行（仅支持激活，不支持 CLI IPC），已拒绝绕过锁直接写盘。",
                mutated=False,
                details={"transport_detail": res.detail},
                hint="请升级或退出旧版 QuickKV 桌面端后再重试。",
            ),
        )

    if res.status == IpcCallResult.PROTOCOL_ERROR:
        return build_error_envelope(
            command=op,
            mode="ipc",
            profile=target.to_profile_dict(),
            request_id=request_id,
            error=AppError(
                "INTERNAL_ERROR",
                f"IPC 协议解析错误：{res.detail}",
                mutated="unknown" if res.request_sent else False,
                state_uncertain=res.request_sent,
                details={"request_id": request_id},
            ),
        )

    # NOT_RUNNING or CONNECT_FAILED
    held = probe_ownership_held(target.user_data_dir, ownership_factory=ownership_factory)
    if held is True:
        return build_error_envelope(
            command=op,
            mode="ipc",
            profile=target.to_profile_dict(),
            request_id=request_id,
            error=AppError(
                "INSTANCE_STARTING",
                "目标资料库已被 QuickKV 进程占用，但 IPC 通道尚未就绪或正在退出。",
                retryable=True,
                mutated=False,
                details={"transport_detail": res.detail},
                hint="请稍后重试；若为旧版桌面端请先升级或退出。",
            ),
        )

    return build_error_envelope(
        command=op,
        mode="ipc",
        profile=target.to_profile_dict(),
        request_id=request_id,
        error=AppError(
            "INSTANCE_NOT_RUNNING",
            "目标资料库当前没有运行中的 QuickKV 桌面实例。",
            mutated=False,
            hint="可改用 --mode auto 离线执行，或先运行 qkv app start 启动桌面端。",
        ),
    )


def execute_command(
    op,
    args=None,
    *,
    mode="auto",
    profile_selector=None,
    data_root=None,
    request_id=None,
    timeout_ms=5000,
    auto_start=False,
    local_root=None,
    program_root=None,
    registry_dir=None,
    socket_factory=None,
    ownership_factory=None,
    dispatcher=None,
):
    """Execute any QuickKV operation with strict target locking and dual-path safety."""
    args = dict(args) if isinstance(args, dict) else {}
    explicit_req_id = str(request_id).strip() if request_id else ""
    req_id = explicit_req_id or uuid4().hex
    if mode not in ("auto", "ipc", "offline"):
        return build_error_envelope(
            command=str(op),
            mode=str(mode),
            profile=None,
            request_id=req_id,
            error=AppError("INVALID_ARGUMENT", f"不支持的运行模式：{mode}（仅支持 auto/ipc/offline）", mutated=False),
        )

    # Keep isolated QUICKKV_DATA_ROOT runs completely out of real %LOCALAPPDATA%\QuickKV\Runtime
    effective_registry_dir = registry_dir
    if effective_registry_dir is None and os.environ.get("QUICKKV_RUNTIME_DIR") is None:
        isolated_root = data_root if data_root is not None else os.environ.get("QUICKKV_DATA_ROOT")
        if isolated_root is not None:
            effective_registry_dir = os.path.join(os.path.abspath(isolated_root), "用户数据")

    # If the caller is retrying an existing request_id, pin it back to the
    # original target data_root so a desktop profile switch can NEVER redirect
    # a retry into a different profile.
    prior_binding = lookup_request_binding(explicit_req_id, registry_dir=effective_registry_dir) if explicit_req_id else None
    is_retry = prior_binding is not None
    effective_data_root = data_root
    effective_profile_selector = profile_selector
    bound_root = prior_binding.get("data_root") if prior_binding else None
    if bound_root:
        if data_root is not None and path_key(data_root) != path_key(bound_root):
            return build_error_envelope(
                command=str(op),
                mode=mode,
                profile=None,
                request_id=req_id,
                error=AppError(
                    "TARGET_PROFILE_MISMATCH",
                    f"重试请求 '{req_id}' 已锁定到原资料库（{bound_root}），不允许改投到其他资料库（{data_root}）。",
                    mutated=False,
                    details={"request_id": req_id, "locked_data_root": bound_root, "requested_data_root": data_root},
                ),
            )
        if profile_selector is None and data_root is None:
            effective_data_root = bound_root

    try:
        target = resolve_target(
            profile_selector=effective_profile_selector,
            data_root_override=effective_data_root,
            local_root=local_root,
            program_root=program_root,
            registry_dir=registry_dir,
            socket_factory=socket_factory,
            ownership_factory=ownership_factory,
        )
        if bound_root and path_key(target.data_root) != path_key(bound_root):
            raise AppError(
                "TARGET_PROFILE_MISMATCH",
                f"重试请求 '{req_id}' 已锁定到原资料库（{bound_root}），不能改投到当前资料库（{target.data_root}）。",
                mutated=False,
                details={"request_id": req_id, "locked_data_root": bound_root, "resolved_data_root": target.data_root},
            )
    except AppError as err:
        return build_error_envelope(
            command=str(op),
            mode=mode,
            profile=None,
            request_id=req_id,
            error=err,
        )

    if bound_root and data_root is None and profile_selector is None:
        from dataclasses import replace as _dc_replace
        target = _dc_replace(
            target,
            name=prior_binding.get("profile_name") or target.name,
            resolution_source="request_id_locked",
        )

    # Local lifecycle command handled directly by client.
    if op == "app.start":
        try:
            data = start_desktop_instance(
                target,
                wait=bool(args.get("wait", True)),
                wait_timeout_ms=int(args.get("wait_timeout_ms", max(timeout_ms, 10000))),
                socket_factory=socket_factory,
            )
            return build_success_envelope(
                command=op,
                mode="local",
                profile=target.to_profile_dict(),
                request_id=req_id,
                data=data,
            )
        except AppError as err:
            return build_error_envelope(
                command=op,
                mode="local",
                profile=target.to_profile_dict(),
                request_id=req_id,
                error=err,
            )

    # 1. Explicit IPC mode (fast path: skips loading pypinyin/word_manager/SQLite locally)
    if mode == "ipc":
        if auto_start and probe_ownership_held(target.user_data_dir, ownership_factory=ownership_factory) is False:
            try:
                start_desktop_instance(target, wait=True, wait_timeout_ms=max(timeout_ms, 10000), socket_factory=socket_factory)
            except AppError as err:
                return build_error_envelope(command=op, mode="ipc", profile=target.to_profile_dict(), request_id=req_id, error=err)
        return _send_online_ipc(
            target, op, args, request_id=req_id, timeout_ms=timeout_ms,
            socket_factory=socket_factory, ownership_factory=ownership_factory,
            registry_dir=effective_registry_dir, is_retry=is_retry,
        )

    # 2. Auto mode fast path when a live desktop instance is already discovered
    if mode == "auto" and target.live_instance is not None:
        return _send_online_ipc(
            target, op, args, request_id=req_id, timeout_ms=timeout_ms,
            socket_factory=socket_factory, ownership_factory=ownership_factory,
            registry_dir=effective_registry_dir, is_retry=is_retry,
        )

    # 3. Explicit offline mode (must acquire the exact same ownership lock as GUI)
    if mode == "offline":
        with acquire_exclusive_lock(target.user_data_dir, ownership_factory=ownership_factory) as acquired:
            if acquired is False:
                return build_error_envelope(
                    command=op,
                    mode="offline",
                    profile=target.to_profile_dict(),
                    request_id=req_id,
                    error=AppError(
                        "INSTANCE_RUNNING_CONFLICT",
                        "目标资料库正由运行中的 QuickKV 桌面端占有，offline 模式已拒绝直接读写磁盘。",
                        mutated=False,
                        hint="请改用 --mode auto 或 --mode ipc 通过桌面端安全执行。",
                    ),
                )
            if acquired is not True:
                return build_error_envelope(
                    command=op,
                    mode="offline",
                    profile=target.to_profile_dict(),
                    request_id=req_id,
                    error=AppError("STORAGE_ERROR", "无法安全获取目标资料库独占锁，操作已中止。", mutated=False),
                )
            AppContext, disp = _load_offline_runtime(dispatcher)
            save_request_binding(
                req_id,
                data_root=target.data_root,
                profile_id=target.profile_id,
                profile_name=target.name,
                op=op,
                status="offline_dispatched",
                registry_dir=effective_registry_dir,
            )
            ctx = AppContext.create_offline(target)
            result_env = disp.dispatch(
                ctx, op, args, request_id=req_id, expected_data_root=target.data_root, is_retry=is_retry
            )
            if target.resolution_source == "request_id_locked" and isinstance(result_env.get("profile"), dict):
                result_env["profile"] = dict(result_env["profile"], resolution="request_id_locked")
            return result_env

    # 4. Auto mode when no live instance was pre-discovered: acquire lock before offline execution
    need_auto_start = False
    with acquire_exclusive_lock(target.user_data_dir, ownership_factory=ownership_factory) as acquired:
        if acquired is True:
            AppContext, disp = _load_offline_runtime(dispatcher)
            spec = disp.get(op)
            if spec is not None and spec.online_only and auto_start:
                need_auto_start = True
            else:
                save_request_binding(
                    req_id,
                    data_root=target.data_root,
                    profile_id=target.profile_id,
                    profile_name=target.name,
                    op=op,
                    status="offline_dispatched",
                    registry_dir=effective_registry_dir,
                )
                ctx = AppContext.create_offline(target)
                result_env = disp.dispatch(
                    ctx, op, args, request_id=req_id, expected_data_root=target.data_root, is_retry=is_retry
                )
                if target.resolution_source == "request_id_locked" and isinstance(result_env.get("profile"), dict):
                    result_env["profile"] = dict(result_env["profile"], resolution="request_id_locked")
                return result_env
        elif acquired is None:
            return build_error_envelope(
                command=op,
                mode="auto",
                profile=target.to_profile_dict(),
                request_id=req_id,
                error=AppError("STORAGE_ERROR", "无法安全探测目标资料库锁状态，操作已中止。", mutated=False),
            )

    if need_auto_start and probe_ownership_held(target.user_data_dir, ownership_factory=ownership_factory) is False:
        try:
            start_desktop_instance(target, wait=True, wait_timeout_ms=max(timeout_ms, 10000), socket_factory=socket_factory)
        except AppError as err:
            return build_error_envelope(command=op, mode="ipc", profile=target.to_profile_dict(), request_id=req_id, error=err)

    return _send_online_ipc(
        target, op, args, request_id=req_id, timeout_ms=timeout_ms,
        socket_factory=socket_factory, ownership_factory=ownership_factory,
        registry_dir=effective_registry_dir, is_retry=is_retry,
    )
