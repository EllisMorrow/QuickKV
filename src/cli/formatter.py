# -*- coding: utf-8 -*-
"""Output formatting and exit code computation for QuickKV CLI."""
import json
import sys

from app.protocol import exit_code_for_error


def envelope_exit_code(envelope):
    if envelope.get("ok"):
        return 0
    err = envelope.get("error") or {}
    return exit_code_for_error(err.get("code", "INTERNAL_ERROR"))


def format_output(envelope, *, as_json=True, compact=False):
    if as_json:
        if compact:
            return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        return json.dumps(envelope, ensure_ascii=False, indent=2)

    lines = []
    profile = envelope.get("profile") or {}
    prof_label = f"{profile.get('name', '?')} ({profile.get('id', '?')})" if profile else "N/A"
    if envelope.get("ok"):
        lines.append(f"[OK] {envelope.get('command')} | mode={envelope.get('mode')} | profile={prof_label}")
        if envelope.get("idempotent_replay"):
            lines.append("  (idempotent replay)")
        data = envelope.get("data")
        lines.append(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        err = envelope.get("error") or {}
        lines.append(f"[ERROR:{err.get('code')}] {err.get('message')}")
        lines.append(f"  mode={envelope.get('mode')} | profile={prof_label} | mutated={err.get('mutated')}")
        if err.get("hint"):
            lines.append(f"  hint: {err['hint']}")
        if err.get("details"):
            lines.append(json.dumps(err["details"], ensure_ascii=False, indent=2))
    for w in envelope.get("warnings") or ():
        lines.append(f"  [WARN] {w}")
    return "\n".join(lines)


def write_envelope(envelope, *, as_json=True, compact=False, stream=None):
    out = stream if stream is not None else sys.stdout
    out.write(format_output(envelope, as_json=as_json, compact=compact) + "\n")
    out.flush()
    return envelope_exit_code(envelope)
