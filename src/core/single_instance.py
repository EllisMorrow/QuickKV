# -*- coding: utf-8 -*-
"""Atomic single-instance ownership plus local activation & JSON IPC for QuickKV.

The ownership and IPC names are derived from the data root, so separate
portable copies do not block one another.  This module deliberately owns no
user data: callers must acquire it before opening configuration or libraries.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import tempfile
import time

from core.runtime_registry import (
    register_running_instance,
    unregister_running_instance,
)

try:
    from PySide6.QtCore import QLockFile
except ImportError:  # Allows isolated tests to inject an ownership fake.
    QLockFile = None

try:
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
except ImportError:  # Allows isolated non-GUI tests to inject IPC fakes.
    QLocalServer = None
    QLocalSocket = None


IPC_PROTOCOL_VERSION = 1
MAX_IPC_MESSAGE_BYTES = 16 * 1024 * 1024


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _ERROR_ALREADY_EXISTS = 183
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_BROKEN_PIPE = 109
    _ERROR_PIPE_BUSY = 231
    _ERROR_MORE_DATA = 234
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    _kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = (
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL
    _kernel32.PeekNamedPipe.argtypes = (
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    )
    _kernel32.PeekNamedPipe.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = (
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    _kernel32.ReadFile.restype = wintypes.BOOL


def compute_instance_names(user_data_dir):
    """Derive deterministic server and ownership names for a user_data_dir."""
    normalized_root = os.path.normcase(os.path.realpath(os.path.abspath(user_data_dir)))
    root_hash = hashlib.sha256(normalized_root.encode("utf-8")).hexdigest()[:20]
    name = f"QuickKV-{root_hash}"
    return name, name


class _WindowsNamedMutex:
    """Hold a session-local named kernel object for this process's lifetime."""

    def __init__(self, name):
        # Local keeps independent interactive sessions isolated.  The default
        # security descriptor comes from the process token and therefore keeps
        # access within the current user's normal named-object boundary.
        self._name = f"Local\\{name}"
        self._handle = None

    def try_acquire(self):
        ctypes.set_last_error(0)
        handle = _kernel32.CreateMutexW(None, False, self._name)
        error = ctypes.get_last_error()
        if not handle:
            return None
        if error == _ERROR_ALREADY_EXISTS:
            _kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self):
        if self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None


class _QtLockFileOwnership:
    """Best-effort non-Windows fallback using Qt's process-aware lock file."""

    def __init__(self, name):
        path = os.path.join(tempfile.gettempdir(), f"{name}.lock")
        self._lock = QLockFile(path)
        self._locked = False

    def try_acquire(self):
        try:
            self._locked = self._lock.tryLock(0)
            return self._locked
        except Exception:
            return None

    def release(self):
        if self._locked:
            self._lock.unlock()
            self._locked = False


def _create_ownership_guard(name):
    if os.name == "nt":
        return _WindowsNamedMutex(name)
    if QLockFile is not None:
        return _QtLockFileOwnership(name)
    return None


def probe_ownership_held(user_data_dir, *, ownership_factory=None):
    """Return True if another process holds ownership, False if free, None if indeterminate."""
    _, ownership_name = compute_instance_names(user_data_dir)
    factory = ownership_factory or _create_ownership_guard
    try:
        guard = factory(ownership_name)
    except Exception:
        return None
    if guard is None:
        return None
    try:
        acquired = guard.try_acquire()
    except Exception:
        acquired = None
    finally:
        try:
            guard.release()
        except Exception:
            pass
    if acquired is True:
        return False
    if acquired is False:
        return True
    return None


@contextmanager
def acquire_exclusive_lock(user_data_dir, *, ownership_factory=None):
    """Acquire the exact cross-process ownership mutex used by the GUI instance.

    Yields ``True`` if acquired, ``False`` if held by another process, or
    ``None`` if ownership could not be determined safely.
    """
    _, ownership_name = compute_instance_names(user_data_dir)
    factory = ownership_factory or _create_ownership_guard
    guard = None
    acquired = None
    try:
        guard = factory(ownership_name)
        if guard is not None:
            acquired = guard.try_acquire()
    except Exception:
        acquired = None
    try:
        yield acquired
    finally:
        if guard is not None:
            try:
                guard.release()
            except Exception:
                pass


