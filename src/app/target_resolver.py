# -*- coding: utf-8 -*-
"""Target profile discovery and locking for CLI and MCP requests.

Policy:
1. Explicit ``--data-root`` or ``QUICKKV_DATA_ROOT`` always wins.
2. Explicit ``--profile`` matches by path or unique profile name.
3. Otherwise follow the single live desktop instance if exactly one is running.
4. If multiple live desktop instances run against different profiles, fail with
   ``AMBIGUOUS_RUNNING_INSTANCES`` and list them so the caller specifies one.
5. If no desktop instance is running, resolve the default profile this
   installation would open on next startup.
"""
from dataclasses import dataclass
import os
from pathlib import Path

from app.protocol import AppError, make_profile_id
from core.data_profiles import DataProfiles, Profile, ProfileError, path_key
from core.runtime_paths import RuntimePaths, resolve_local_app_data_root
from core.runtime_registry import is_process_alive, list_registered_instances
from core.single_instance import (
    IpcCallResult,
    probe_ownership_held,
    send_ipc_command,
)
from utils.paths import get_base_path


@dataclass(frozen=True)
class LiveInstanceInfo:
    pid: int
    data_root: str
    user_data_dir: str
    profile_name: str
    profile_kind: str
    server_name: str
    ready: bool
    legacy: bool = False

    def to_dict(self):
        return {
            "pid": self.pid,
            "profile_id": make_profile_id(self.data_root),
            "profile_name": self.profile_name,
            "profile_kind": self.profile_kind,
            "data_root": self.data_root,
            "ready": self.ready,
            "legacy": self.legacy,
        }


@dataclass(frozen=True)
class ResolvedTarget:
    profile_id: str
    name: str
    kind: str
    data_root: str
    user_data_dir: str
    paths: RuntimePaths
    profile: Profile
    profile_manager: DataProfiles | None
    live_instance: LiveInstanceInfo | None = None
    resolution_source: str = "default"

    def to_profile_dict(self):
        return {
            "id": self.profile_id,
            "name": self.name,
            "kind": self.kind,
            "root": self.data_root,
            "resolution": self.resolution_source,
        }


def build_profile_manager(*, local_root=None, program_root=None):
    local = local_root if local_root is not None else resolve_local_app_data_root()
    if not local or not Path(local).is_absolute():
        return None
    prog = program_root if program_root is not None else get_base_path()
    isolated = os.environ.get("QUICKKV_PROFILE_BASE") is not None or local_root is not None
    return DataProfiles(local, prog, isolated=isolated)


def _probe_single_instance(user_data_dir, fallback_record=None, *, timeout_ms=400, socket_factory=None, ownership_factory=None):
    res = send_ipc_command(
        user_data_dir,
        {"v": 1, "id": "probe", "op": "ipc.ping", "args": {}},
        timeout_ms=timeout_ms,
        socket_factory=socket_factory,
    )
    if res.status == IpcCallResult.OK and isinstance(res.response, dict) and res.response.get("ok"):
        data = res.response.get("data") or {}
        data_root = os.path.abspath(data.get("data_root") or os.path.dirname(user_data_dir))
        return LiveInstanceInfo(
            pid=int(data.get("pid") or (fallback_record or {}).get("pid") or 0),
            data_root=data_root,
            user_data_dir=os.path.abspath(data.get("user_data_dir") or user_data_dir),
            profile_name=str(data.get("profile_name") or (fallback_record or {}).get("profile_name") or ""),
            profile_kind=str(data.get("profile_kind") or (fallback_record or {}).get("profile_kind") or ""),
            server_name=str(data.get("server_name") or (fallback_record or {}).get("server_name") or ""),
            ready=bool(data.get("ready", True)),
            legacy=False,
        )
    if res.status == IpcCallResult.LEGACY_ACTIVATE_ONLY:
        rec = fallback_record or {}
        data_root = os.path.abspath(rec.get("data_root") or os.path.dirname(user_data_dir))
        return LiveInstanceInfo(
            pid=int(rec.get("pid") or 0),
            data_root=data_root,
            user_data_dir=os.path.abspath(user_data_dir),
            profile_name=str(rec.get("profile_name") or ""),
            profile_kind=str(rec.get("profile_kind") or ""),
            server_name=str(rec.get("server_name") or ""),
            ready=False,
            legacy=True,
        )
    # Ownership might be held by a starting/legacy instance whose pipe is not ready yet.
    held = probe_ownership_held(user_data_dir, ownership_factory=ownership_factory)
    if held is True and fallback_record:
        pid = int(fallback_record.get("pid") or 0)
        if pid <= 0 or is_process_alive(pid):
            return LiveInstanceInfo(
                pid=pid,
                data_root=os.path.abspath(fallback_record.get("data_root") or os.path.dirname(user_data_dir)),
                user_data_dir=os.path.abspath(user_data_dir),
                profile_name=str(fallback_record.get("profile_name") or ""),
                profile_kind=str(fallback_record.get("profile_kind") or ""),
                server_name=str(fallback_record.get("server_name") or ""),
                ready=False,
                legacy=False,
            )
    return None


