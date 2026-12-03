# -*- coding: utf-8 -*-
"""Per-user registry of running QuickKV desktop instances for CLI discovery.

Each desktop owner publishes a small JSON record keyed by its single-instance
root hash while it owns the lock, and removes it on release. Discovery never
trusts static files blindly: callers validate liveness via IPC or ownership lock.
"""
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from core.runtime_paths import resolve_local_app_data_root


REGISTRY_VERSION = 1


def get_runtime_registry_dir():
    """Resolve the runtime instance registry directory, respecting test isolation."""
    override = os.environ.get("QUICKKV_RUNTIME_DIR")
    if override:
        return Path(override).resolve()
    local_root = resolve_local_app_data_root()
    if local_root and Path(local_root).is_absolute():
        return Path(local_root).resolve() / "QuickKV" / "Runtime"
    return Path.home() / ".quickkv" / "runtime"


def is_process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            # Access denied means the PID exists under a different privilege level.
            return error == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _record_path(server_name, registry_dir=None):
    base = Path(registry_dir) if registry_dir is not None else get_runtime_registry_dir()
    return base / f"{server_name}.json"


def register_running_instance(
    *,
    server_name,
    ownership_name,
    data_root,
    user_data_dir,
    profile_name="",
    profile_kind="",
    program_root="",
    ipc_protocol=1,
    pid=None,
    registry_dir=None,
):
    """Atomically publish the active desktop instance metadata."""
    path = _record_path(server_name, registry_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "version": REGISTRY_VERSION,
        "pid": os.getpid() if pid is None else int(pid),
        "server_name": server_name,
        "ownership_name": ownership_name,
        "data_root": os.path.abspath(os.fspath(data_root)),
        "user_data_dir": os.path.abspath(os.fspath(user_data_dir)),
        "profile_name": str(profile_name or ""),
        "profile_kind": str(profile_kind or ""),
        "program_root": os.path.abspath(os.fspath(program_root)) if program_root else "",
        "ipc_protocol": int(ipc_protocol),
        "started_at": datetime.now().astimezone().isoformat(),
    }
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".inst-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        return path
    except OSError:
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def unregister_running_instance(server_name, *, pid=None, registry_dir=None):
    """Remove the instance record only if it still belongs to the expected PID."""
    path = _record_path(server_name, registry_dir)
    expected_pid = os.getpid() if pid is None else int(pid)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("pid") != expected_pid:
            return False
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        pass
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def list_registered_instances(*, registry_dir=None, prune_dead=False):
    """Return parsed instance records from the runtime directory."""
    base = Path(registry_dir) if registry_dir is not None else get_runtime_registry_dir()
    if not base.is_dir():
        return []
    entries = []
    for candidate in sorted(base.glob("*.json")):
        try:
            record = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        pid = record.get("pid")
        user_data_dir = record.get("user_data_dir")
        data_root = record.get("data_root")
        if not isinstance(pid, int) or not isinstance(user_data_dir, str) or not isinstance(data_root, str):
            continue
        if prune_dead and not is_process_alive(pid):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        entries.append(record)
    return entries
