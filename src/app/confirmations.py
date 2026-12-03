# -*- coding: utf-8 -*-
"""Two-stage user confirmation store separating AI intent from human approval.

High-impact destructive actions (deletes, clipboard clear, backup overwrite
restore, profile migration, external library retain) cannot be authorized by an
AI simply passing ``--yes``. Instead:
1. The dispatcher creates a short-lived pending confirmation bound to the exact
   (data_root, op, args_fingerprint) and returns an impact preview.
2. Only a human user (via the desktop tray UI or a real interactive TTY) can
   approve that confirmation_id. Approval operations are NEVER exposed to MCP
   or ``qkv call``.
3. The caller retries with ``confirmation_id``, which is verified for exact
   match and consumed atomically (single-use).
"""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
import time
from uuid import uuid4

from app.protocol import AppError
from core.data_profiles import path_key


DEFAULT_TTL_SECONDS = 300
MAX_STORED_CONFIRMATIONS = 64


def confirmation_args_fingerprint(op, args):
    cleaned = {
        k: v for k, v in (args or {}).items()
        if k not in ("yes", "dry_run", "confirmation_id")
    }
    encoded = json.dumps({"op": op, "args": cleaned}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ConfirmationStore:
    def __init__(self, file_path):
        self.file_path = Path(file_path)
        self._lock = RLock()

    def _load_all(self):
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        kept = {}
        for cid, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            # Retain recent records; prune expired pending/consumed older than 1 hour.
            expires_at = float(rec.get("expires_at", 0) or 0)
            if rec.get("status") == "pending" and expires_at < now:
                rec = dict(rec, status="expired")
            if now - float(rec.get("created_at", now) or now) <= 3600:
                kept[cid] = rec
        return kept

    def _save_all(self, entries):
        if len(entries) > MAX_STORED_CONFIRMATIONS:
            ordered = sorted(entries.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
            entries = dict(ordered[-MAX_STORED_CONFIRMATIONS:])
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.file_path.parent,
                prefix=".confirm-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(entries, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.file_path)
            temporary = None
        except OSError as exc:
            raise AppError(
                "STORAGE_ERROR",
                f"无法保存高影响操作确认单：{exc}",
                mutated=False,
            ) from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def create_pending(self, *, op, args, data_root, impact_summary, impact_details=None, ttl_seconds=DEFAULT_TTL_SECONDS):
        fingerprint = confirmation_args_fingerprint(op, args)
        norm_root = path_key(data_root)
        now = time.time()
        with self._lock:
            entries = self._load_all()
            for rec in entries.values():
                if (
                    rec.get("status") == "pending"
                    and rec.get("op") == op
                    and rec.get("fingerprint") == fingerprint
                    and rec.get("norm_data_root") == norm_root
                    and float(rec.get("expires_at", 0)) > now + 15
                ):
                    return dict(rec)

            cid = "cfm-" + uuid4().hex[:12]
            record = {
                "confirmation_id": cid,
                "op": op,
                "fingerprint": fingerprint,
                "data_root": os.path.abspath(data_root),
                "norm_data_root": norm_root,
                "impact_summary": str(impact_summary),
                "impact_details": impact_details or {},
                "status": "pending",
                "created_at": now,
                "expires_at": now + max(30, int(ttl_seconds)),
                "approved_by": None,
            }
            entries[cid] = record
            self._save_all(entries)
            return dict(record)

    def list_pending(self):
        now = time.time()
        with self._lock:
            entries = self._load_all()
            return [
                dict(rec)
                for rec in entries.values()
                if rec.get("status") == "pending" and float(rec.get("expires_at", 0)) > now
            ]

    def get(self, confirmation_id):
        with self._lock:
            entries = self._load_all()
            rec = entries.get(str(confirmation_id or "").strip())
            return dict(rec) if rec else None

    def approve_by_user(self, confirmation_id, *, approver="desktop_ui"):
        cid = str(confirmation_id or "").strip()
        if not cid:
            raise AppError("INVALID_ARGUMENT", "confirmation_id 不能为空。", mutated=False)
        now = time.time()
        with self._lock:
            entries = self._load_all()
            rec = entries.get(cid)
            if rec is None:
                raise AppError("NOT_FOUND", f"未找到待确认请求：{cid}", mutated=False)
            if rec.get("status") != "pending" or float(rec.get("expires_at", 0)) <= now:
                raise AppError(
                    "VALIDATION_ERROR",
                    f"确认单 {cid} 已失效或不再处于待确认状态（当前：{rec.get('status')}）。",
                    mutated=False,
                )
            rec["status"] = "approved"
            rec["approved_at"] = now
            rec["approved_by"] = approver
            entries[cid] = rec
            self._save_all(entries)
            return dict(rec)

    def reject_by_user(self, confirmation_id, *, approver="desktop_ui"):
        cid = str(confirmation_id or "").strip()
        with self._lock:
            entries = self._load_all()
            rec = entries.get(cid)
            if rec is None:
                raise AppError("NOT_FOUND", f"未找到待确认请求：{cid}", mutated=False)
            if rec.get("status") == "pending":
                rec["status"] = "rejected"
                rec["rejected_at"] = time.time()
                rec["approved_by"] = approver
                entries[cid] = rec
                self._save_all(entries)
            return dict(rec)

    def consume_if_approved(self, confirmation_id, *, op, args, data_root):
        cid = str(confirmation_id or "").strip()
        if not cid:
            return False
        fingerprint = confirmation_args_fingerprint(op, args)
        norm_root = path_key(data_root)
        now = time.time()
        with self._lock:
            entries = self._load_all()
            rec = entries.get(cid)
            if rec is None:
                raise AppError(
                    "USER_CONFIRMATION_REQUIRED",
                    f"确认单 '{cid}' 不存在或已过期，请先重新预览并获取新的待确认请求。",
                    mutated=False,
                )
            if rec.get("op") != op or rec.get("fingerprint") != fingerprint or rec.get("norm_data_root") != norm_root:
                raise AppError(
                    "POLICY_DENIED",
                    f"确认单 '{cid}' 与当前操作、参数或目标资料库不匹配，已拒绝执行。",
                    mutated=False,
                    details={"confirmation_id": cid, "bound_op": rec.get("op"), "bound_data_root": rec.get("data_root")},
                )
            status = rec.get("status")
            if status == "pending":
                if float(rec.get("expires_at", 0)) <= now:
                    raise AppError(
                        "USER_CONFIRMATION_REQUIRED",
                        f"确认单 '{cid}' 已过期，请重新提交获取新的确认单。",
                        mutated=False,
                    )
                raise AppError(
                    "USER_CONFIRMATION_REQUIRED",
                    f"确认单 '{cid}' 尚未获得用户实际批准，无法执行。",
                    mutated=False,
                    details={
                        "confirmation_id": cid,
                        "status": "pending",
                        "impact_summary": rec.get("impact_summary"),
                        "impact_details": rec.get("impact_details"),
                        "expires_at": rec.get("expires_at"),
                    },
                    hint="请由用户在桌面托盘「AI / CLI 控制权限 → 审核待确认操作」或交互终端执行 qkv confirm approve " + cid,
                )
            if status != "approved":
                raise AppError(
                    "POLICY_DENIED",
                    f"确认单 '{cid}' 不可复用（当前状态：{status}）。",
                    mutated=False,
                )
            if float(rec.get("expires_at", 0)) <= now:
                rec["status"] = "expired"
                entries[cid] = rec
                self._save_all(entries)
                raise AppError(
                    "USER_CONFIRMATION_REQUIRED",
                    f"确认单 '{cid}' 在批准后已超时失效，请重新发起。",
                    mutated=False,
                )
            rec["status"] = "consumed"
            rec["consumed_at"] = now
            entries[cid] = rec
            self._save_all(entries)
            return True