@dataclass(frozen=True)
class IpcCallResult:
    OK = "ok"
    NOT_RUNNING = "not_running"
    CONNECT_FAILED = "connect_failed"
    LEGACY_ACTIVATE_ONLY = "legacy_activate_only"
    TIMEOUT_UNCERTAIN = "timeout_uncertain"
    PROTOCOL_ERROR = "protocol_error"

    status: str
    response: dict | None = None
    detail: str = ""
    request_sent: bool = False


def _send_via_windows_pipe(server_name, encoded, timeout_ms):
    pipe_path = f"\\\\.\\pipe\\{server_name}"
    deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
    handle = _INVALID_HANDLE_VALUE
    connect_error = 0

    while True:
        ctypes.set_last_error(0)
        handle = _kernel32.CreateFileW(
            pipe_path,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if handle != _INVALID_HANDLE_VALUE:
            break
        connect_error = ctypes.get_last_error()
        if connect_error == _ERROR_FILE_NOT_FOUND:
            return IpcCallResult(IpcCallResult.NOT_RUNNING, detail="IPC endpoint not found")
        if connect_error == _ERROR_PIPE_BUSY:
            remaining_ms = int(max(1, (deadline - time.monotonic()) * 1000))
            if time.monotonic() >= deadline:
                return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail="IPC pipe busy timeout")
            _kernel32.WaitNamedPipeW(pipe_path, min(remaining_ms, 200))
            continue
        return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail=f"CreateFileW failed: {connect_error}")

    try:
        written = wintypes.DWORD(0)
        total_written = 0
        view = memoryview(encoded)
        while total_written < len(encoded):
            chunk = bytes(view[total_written:])
            ctypes.set_last_error(0)
            ok = _kernel32.WriteFile(
                handle,
                chunk,
                len(chunk),
                ctypes.byref(written),
                None,
            )
            if not ok:
                err = ctypes.get_last_error()
                return IpcCallResult(
                    IpcCallResult.CONNECT_FAILED if total_written == 0 else IpcCallResult.TIMEOUT_UNCERTAIN,
                    detail=f"WriteFile failed: {err}",
                    request_sent=total_written > 0,
                )
            total_written += written.value
        _kernel32.FlushFileBuffers(handle)

        received = bytearray()
        buffer = ctypes.create_string_buffer(65536)
        while True:
            avail = wintypes.DWORD(0)
            ctypes.set_last_error(0)
            peek_ok = _kernel32.PeekNamedPipe(
                handle,
                None,
                0,
                None,
                ctypes.byref(avail),
                None,
            )
            if not peek_ok:
                err = ctypes.get_last_error()
                if err == _ERROR_BROKEN_PIPE:
                    break
                return IpcCallResult(
                    IpcCallResult.TIMEOUT_UNCERTAIN,
                    detail=f"PeekNamedPipe failed: {err}",
                    request_sent=True,
                )
            if avail.value > 0:
                to_read = min(len(buffer), avail.value)
                read_count = wintypes.DWORD(0)
                ctypes.set_last_error(0)
                read_ok = _kernel32.ReadFile(
                    handle,
                    buffer,
                    to_read,
                    ctypes.byref(read_count),
                    None,
                )
                if not read_ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_BROKEN_PIPE:
                        if read_count.value:
                            received.extend(buffer.raw[:read_count.value])
                        break
                    if err != _ERROR_MORE_DATA:
                        return IpcCallResult(
                            IpcCallResult.TIMEOUT_UNCERTAIN,
                            detail=f"ReadFile failed: {err}",
                            request_sent=True,
                        )
                if read_count.value:
                    received.extend(buffer.raw[:read_count.value])
                    if len(received) > MAX_IPC_MESSAGE_BYTES:
                        return IpcCallResult(
                            IpcCallResult.PROTOCOL_ERROR,
                            detail="IPC response exceeded size limit",
                            request_sent=True,
                        )
                    if b"\n" in received:
                        break
            else:
                if time.monotonic() >= deadline:
                    return IpcCallResult(
                        IpcCallResult.TIMEOUT_UNCERTAIN,
                        detail=f"IPC timed out after {timeout_ms}ms after request delivery",
                        request_sent=True,
                    )
                time.sleep(0.005)
    finally:
        _kernel32.CloseHandle(handle)

    return _decode_ipc_response(bytes(received))


