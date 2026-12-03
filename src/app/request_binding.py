# -*- coding: utf-8 -*-
"""Client-side request_id -> original target data_root binding store.

Ensures that retrying a timed-out or uncertain request with the same
``request_id`` ALWAYS locks back to the original profile, even if the desktop
switched to another profile in the meantime.
"""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from core.runtime_registry import get_runtime_registry_dir


MAX_BINDINGS = 128


def _bindings_path(registry_dir=None):
    base = Path(registry_dir) if registry_dir is not None else get_runtime_registry_dir()
    return base / "request_bindings.json"


def _load(path):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save(path, data):
    if len(data) > MAX_BINDINGS:
        ordered = sorted(data.items(), key=lambda kv: float(kv[1].get("updated_at", 0)))
        data = dict(ordered[-MAX_BINDINGS:])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".reqbind-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError:
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def lookup_request_binding(request_id, *, registry_dir=None):
    if not request_id:
        return None
    data = _load(_bindings_path(registry_dir))
    rec = data.get(str(request_id))
    return dict(rec) if isinstance(rec, dict) else None


def save_request_binding(
    request_id,
    *,
    data_root,
    profile_id,
    profile_name,
    op,
    status="sent",
    registry_dir=None,
):
    if not request_id:
        return
    path = _bindings_path(registry_dir)
    data = _load(path)
    data[str(request_id)] = {
        "request_id": str(request_id),
        "data_root": os.path.abspath(os.fspath(data_root)),
        "profile_id": str(profile_id or ""),
        "profile_name": str(profile_name or ""),
        "op": str(op or ""),
        "status": str(status),
        "updated_at": time.time(),
    }
    _save(path, data)
