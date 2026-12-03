# -*- coding: utf-8 -*-
"""Unified protocol, error codes, exit codes, and command schemas."""
from dataclasses import dataclass, field
import hashlib
import os


SCHEMA_VERSION = "1"

ERROR_EXIT_CODES = {
    "INTERNAL_ERROR": 1,
    "STORAGE_ERROR": 1,
    "INVALID_ARGUMENT": 2,
    "VALIDATION_ERROR": 2,
    "TEMPLATE_SYNTAX_ERROR": 2,
    "TRANSCRIPTION_SYNTAX_ERROR": 2,
    "NOT_FOUND": 3,
    "REVISION_CONFLICT": 4,
    "LIBRARY_CONFLICT": 4,
    "INSTANCE_RUNNING_CONFLICT": 4,
    "IPC_TIMEOUT_UNCERTAIN": 4,
    "REQUEST_IN_PROGRESS": 4,
    "REQUEST_OUTCOME_UNKNOWN": 4,
    "REQUEST_RETRY_EXPIRED": 4,
    "IDEMPOTENCY_PERSIST_FAILED": 4,
    "TARGET_PROFILE_MISMATCH": 4,
    "INSTANCE_NOT_RUNNING": 5,
    "INSTANCE_STARTING": 5,
    "LEGACY_INSTANCE_UNSUPPORTED": 5,
    "AMBIGUOUS_RUNNING_INSTANCES": 5,
    "DISCLAIMER_REQUIRED": 5,
    "TEMPLATE_INPUT_REQUIRED": 5,
    "TARGET_WINDOW_UNRESOLVED": 5,
    "CONFIRMATION_REQUIRED": 6,
    "USER_CONFIRMATION_REQUIRED": 6,
    "POLICY_DENIED": 6,
}


def exit_code_for_error(code):
    return ERROR_EXIT_CODES.get(code, 1)


def make_profile_id(data_root):
    normalized = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(data_root))))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


class AppError(Exception):
    """Structured error returned verbatim by CLI and MCP layers."""

    def __init__(
        self,
        code,
        message,
        *,
        retryable=False,
        mutated=False,
        state_uncertain=None,
        details=None,
        hint=None,
    ):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.retryable = bool(retryable)
        self.mutated = mutated  # False | True | "unknown"
        if state_uncertain is None:
            self.state_uncertain = mutated == "unknown"
        else:
            self.state_uncertain = bool(state_uncertain)
        self.details = dict(details) if details else {}
        self.hint = hint

    @property
    def exit_code(self):
        return exit_code_for_error(self.code)

    def to_dict(self):
        payload = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "mutated": self.mutated,
            "state_uncertain": self.state_uncertain,
        }
        if self.details:
            payload["details"] = self.details
        if self.hint:
            payload["hint"] = self.hint
        return payload


@dataclass(frozen=True)
class CommandSpec:
    op: str
    summary: str
    handler: object
    online_only: bool = False
    mutating: bool = False
    destructive: bool = False
    requires_permission: str | None = None
    bypass_cli_disabled: bool = False
    params_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})

    def to_public_dict(self):
        return {
            "op": self.op,
            "summary": self.summary,
            "online_only": self.online_only,
            "mutating": self.mutating,
            "destructive": self.destructive,
            "requires_permission": self.requires_permission,
            "params_schema": self.params_schema,
        }


def build_success_envelope(
    *,
    command,
    mode,
    profile,
    data,
    request_id=None,
    warnings=None,
    idempotent_replay=False,
):
    payload = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "mode": mode,
        "profile": profile,
        "data": data,
        "warnings": list(warnings) if warnings else [],
    }
    if request_id:
        payload["request_id"] = request_id
    if idempotent_replay:
        payload["idempotent_replay"] = True
    return payload


def build_error_envelope(
    *,
    command,
    mode,
    profile,
    error,
    request_id=None,
    warnings=None,
):
    err_dict = error.to_dict() if isinstance(error, AppError) else dict(error)
    payload = {
        "ok": False,
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "mode": mode,
        "profile": profile,
        "error": err_dict,
        "warnings": list(warnings) if warnings else [],
    }
    if request_id:
        payload["request_id"] = request_id
    return payload