def _send_via_qt_socket(server_name, encoded, timeout_ms, socket_factory):
    try:
        socket = socket_factory()
    except Exception as exc:
        return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail=str(exc))

    request_sent = False
    try:
        socket.connectToServer(server_name)
        if not socket.waitForConnected(timeout_ms):
            err_name = str(socket.error()) if hasattr(socket, "error") else ""
            if "ServerNotFound" in err_name or "NotFound" in err_name:
                return IpcCallResult(IpcCallResult.NOT_RUNNING, detail=err_name)
            return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail=err_name or "connect timeout")

        bytes_written = socket.write(encoded)
        if bytes_written != len(encoded):
            return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail="short write")
        if hasattr(socket, "flush"):
            socket.flush()
        if hasattr(socket, "waitForBytesWritten") and not socket.waitForBytesWritten(timeout_ms):
            return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail="write timeout")
        request_sent = True

        received = bytearray()
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
        while True:
            if hasattr(socket, "bytesAvailable") and socket.bytesAvailable():
                chunk = bytes(socket.readAll())
                if chunk:
                    received.extend(chunk)
                    if len(received) > MAX_IPC_MESSAGE_BYTES:
                        return IpcCallResult(
                            IpcCallResult.PROTOCOL_ERROR,
                            detail="IPC response exceeded size limit",
                            request_sent=True,
                        )
                    if b"\n" in received:
                        break
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                if received:
                    break
                return IpcCallResult(
                    IpcCallResult.TIMEOUT_UNCERTAIN,
                    detail=f"IPC timed out after {timeout_ms}ms after request delivery",
                    request_sent=True,
                )
            if hasattr(socket, "waitForReadyRead"):
                ready = socket.waitForReadyRead(min(remaining_ms, 200))
                if not ready:
                    chunk = bytes(socket.readAll())
                    if chunk:
                        received.extend(chunk)
                        if b"\n" in received:
                            break
                    state = socket.state() if hasattr(socket, "state") else None
                    # Disconnected without sending anything -> legacy activate-only server.
                    if state is not None and "Unconnected" in str(state):
                        break
                    if not hasattr(socket, "state"):
                        # Simple fake socket without state(): check whether it closed.
                        if getattr(socket, "disconnected_called", False) or getattr(socket, "closed_by_peer", False):
                            break
            else:
                chunk = bytes(socket.readAll())
                if chunk:
                    received.extend(chunk)
                break
    except Exception as exc:
        return IpcCallResult(
            IpcCallResult.TIMEOUT_UNCERTAIN if request_sent else IpcCallResult.CONNECT_FAILED,
            detail=str(exc),
            request_sent=request_sent,
        )
    finally:
        if hasattr(socket, "disconnectFromServer"):
            try:
                socket.disconnectFromServer()
            except Exception:
                pass

    return _decode_ipc_response(bytes(received))


def _decode_ipc_response(raw_bytes):
    if not raw_bytes:
        return IpcCallResult(
            IpcCallResult.LEGACY_ACTIVATE_ONLY,
            detail="Connected instance closed IPC without replying (legacy activate-only instance)",
            request_sent=True,
        )
    line = raw_bytes.split(b"\n", 1)[0].strip()
    if not line:
        return IpcCallResult(
            IpcCallResult.LEGACY_ACTIVATE_ONLY,
            detail="Connected instance returned an empty reply",
            request_sent=True,
        )
    try:
        parsed = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return IpcCallResult(
            IpcCallResult.PROTOCOL_ERROR,
            detail=f"Invalid JSON IPC response: {exc}",
            request_sent=True,
        )
    if not isinstance(parsed, dict):
        return IpcCallResult(
            IpcCallResult.PROTOCOL_ERROR,
            detail="IPC response must be a JSON object",
            request_sent=True,
        )
    return IpcCallResult(IpcCallResult.OK, response=parsed, request_sent=True)


