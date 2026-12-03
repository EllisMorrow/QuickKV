# -*- coding: utf-8 -*-
"""Central command dispatcher shared by CLI (online/offline) and MCP."""
import traceback

from app.protocol import (
    AppError,
    CommandSpec,
    build_error_envelope,
    build_success_envelope,
)
from core.composition.store import CompositionStorageError, LibraryConflict
from core.data_profiles import ProfileError
from core.template_renderer import TemplateRenderError
from core.transcription import TranscriptionError


class CommandDispatcher:
    def __init__(self):
        self._commands = {}

    def register(self, spec: CommandSpec):
        if spec.op in self._commands:
            raise ValueError(f"Duplicate command op: {spec.op}")
        self._commands[spec.op] = spec

    def get(self, op):
        return self._commands.get(op)

    def list_specs(self):
        return [self._commands[key] for key in sorted(self._commands.keys())]

    def dispatch(self, ctx, op, args=None, *, request_id=None, expected_data_root=None, is_retry=False):
        args = dict(args) if isinstance(args, dict) else {}
        spec = self._commands.get(op)
        if spec is None:
            return build_error_envelope(
                command=str(op),
                mode=ctx.mode,
                profile=ctx.profile_dict,
                request_id=request_id,
                error=AppError(
                    "INVALID_ARGUMENT",
                    f"未知命令：{op}",
                    mutated=False,
                    hint="请运行 qkv capabilities --json 查看全部可用命令。",
                ),
            )

        warnings = []
        idempotency_active = False
        try:
            ctx.check_expected_data_root(expected_data_root)
            if not spec.bypass_cli_disabled:
                ctx.check_cli_enabled()
            if spec.online_only:
                ctx.require_online(op)
            if spec.requires_permission:
                ctx.check_permission(spec.requires_permission)

            if spec.mutating and request_id:
                replayed = ctx.idempotency.begin(
                    request_id, op, args, data_root=ctx.data_root, is_retry=is_retry
                )
                if replayed is not None:
                    return replayed
                idempotency_active = True

            result = spec.handler(ctx, args, warnings)
            envelope = build_success_envelope(
                command=op,
                mode=ctx.mode,
                profile=ctx.profile_dict,
                data=result,
                request_id=request_id,
                warnings=warnings,
            )
            if idempotency_active:
                try:
                    ctx.idempotency.complete(request_id, op, args, envelope, data_root=ctx.data_root)
                except AppError as persist_err:
                    return build_error_envelope(
                        command=op,
                        mode=ctx.mode,
                        profile=ctx.profile_dict,
                        request_id=request_id,
                        error=persist_err,
                        warnings=warnings,
                    )
            return envelope

        except AppError as err:
            if idempotency_active:
                if err.mutated is False:
                    ctx.idempotency.abort(request_id)
                else:
                    envelope = build_error_envelope(
                        command=op,
                        mode=ctx.mode,
                        profile=ctx.profile_dict,
                        request_id=request_id,
                        error=err,
                        warnings=warnings,
                    )
                    try:
                        ctx.idempotency.complete(request_id, op, args, envelope, data_root=ctx.data_root)
                    except AppError as persist_err:
                        return build_error_envelope(
                            command=op,
                            mode=ctx.mode,
                            profile=ctx.profile_dict,
                            request_id=request_id,
                            error=persist_err,
                            warnings=warnings,
                        )
                    return envelope
            return build_error_envelope(
                command=op,
                mode=ctx.mode,
                profile=ctx.profile_dict,
                request_id=request_id,
                error=err,
                warnings=warnings,
            )

        except LibraryConflict as err:
            mapped = AppError("LIBRARY_CONFLICT", str(err), retryable=True, mutated=False)
        except CompositionStorageError as err:
            mapped = AppError("STORAGE_ERROR", str(err), mutated="unknown")
        except TemplateRenderError as err:
            mapped = AppError("TEMPLATE_SYNTAX_ERROR", str(err), mutated=False)
        except TranscriptionError as err:
            mapped = AppError("TRANSCRIPTION_SYNTAX_ERROR", str(err), mutated=False)
        except ProfileError as err:
            mapped = AppError("VALIDATION_ERROR", str(err), mutated=False)
        except ValueError as err:
            mapped = AppError("VALIDATION_ERROR", str(err), mutated=False)
        except OSError as err:
            mapped = AppError("STORAGE_ERROR", f"文件系统错误：{err}", mutated="unknown")
        except Exception as err:
            mapped = AppError(
                "INTERNAL_ERROR",
                f"内部错误：{err}",
                mutated="unknown",
                details={"exception_type": type(err).__name__, "traceback": traceback.format_exc(limit=4)},
            )

        if idempotency_active:
            if mapped.mutated is False:
                ctx.idempotency.abort(request_id)
            else:
                envelope = build_error_envelope(
                    command=op,
                    mode=ctx.mode,
                    profile=ctx.profile_dict,
                    request_id=request_id,
                    error=mapped,
                    warnings=warnings,
                )
                try:
                    ctx.idempotency.complete(request_id, op, args, envelope, data_root=ctx.data_root)
                except AppError as persist_err:
                    return build_error_envelope(
                        command=op,
                        mode=ctx.mode,
                        profile=ctx.profile_dict,
                        request_id=request_id,
                        error=persist_err,
                        warnings=warnings,
                    )
                return envelope
        return build_error_envelope(
            command=op,
            mode=ctx.mode,
            profile=ctx.profile_dict,
            request_id=request_id,
            error=mapped,
            warnings=warnings,
        )
