# -*- coding: utf-8 -*-
"""Write-ahead (WAL) durable idempotency ledger with explicit TTL and eviction rules.

Guarantees:
1. Before executing any mutation, an ``in_progress`` intent is atomically
   written and fsynced to disk. If persisting the intent fails, the mutation
   is NEVER executed (``mutated=False``).
2. After execution completes, the ``completed`` response is atomically written
   and fsynced. If persisting ``completed`` fails, the entry transitions to
   ``outcome_unknown`` and an explicit uncertain-state error is returned.
3. Across process crashes or restarts, any ``in_progress`` entry loaded from
   disk is promoted to ``outcome_unknown``. Retrying that ``request_id`` is
   strictly blocked with ``REQUEST_OUTCOME_UNKNOWN``.
4. Explicit retry window (default 24h) and capacity eviction rules:
   - Retrying a ``completed`` request past ``retry_ttl_seconds`` fails closed
     with ``REQUEST_RETRY_EXPIRED`` asking the caller to inspect state first.
   - Eviction prioritizes dropping oldest ``completed`` entries before
     ``outcome_unknown`` entries.
   - Any evicted entry leaves a compact tombstone in ``evicted_unknown_ids``
     or ``evicted_completed_ids`` so retrying an evicted ID (especially an
     evicted ``outcome_unknown`` ID!) is NEVER treated as a fresh request.
   - If a client flags ``is_retry=True`` for an ID absent from the ledger,
     execution is also refused with ``REQUEST_RETRY_EXPIRED``.
"""
from collections import OrderedDict
import copy
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
import time

from app.protocol import AppError


LEDGER_FORMAT_VERSION = 2
DEFAULT_RETRY_TTL_SECONDS = 24 * 3600
MAX_TOMBSTONES = 4096