def send_ipc_command(user_data_dir, payload, *, timeout_ms=5000, socket_factory=None):
    """Send a structured JSON request to the running instance owning ``user_data_dir``."""
    server_name, _ = compute_instance_names(user_data_dir)
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > MAX_IPC_MESSAGE_BYTES:
        return IpcCallResult(IpcCallResult.PROTOCOL_ERROR, detail="IPC request exceeds 16 MiB limit")

    if socket_factory is not None:
        return _send_via_qt_socket(server_name, encoded, timeout_ms, socket_factory)
    if os.name == "nt":
        return _send_via_windows_pipe(server_name, encoded, timeout_ms)
    if QLocalSocket is not None:
        return _send_via_qt_socket(server_name, encoded, timeout_ms, QLocalSocket)
    return IpcCallResult(IpcCallResult.CONNECT_FAILED, detail="No IPC client backend available")


class SingleInstanceManager:
    OWNER = "owner"
    NOTIFIED_OWNER = "notified_owner"
    UNAVAILABLE = "unavailable"

    _REQUEST = b"activate\n"

    def __init__(
        self,
        data_root,
        server_factory=None,
        socket_factory=None,
        ownership_factory=None,
        timeout_ms=500,
        notification_attempts=10,
        notification_retry_ms=50,
        instance_metadata=None,
        registry_dir=None,
    ):
        self._user_data_dir = os.path.abspath(data_root)
        self.server_name, self.ownership_name = compute_instance_names(data_root)
        self._server_factory = server_factory or QLocalServer
        self._socket_factory = socket_factory or QLocalSocket
        self._ownership_factory = ownership_factory or _create_ownership_guard
        self._timeout_ms = timeout_ms
        self._notification_attempts = max(1, notification_attempts)
        self._notification_retry_ms = max(0, notification_retry_ms)
        self._instance_metadata = dict(instance_metadata) if instance_metadata else None
        self._registry_dir = registry_dir
        self._registered = False
        self._ownership = None
        self._server = None
        self._activation_handler = None
        self._command_handler = None
        self._pending_activations = 0
        self._client_sockets = []
        self._client_buffers = {}

    @property
    def owns_instance(self):
        return self._ownership is not None and self._server is not None

    def set_instance_metadata(self, metadata):
        """Update and publish active instance metadata (profile info, data root)."""
        self._instance_metadata = dict(metadata) if metadata else None
        if self.owns_instance and self._instance_metadata is not None:
            self._publish_registry()

    def set_command_handler(self, handler):
        """Register the synchronous main-thread JSON command handler for CLI IPC."""
        self._command_handler = handler

    def acquire(self):
        """Acquire atomic ownership, notify the owner, or fail closed."""
        if self.owns_instance:
            return self.OWNER
        if not self._can_create_ipc_objects():
            return self.UNAVAILABLE

        ownership = self._create_ownership()
        if ownership is None:
            return self.UNAVAILABLE
        try:
            acquired = ownership.try_acquire()
        except Exception:
            acquired = None

        if acquired is not True:
            try:
                ownership.release()
            except Exception:
                pass
            if acquired is False:
                return self._notify_owner_during_startup()
            return self.UNAVAILABLE

        self._ownership = ownership

        # Only the atomic ownership winner may remove a stale endpoint.  The
        # endpoint never participates in deciding who owns the instance.
        self._remove_stale_server()
        if self._listen():
            if self._instance_metadata is not None:
                self._publish_registry()
            return self.OWNER

        self._release_ownership()
        return self.UNAVAILABLE

    def release(self):
        """Close activation IPC, remove registry record, then relinquish ownership."""
        server, self._server = self._server, None
        try:
            if self._registered:
                unregister_running_instance(self.server_name, registry_dir=self._registry_dir)
                self._registered = False
            if server is not None:
                server.close()
        finally:
            self._client_sockets.clear()
            self._client_buffers.clear()
            self._release_ownership()

    def set_activation_handler(self, handler):
        """Bind the UI callback and drain requests received during startup."""
        self._activation_handler = handler
        pending = self._pending_activations
        self._pending_activations = 0
        for _ in range(pending):
            handler()

    def _publish_registry(self):
        meta = self._instance_metadata or {}
        data_root = meta.get("data_root") or os.path.dirname(self._user_data_dir)
        published = register_running_instance(
            server_name=self.server_name,
            ownership_name=self.ownership_name,
            data_root=data_root,
            user_data_dir=self._user_data_dir,
            profile_name=meta.get("profile_name", ""),
            profile_kind=meta.get("profile_kind", ""),
            program_root=meta.get("program_root", ""),
            ipc_protocol=IPC_PROTOCOL_VERSION,
            registry_dir=self._registry_dir,
        )
        self._registered = published is not None

    def _can_create_ipc_objects(self):
        return (
            self._server_factory is not None
            and self._socket_factory is not None
            and self._ownership_factory is not None
        )

    def _create_ownership(self):
        try:
            return self._ownership_factory(self.ownership_name)
        except Exception:
            return None

    def _release_ownership(self):
        ownership, self._ownership = self._ownership, None
        if ownership is not None:
            try:
                ownership.release()
            except Exception:
                pass

    def _listen(self):
        server = None
        try:
            server = self._server_factory()
            self._restrict_to_current_user(server)
            listening = server.listen(self.server_name)
        except Exception:
            listening = False
        if not listening:
            try:
                if server is not None:
                    server.close()
            except Exception:
                pass
            return False

        self._server = server
        try:
            server.newConnection.connect(self._accept_connections)
            self._accept_connections()
            return True
        except Exception:
            self._server = None
            try:
                server.close()
            except Exception:
                pass
            return False

    @staticmethod
    def _restrict_to_current_user(server):
        """Use Qt's user-only permission option when the binding exposes it."""
        options_type = getattr(server, "SocketOption", None)
        user_only = getattr(options_type, "UserAccessOption", None)
        if user_only is None:
            options_type = getattr(QLocalServer, "SocketOption", None)
            user_only = getattr(options_type, "UserAccessOption", None)
        if user_only is not None and hasattr(server, "setSocketOptions"):
            server.setSocketOptions(user_only)

    def _notify_owner_during_startup(self):
        for attempt in range(self._notification_attempts):
            if self._notify_existing_owner():
                return self.NOTIFIED_OWNER
            if attempt + 1 < self._notification_attempts and self._notification_retry_ms:
                time.sleep(self._notification_retry_ms / 1000)
        return self.UNAVAILABLE

    def _notify_existing_owner(self):
        try:
            socket = self._socket_factory()
        except Exception:
            return False
        try:
            socket.connectToServer(self.server_name)
            if not socket.waitForConnected(self._timeout_ms):
                return False
            bytes_written = socket.write(self._REQUEST)
            if bytes_written != len(self._REQUEST):
                return False
            if hasattr(socket, "flush"):
                socket.flush()
            if (
                hasattr(socket, "waitForBytesWritten")
                and not socket.waitForBytesWritten(self._timeout_ms)
            ):
                return False
            return True
        except Exception:
            return False
        finally:
            if hasattr(socket, "disconnectFromServer"):
                socket.disconnectFromServer()

    def _remove_stale_server(self):
        remove = getattr(self._server_factory, "removeServer", None)
        if remove is None:
            remove = getattr(QLocalServer, "removeServer", None)
        if remove is not None:
            try:
                remove(self.server_name)
            except Exception:
                pass

    def _accept_connections(self):
        while self._server is not None and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._client_sockets.append(socket)
            self._client_buffers[socket] = bytearray()
            socket.readyRead.connect(lambda client=socket: self._read_request(client))
            if hasattr(socket, "disconnected"):
                socket.disconnected.connect(lambda client=socket: self._discard_client(client))
            if not hasattr(socket, "bytesAvailable") or socket.bytesAvailable():
                self._read_request(socket)

    def _discard_client(self, socket):
        self._client_buffers.pop(socket, None)
        if socket in self._client_sockets:
            self._client_sockets.remove(socket)
        if hasattr(socket, "deleteLater"):
            socket.deleteLater()

    def _write_json_response(self, socket, payload):
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            socket.write(encoded)
            if hasattr(socket, "flush"):
                socket.flush()
            if hasattr(socket, "waitForBytesWritten"):
                socket.waitForBytesWritten(max(self._timeout_ms, 2000))
        except Exception:
            pass
        finally:
            if hasattr(socket, "disconnectFromServer"):
                socket.disconnectFromServer()

    def _handle_json_request(self, socket, line_bytes):
        try:
            request = json.loads(line_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._write_json_response(socket, {
                "v": IPC_PROTOCOL_VERSION,
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": f"无效的 IPC JSON 请求: {exc}",
                    "retryable": False,
                    "mutated": False,
                },
            })
            return

        if not isinstance(request, dict):
            self._write_json_response(socket, {
                "v": IPC_PROTOCOL_VERSION,
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": "IPC 请求体必须为 JSON 对象",
                    "retryable": False,
                    "mutated": False,
                },
            })
            return

        req_id = request.get("id")
        op = request.get("op")
        if op == "ipc.ping":
            meta = self._instance_metadata or {}
            self._write_json_response(socket, {
                "v": IPC_PROTOCOL_VERSION,
                "id": req_id,
                "ok": True,
                "data": {
                    "pid": os.getpid(),
                    "ready": self._command_handler is not None,
                    "server_name": self.server_name,
                    "data_root": meta.get("data_root") or os.path.dirname(self._user_data_dir),
                    "user_data_dir": self._user_data_dir,
                    "profile_name": meta.get("profile_name", ""),
                    "profile_kind": meta.get("profile_kind", ""),
                    "ipc_protocol": IPC_PROTOCOL_VERSION,
                },
            })
            return

        if self._command_handler is None:
            self._write_json_response(socket, {
                "v": IPC_PROTOCOL_VERSION,
                "id": req_id,
                "ok": False,
                "error": {
                    "code": "INSTANCE_STARTING",
                    "message": "QuickKV 桌面实例正在初始化，请稍后重试。",
                    "retryable": True,
                    "mutated": False,
                },
            })
            return

        try:
            response = self._command_handler(request)
        except Exception as exc:
            response = {
                "v": IPC_PROTOCOL_VERSION,
                "id": req_id,
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"IPC 命令执行异常: {exc}",
                    "retryable": False,
                    "mutated": "unknown",
                },
            }
        if isinstance(response, dict):
            response.setdefault("v", IPC_PROTOCOL_VERSION)
            if req_id is not None:
                response.setdefault("id", req_id)
        self._write_json_response(socket, response)

    def _read_request(self, socket):
        data = bytes(socket.readAll())
        buf = self._client_buffers.setdefault(socket, bytearray())
        if data:
            buf.extend(data)
        if len(buf) > MAX_IPC_MESSAGE_BYTES:
            self._client_buffers.pop(socket, None)
            self._write_json_response(socket, {
                "v": IPC_PROTOCOL_VERSION,
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": "IPC 请求超过最大体积限制",
                    "retryable": False,
                    "mutated": False,
                },
            })
            return

        if not buf:
            return

        # Legacy single-instance activation path (backwards compatible even without trailing newline).
        stripped_lines = bytes(buf).splitlines()
        if not bytes(buf).lstrip().startswith(b"{"):
            if self._REQUEST.strip() in stripped_lines:
                self._client_buffers.pop(socket, None)
                self._activate()
                if hasattr(socket, "disconnectFromServer"):
                    socket.disconnectFromServer()
                return
            if b"\n" in buf:
                self._client_buffers.pop(socket, None)
                if hasattr(socket, "disconnectFromServer"):
                    socket.disconnectFromServer()
            return

        # NDJSON command request path: wait until the full newline-delimited frame arrives.
        newline_pos = buf.find(b"\n")
        if newline_pos == -1:
            return
        line = bytes(buf[:newline_pos])
        self._client_buffers.pop(socket, None)
        self._handle_json_request(socket, line)

    def _activate(self):
        if self._activation_handler is None:
            self._pending_activations += 1
        else:
            self._activation_handler()