def discover_live_instances(
    *,
    registry_dir=None,
    profile_manager=None,
    timeout_ms=400,
    socket_factory=None,
    ownership_factory=None,
    self_instance=None,
):
    """Discover all genuinely live desktop QuickKV instances in this user session.

    When called from inside a running desktop instance's IPC handler, pass
    ``self_instance`` (a ``LiveInstanceInfo``) so the process never tries to
    synchronously IPC-ping its own event loop (which would self-deadlock).
    """
    candidates = {}
    self_key = path_key(self_instance.user_data_dir) if self_instance is not None else None
    self_pid = os.getpid() if self_instance is not None else None

    for rec in list_registered_instances(registry_dir=registry_dir, prune_dead=False):
        user_data_dir = os.path.abspath(rec["user_data_dir"])
        candidates[path_key(user_data_dir)] = (user_data_dir, rec)

    # Also check known managed/custom/legacy profiles so legacy desktop instances
    # (which did not write to RuntimeRegistry) are still discovered when running.
    if profile_manager is not None:
        try:
            known = list(profile_manager.list_profiles())
        except (OSError, ValueError):
            known = []
        for item in known:
            user_data_dir = os.path.join(os.fspath(item.root), "用户数据")
            key = path_key(user_data_dir)
            if key not in candidates:
                candidates[key] = (
                    user_data_dir,
                    {
                        "pid": 0,
                        "data_root": os.fspath(item.root),
                        "user_data_dir": user_data_dir,
                        "profile_name": item.name,
                        "profile_kind": item.kind,
                        "server_name": "",
                    },
                )

    live = {}
    if self_instance is not None:
        live[path_key(self_instance.data_root)] = self_instance

    for key, (user_data_dir, rec) in candidates.items():
        if self_key is not None and (key == self_key or (self_pid and rec.get("pid") == self_pid)):
            continue
        # Fast pre-check: skip unheld profiles without touching pipe.
        held = probe_ownership_held(user_data_dir, ownership_factory=ownership_factory)
        if held is False:
            continue
        info = _probe_single_instance(
            user_data_dir,
            rec,
            timeout_ms=timeout_ms,
            socket_factory=socket_factory,
            ownership_factory=ownership_factory,
        )
        if info is not None:
            live[path_key(info.data_root)] = info
    return sorted(live.values(), key=lambda item: (item.profile_name.casefold(), item.data_root.casefold()))


def _make_resolved(profile, profile_manager, *, live_instance=None, resolution_source="default"):
    data_root = os.path.abspath(os.fspath(profile.root))
    paths = RuntimePaths.from_root(data_root)
    return ResolvedTarget(
        profile_id=make_profile_id(data_root),
        name=profile.name,
        kind=profile.kind,
        data_root=data_root,
        user_data_dir=paths.user_data_dir,
        paths=paths,
        profile=profile,
        profile_manager=profile_manager,
        live_instance=live_instance,
        resolution_source=resolution_source,
    )