def compute_args_fingerprint(op, args):
    cleaned = {k: v for k, v in (args or {}).items() if k != "confirmation_id"}
    encoded = json.dumps({"op": op, "args": cleaned}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class IdempotencyLedger:
    """Bounded WAL-backed request deduplication store with TTL & eviction tombstones."""

    def __init__(
        self,
        *,
        max_entries=256,
        retry_ttl_seconds=DEFAULT_RETRY_TTL_SECONDS,
        max_tombstones=MAX_TOMBSTONES,
        file_path=None,
    ):
        self._max_entries = max(1, int(max_entries))
        self._retry_ttl_seconds = max(1, int(retry_ttl_seconds))
        self._max_tombstones = max(16, int(max_tombstones))
        self._file_path = Path(file_path) if file_path is not None else None
        self._lock = RLock()
        self._entries = OrderedDict()
        self._evicted_unknown = OrderedDict()
        self._evicted_completed = OrderedDict()
        self._active_in_process = set()
        if self._file_path is not None:
            self._load()

    def _load(self):
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return

        if isinstance(raw, list):
            items = raw
            ev_unknown = {}
            ev_completed = {}
        elif isinstance(raw, dict):
            items = raw.get("entries", [])
            ev_unknown = raw.get("evicted_unknown_ids", {})
            ev_completed = raw.get("evicted_completed_ids", {})
        else:
            return

        if isinstance(ev_unknown, dict):
            for req_id, meta in list(ev_unknown.items())[-self._max_tombstones:]:
                if isinstance(req_id, str) and isinstance(meta, dict):
                    self._evicted_unknown[req_id] = meta
        if isinstance(ev_completed, dict):
            for req_id, meta in list(ev_completed.items())[-self._max_tombstones:]:
                if isinstance(req_id, str) and isinstance(meta, dict):
                    self._evicted_completed[req_id] = meta

        if isinstance(items, list):
            for item in items[-self._max_entries:]:
                if not isinstance(item, dict):
                    continue
                req_id = item.get("request_id")
                status = item.get("status")
                if not isinstance(req_id, str):
                    continue
                if status == "completed":
                    self._entries[req_id] = item
                elif status in ("in_progress", "outcome_unknown"):
                    # Any in_progress record on disk from a prior process cannot be
                    # proven unexecuted after a crash/restart: treat as outcome_unknown.
                    self._entries[req_id] = dict(item, status="outcome_unknown")

    def _evict_if_needed(self):
        """Enforce max_entries while recording lightweight tombstones for evicted IDs."""
        now = time.time()
        while len(self._entries) > self._max_entries:
            # Prefer evicting the oldest completed entry before any outcome_unknown entry.
            victim_key = next(
                (k for k, v in self._entries.items() if v.get("status") == "completed" and k not in self._active_in_process),
                None,
            )
            if victim_key is None:
                victim_key = next(
                    (k for k in self._entries.keys() if k not in self._active_in_process),
                    None,
                )
            if victim_key is None:
                break
            victim = self._entries.pop(victim_key)
            meta = {
                "op": victim.get("op", ""),
                "data_root": victim.get("data_root", ""),
                "evicted_at": now,
                "original_status": victim.get("status", ""),
            }
            if victim.get("status") in ("in_progress", "outcome_unknown"):
                self._evicted_unknown[victim_key] = meta
                while len(self._evicted_unknown) > self._max_tombstones:
                    self._evicted_unknown.popitem(last=False)
            else:
                self._evicted_completed[victim_key] = meta
                while len(self._evicted_completed) > self._max_tombstones:
                    self._evicted_completed.popitem(last=False)

    def _save_strict(self):
        """Atomically persist entries and eviction tombstones."""
        if self._file_path is None:
            return
        payload = {
            "version": LEDGER_FORMAT_VERSION,
            "retry_ttl_seconds": self._retry_ttl_seconds,
            "entries": list(self._entries.values())[-self._max_entries:],
            "evicted_unknown_ids": dict(self._evicted_unknown),
            "evicted_completed_ids": dict(self._evicted_completed),
        }
        temporary = None
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._file_path.parent,
                prefix=".idemp-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._file_path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def begin(self, request_id, op, args, *, data_root="", is_retry=False, now=None):
        """Persist WAL intent before mutation, or replay/block on existing/evicted/expired IDs."""
        if not request_id:
            return None
        current_time = time.time() if now is None else float(now)
        fingerprint = compute_args_fingerprint(op, args)
        with self._lock:
            existing = self._entries.get(request_id)
            if existing is not None:
                if existing.get("fingerprint") != fingerprint:
                    raise AppError(
                        "INVALID_ARGUMENT",
                        f"request_id '{request_id}' 已被用于不同的命令或参数，拒绝复用。",
                        mutated=False,
                        details={"request_id": request_id, "previous_op": existing.get("op")},
                    )
                status = existing.get("status")
                if status == "in_progress" and request_id in self._active_in_process:
                    raise AppError(
                        "REQUEST_IN_PROGRESS",
                        f"请求 '{request_id}' 正在执行中，请稍后重试查询结果。",
                        retryable=True,
                        mutated="unknown",
                        state_uncertain=True,
                        details={"request_id": request_id},
                    )
                if status in ("in_progress", "outcome_unknown"):
                    raise AppError(
                        "REQUEST_OUTCOME_UNKNOWN",
                        f"请求 '{request_id}' 在上次执行期间发生中断或幂等账本写盘失败，结果未知，已阻止重复执行。",
                        retryable=False,
                        mutated="unknown",
                        state_uncertain=True,
                        details={
                            "request_id": request_id,
                            "op": existing.get("op"),
                            "data_root": existing.get("data_root", ""),
                        },
                        hint="请先查询当前资料库核实原操作是否已生效；如确认未生效，请使用新的 --request-id 重新提交。",
                    )
                if status == "completed":
                    completed_at = float(existing.get("completed_at") or existing.get("started_at") or current_time)
                    if current_time - completed_at > self._retry_ttl_seconds:
                        raise AppError(
                            "REQUEST_RETRY_EXPIRED",
                            f"请求 '{request_id}' 已超过幂等重试有效期（{self._retry_ttl_seconds} 秒），已阻止自动重放或重新执行。",
                            retryable=False,
                            mutated="unknown",
                            state_uncertain=True,
                            details={
                                "request_id": request_id,
                                "completed_at": completed_at,
                                "retry_ttl_seconds": self._retry_ttl_seconds,
                            },
                            hint="请先核查原操作结果；如需再次修改，请使用全新的 --request-id 提交。",
                        )
                    self._entries.move_to_end(request_id)
                    replayed = copy.deepcopy(existing["response"])
                    replayed["idempotent_replay"] = True
                    return replayed

            # Check eviction tombstones so evicted IDs are NEVER treated as fresh requests.
            if request_id in self._evicted_unknown:
                meta = self._evicted_unknown[request_id]
                raise AppError(
                    "REQUEST_OUTCOME_UNKNOWN",
                    f"结果未知的请求 '{request_id}' 已超出账本容量并被淘汰，无法确认原操作是否生效，已阻止重复执行。",
                    retryable=False,
                    mutated="unknown",
                    state_uncertain=True,
                    details={"request_id": request_id, "evicted": True, **meta},
                    hint="请先查询当前资料库核查原操作结果；确认未生效后再使用新的 --request-id 提交。",
                )
            if request_id in self._evicted_completed:
                meta = self._evicted_completed[request_id]
                raise AppError(
                    "REQUEST_RETRY_EXPIRED",
                    f"请求 '{request_id}' 的幂等记录已超出保留上限并被淘汰，已阻止当作新请求重复执行。",
                    retryable=False,
                    mutated="unknown",
                    state_uncertain=True,
                    details={"request_id": request_id, "evicted": True, **meta},
                    hint="请先核查原操作结果；如需继续修改，请使用新的 --request-id 提交。",
                )

            # Client-side retry hint safety net: never treat a known retry as a brand-new write
            # if its server-side ledger record is already gone.
            if is_retry:
                raise AppError(
                    "REQUEST_RETRY_EXPIRED",
                    f"重试请求 '{request_id}' 在目标资料库幂等账本中已无对应记录（可能已过期或被淘汰），已拒绝作为新请求执行。",
                    retryable=False,
                    mutated="unknown",
                    state_uncertain=True,
                    details={"request_id": request_id, "evicted_or_missing": True},
                    hint="请先查询目标资料库核查原操作是否已生效；如确认未生效，请使用新的 --request-id 重新提交。",
                )

            intent = {
                "request_id": request_id,
                "op": op,
                "fingerprint": fingerprint,
                "data_root": os.path.abspath(data_root) if data_root else "",
                "status": "in_progress",
                "started_at": current_time,
            }
            self._entries[request_id] = intent
            self._evict_if_needed()
            try:
                self._save_strict()
            except OSError as exc:
                self._entries.pop(request_id, None)
                raise AppError(
                    "STORAGE_ERROR",
                    f"写入幂等账本意图失败，操作未执行：{exc}",
                    mutated=False,
                    details={"request_id": request_id},
                ) from exc
            self._active_in_process.add(request_id)
            return None

    def complete(self, request_id, op, args, response, *, data_root="", now=None):
        if not request_id:
            return
        current_time = time.time() if now is None else float(now)
        fingerprint = compute_args_fingerprint(op, args)
        with self._lock:
            self._active_in_process.discard(request_id)
            completed_entry = {
                "request_id": request_id,
                "op": op,
                "fingerprint": fingerprint,
                "data_root": os.path.abspath(data_root) if data_root else "",
                "status": "completed",
                "completed_at": current_time,
                "response": copy.deepcopy(response),
            }
            self._entries[request_id] = completed_entry
            self._entries.move_to_end(request_id)
            self._evict_if_needed()
            try:
                self._save_strict()
            except OSError as exc:
                self._entries[request_id] = {
                    "request_id": request_id,
                    "op": op,
                    "fingerprint": fingerprint,
                    "data_root": os.path.abspath(data_root) if data_root else "",
                    "status": "outcome_unknown",
                    "failed_persist_at": current_time,
                }
                raise AppError(
                    "IDEMPOTENCY_PERSIST_FAILED",
                    f"业务操作已完成，但幂等账本终态写盘失败（{exc}）；后续同 ID 重试将被阻止以防重复写入。",
                    retryable=False,
                    mutated="unknown",
                    state_uncertain=True,
                    details={
                        "request_id": request_id,
                        "business_ok": bool(response.get("ok")),
                        "persist_error": str(exc),
                    },
                    hint="请直接查询资料库确认当前状态，不要用相同或新 ID 盲目重放。",
                ) from exc

    def abort(self, request_id):
        """Remove WAL intent ONLY when execution failed with guaranteed mutated=False."""
        if not request_id:
            return
        with self._lock:
            self._active_in_process.discard(request_id)
            existing = self._entries.get(request_id)
            if existing is not None and existing.get("status") == "in_progress":
                self._entries.pop(request_id, None)
                try:
                    self._save_strict()
                except OSError:
                    self._entries[request_id] = dict(existing, status="outcome_unknown")