def get_env_data_root():
    """Return sandbox data root from QKV_DATA_ROOT (preferred) or QUICKKV_DATA_ROOT."""
    for name in ("QKV_DATA_ROOT", "QUICKKV_DATA_ROOT"):
        raw = os.environ.get(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def get_env_mode():
    """Return execution mode from QKV_MODE if set (validates fail-closed)."""
    raw = os.environ.get("QKV_MODE")
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val not in ("auto", "ipc", "offline"):
        raise AppError(
            "INVALID_ARGUMENT",
            f"环境变量 QKV_MODE 值无效：{raw}（仅支持 auto / ipc / offline）。",
            mutated=False,
            details={"env": "QKV_MODE", "value": raw, "expected_values": ["auto", "ipc", "offline"]},
        )
    return val


def is_env_read_only():
    """Return True if QKV_READ_ONLY enables read-only sandbox protection (fail-closed on typos)."""
    raw = os.environ.get("QKV_READ_ONLY")
    if raw is None or not raw.strip():
        return False
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise AppError(
        "INVALID_ARGUMENT",
        f"环境变量 QKV_READ_ONLY 值无效：{raw}（仅支持 1/0/true/false/yes/no/on/off）。",
        mutated=False,
        details={"env": "QKV_READ_ONLY", "value": raw},
    )


def resolve_target(
    *,
    profile_selector=None,
    data_root_override=None,
    local_root=None,
    program_root=None,
    registry_dir=None,
    socket_factory=None,
    ownership_factory=None,
    probe_timeout_ms=400,
):
    """Resolve and lock the target QuickKV profile for a CLI/MCP invocation."""
    env_isolated = get_env_data_root()
    explicit_root = data_root_override if data_root_override is not None else env_isolated

    if explicit_root is not None:
        root_path = Path(explicit_root)
        if not root_path.is_absolute():
            raise AppError(
                "INVALID_ARGUMENT",
                "资料库路径必须使用绝对路径。",
                mutated=False,
                details={"data_root": explicit_root},
            )
        resolved_root = root_path.resolve()
        profile = Profile(resolved_root, "隔离运行" if data_root_override is None else resolved_root.name, "隔离运行")
        paths = RuntimePaths.from_root(resolved_root)
        live = _probe_single_instance(
            paths.user_data_dir,
            {"data_root": str(resolved_root), "user_data_dir": paths.user_data_dir, "profile_name": profile.name, "profile_kind": profile.kind},
            timeout_ms=probe_timeout_ms,
            socket_factory=socket_factory,
            ownership_factory=ownership_factory,
        )
        return _make_resolved(
            profile,
            None,
            live_instance=live,
            resolution_source="explicit_data_root" if data_root_override is not None else "env_data_root",
        )

    profile_manager = build_profile_manager(local_root=local_root, program_root=program_root)
    live_instances = discover_live_instances(
        registry_dir=registry_dir,
        profile_manager=profile_manager,
        timeout_ms=probe_timeout_ms,
        socket_factory=socket_factory,
        ownership_factory=ownership_factory,
    )
    live_by_key = {path_key(item.data_root): item for item in live_instances}

    if profile_selector is not None:
        selector = str(profile_selector).strip()
        if not selector:
            raise AppError("INVALID_ARGUMENT", "--profile 参数不能为空。", mutated=False)
        # 1. Exact absolute path or profile_id match
        candidate_path = Path(selector)
        if candidate_path.is_absolute():
            resolved_path = candidate_path.resolve()
            if profile_manager is not None:
                try:
                    profile = profile_manager.profile(resolved_path)
                except (OSError, ProfileError) as exc:
                    raise AppError("NOT_FOUND", str(exc), mutated=False) from exc
            else:
                if not resolved_path.is_dir():
                    raise AppError("NOT_FOUND", f"资料库目录不存在：{resolved_path}", mutated=False)
                profile = Profile(resolved_path, resolved_path.name, "自定义目录")
            return _make_resolved(
                profile,
                profile_manager,
                live_instance=live_by_key.get(path_key(profile.root)),
                resolution_source="explicit_profile",
            )

        # 2. Match by profile_id or profile name across known profiles + live instances
        known_by_key = {}
        if profile_manager is not None:
            for item in profile_manager.list_profiles():
                known_by_key[path_key(item.root)] = item
        for live in live_instances:
            key = path_key(live.data_root)
            if key not in known_by_key:
                known_by_key[key] = Profile(Path(live.data_root), live.profile_name or Path(live.data_root).name, live.profile_kind or "运行中实例")

        id_matches = [item for item in known_by_key.values() if make_profile_id(item.root) == selector]
        if len(id_matches) == 1:
            chosen = id_matches[0]
            return _make_resolved(
                chosen,
                profile_manager,
                live_instance=live_by_key.get(path_key(chosen.root)),
                resolution_source="explicit_profile",
            )

        name_matches = [item for item in known_by_key.values() if item.name == selector]
        if not name_matches:
            name_matches = [item for item in known_by_key.values() if item.name.casefold() == selector.casefold()]
        if len(name_matches) == 1:
            chosen = name_matches[0]
            return _make_resolved(
                chosen,
                profile_manager,
                live_instance=live_by_key.get(path_key(chosen.root)),
                resolution_source="explicit_profile",
            )
        if len(name_matches) > 1:
            raise AppError(
                "AMBIGUOUS_RUNNING_INSTANCES",
                f"存在多个名为“{selector}”的资料库，请改用资料库绝对路径或 profile id 指定。",
                mutated=False,
                details={
                    "matches": [
                        {"id": make_profile_id(item.root), "name": item.name, "root": str(item.root)}
                        for item in name_matches
                    ]
                },
            )
        raise AppError(
            "NOT_FOUND",
            f"未找到名为“{selector}”的资料库。",
            mutated=False,
            hint="请先执行 qkv profile list --json 查看可用资料库名称、ID 或绝对路径。",
        )

    # 3. Default discovery: follow active desktop instance when uniquely identifiable.
    if len(live_instances) == 1:
        live = live_instances[0]
        profile = None
        if profile_manager is not None:
            try:
                profile = profile_manager.profile(live.data_root)
            except (OSError, ProfileError):
                profile = None
        if profile is None:
            profile = Profile(
                Path(live.data_root),
                live.profile_name or Path(live.data_root).name,
                live.profile_kind or "运行中实例",
            )
        return _make_resolved(
            profile,
            profile_manager,
            live_instance=live,
            resolution_source="active_desktop",
        )

    if len(live_instances) > 1:
        raise AppError(
            "AMBIGUOUS_RUNNING_INSTANCES",
            f"检测到 {len(live_instances)} 个正在运行且使用不同资料库的 QuickKV 实例，无法自动确定目标资料库。",
            mutated=False,
            details={"instances": [item.to_dict() for item in live_instances]},
            hint="请通过 --profile <名称|ID|路径> 或 --data-root <绝对路径> 明确指定目标资料库。",
        )

    # 4. No running instance -> resolve what this installation would open on next launch.
    if profile_manager is None:
        fallback_root = Path(program_root if program_root is not None else get_base_path()).resolve()
        profile = Profile(fallback_root, "旧版目录", "旧版目录")
        return _make_resolved(profile, None, live_instance=None, resolution_source="default_fallback")

    try:
        profile = profile_manager.resolve()
    except (OSError, ProfileError) as exc:
        raise AppError(
            "STORAGE_ERROR",
            f"无法解析默认资料库：{exc}",
            mutated=False,
            hint="请通过 --profile 或 --data-root 指定有效资料库。",
        ) from exc
    return _make_resolved(profile, profile_manager, live_instance=None, resolution_source="default_profile")
