# -*- coding: utf-8 -*-
"""Unified execution context bridging offline core services and online GUI."""
from collections import OrderedDict
from datetime import datetime
import os
from pathlib import Path
from uuid import uuid4

from app.confirmations import ConfirmationStore
from app.idempotency import IdempotencyLedger
from app.protocol import AppError, make_profile_id
from core.clipboard_timestamps import ClipboardTimestampStore
from core.composition.backups import Backups
from core.composition.store import CompositionStore, STORAGE_ERRORS
from core.config import DISCLAIMER_REVISION, refresh_paths
from core.data_profiles import path_key
from core.ranking_state import RankingStateManager
from core.runtime_paths import RuntimePaths
from core.settings import SettingsManager
from core.template_renderer import TemplateRenderer
from core.word_manager import WordManager


PERMISSION_FLAGS = {
    "paste_injection": (
        "cli_allow_paste_injection",
        "落字 / 模拟粘贴（[CLI] allow_paste_injection）未开启。请由用户在桌面端或配置文件中主动开启。",
    ),
    "key_simulation": (
        "cli_allow_key_simulation",
        "模拟按键 / 输入模式（[CLI] allow_key_simulation）未开启。请由用户在桌面端或配置文件中主动开启。",
    ),
    "clipboard_history_read": (
        "cli_allow_clipboard_history_read",
        "CLI 读取剪贴板历史（[CLI] allow_clipboard_history_read）未开启。请由用户在桌面端或配置文件中主动开启。",
    ),
}


class AppContext:
    """Provides uniform access to QuickKV services in both online and offline modes."""

    def __init__(
        self,
        *,
        mode,
        paths,
        profile_dict,
        settings,
        word_manager,
        ranking_state,
        template_renderer,
        composition_store=None,
        profile_manager=None,
        controller=None,
        idempotency_ledger=None,
        desktop_actions=None,
    ):
        self.mode = mode  # "ipc" | "offline"
        self.paths = paths
        self.profile_dict = dict(profile_dict)
        self.settings = settings
        self.word_manager = word_manager
        self.ranking_state = ranking_state
        self.template_renderer = template_renderer
        self._composition_store = composition_store
        self.profile_manager = profile_manager
        self.controller = controller
        self.desktop_actions = desktop_actions or {}
        self.idempotency = idempotency_ledger or IdempotencyLedger(
            file_path=os.path.join(paths.user_data_dir, ".cli_idempotency.json")
        )
        self.confirmations = ConfirmationStore(
            os.path.join(paths.user_data_dir, ".cli_confirmations.json")
        )
        self.paste_operations = OrderedDict()

    def create_paste_operation(self, *, origin, target_hwnd, target_pid, mode, entry_id=None, utf8_bytes=0):
        op_id = "pst-" + uuid4().hex[:12]
        record = {
            "operation_id": op_id,
            "origin": str(origin),
            "status": "pending",
            "terminal": False,
            "reason": None,
            "reason_message": "已入队，等待目标窗口保持前台并发送按键",
            "target_confirmed": False,
            "delivery_guarantee": "keys_sent_only",
            "target_hwnd": int(target_hwnd),
            "target_pid": int(target_pid),
            "mode": str(mode),
            "entry_id": entry_id,
            "utf8_bytes": int(utf8_bytes),
            "clipboard_preserved": None,
            "exit_code": None,
            "created_at": datetime.now().astimezone().isoformat(),
            "finished_at": None,
        }
        self.paste_operations[op_id] = record
        while len(self.paste_operations) > 128:
            self.paste_operations.popitem(last=False)
        return dict(record)

    def finish_paste_operation(
        self,
        op_id,
        *,
        status,
        reason=None,
        reason_message=None,
        clipboard_preserved=None,
        exit_code=None,
        target_confirmed=False,
    ):
        record = self.paste_operations.get(op_id)
        if record is None:
            return None
        record["status"] = str(status)
        record["terminal"] = str(status) in ("keys_sent", "text_written", "cancelled", "failed")
        record["reason"] = reason
        if reason_message is not None:
            record["reason_message"] = str(reason_message)
        record["clipboard_preserved"] = clipboard_preserved
        record["exit_code"] = exit_code
        record["target_confirmed"] = bool(target_confirmed)
        if target_confirmed and status == "text_written":
            record["delivery_guarantee"] = "target_confirmed"
        record["finished_at"] = datetime.now().astimezone().isoformat()
        return dict(record)

    def get_paste_operation(self, op_id):
        record = self.paste_operations.get(str(op_id or "").strip())
        return dict(record) if record is not None else None

    def list_paste_operations(self, *, limit=20):
        items = list(reversed(self.paste_operations.values()))
        return [dict(item) for item in items[:max(1, min(int(limit), 128))]]

    @property
    def is_online(self):
        return self.controller is not None

    @property
    def data_root(self):
        return self.paths.data_root

    def require_online(self, op):
        if not self.is_online:
            raise AppError(
                "INSTANCE_NOT_RUNNING",
                f"命令 '{op}' 依赖正在运行的 QuickKV 桌面实例。",
                mutated=False,
                hint="请先运行 QuickKV 桌面端，或使用 qkv app start 启动后重试。",
            )

    def check_expected_data_root(self, expected_data_root):
        if not expected_data_root:
            return
        if path_key(expected_data_root) != path_key(self.data_root):
            raise AppError(
                "TARGET_PROFILE_MISMATCH",
                "目标资料库已发生变化，已中止操作以防止写入错误资料库。",
                mutated=False,
                details={
                    "expected_data_root": os.path.abspath(expected_data_root),
                    "actual_data_root": self.data_root,
                },
            )

    def check_cli_enabled(self):
        if not getattr(self.settings, "cli_enabled", True):
            raise AppError(
                "POLICY_DENIED",
                "当前资料库已关闭 CLI 控制（[CLI] enabled = False）。",
                mutated=False,
                hint="请在 QuickKV 托盘菜单或 config.ini 的 [CLI] 节中重新开启。",
            )

    def check_permission(self, permission_name):
        if not permission_name:
            return
        entry = PERMISSION_FLAGS.get(permission_name)
        if entry is None:
            raise AppError("POLICY_DENIED", f"未知权限策略：{permission_name}", mutated=False)
        attr, message = entry
        if not getattr(self.settings, attr, False):
            raise AppError(
                "POLICY_DENIED",
                message,
                mutated=False,
                details={"required_permission": permission_name, "setting": attr},
            )

    def check_disclaimer_accepted(self):
        info = getattr(self.settings, "accepted_disclaimer_info", {}) or {}
        return info.get("revision") == DISCLAIMER_REVISION

    def require_user_confirmation(self, op, args, *, impact_summary, impact_details=None):
        """Enforce human confirmation for high-impact destructive operations.

        Simply passing ``yes=True`` expresses caller intent, NOT human approval,
        unless the user explicitly opted into ``cli_allow_unattended_destructive``
        in their desktop tray / config.ini.
        """
        confirmation_id = args.get("confirmation_id")
        if confirmation_id:
            self.confirmations.consume_if_approved(
                confirmation_id,
                op=op,
                args=args,
                data_root=self.data_root,
            )
            return True

        if getattr(self.settings, "cli_allow_unattended_destructive", False) and args.get("yes"):
            return True

        record = self.confirmations.create_pending(
            op=op,
            args=args,
            data_root=self.data_root,
            impact_summary=impact_summary,
            impact_details=impact_details,
        )
        cid = record["confirmation_id"]
        approval_methods = ["桌面托盘：AI / CLI 控制权限 -> 审核待确认的高影响操作…"]
        if getattr(self.settings, "cli_allow_tty_confirm", False):
            approval_methods.append(f"交互终端（已由用户主动开启）：qkv confirm approve {cid}")
        raise AppError(
            "USER_CONFIRMATION_REQUIRED",
            f"高影响操作需要用户在 QuickKV 桌面托盘实际确认（不能仅由 AI 传入 --yes 自动放行）：{impact_summary}",
            mutated=False,
            details={
                "confirmation_id": cid,
                "status": "pending",
                "impact_summary": impact_summary,
                "impact_details": impact_details or {},
                "profile": self.profile_dict,
                "expires_at": record["expires_at"],
                "approval_methods": approval_methods,
            },
            hint=f"请先向用户展示影响摘要，待用户在 QuickKV 桌面托盘批准 {cid} 后，再携带 confirmation_id={cid} 重新提交。",
        )

    def get_composition_store(self, *, create=False):
        if self.controller is not None:
            if create or self.controller._composition_store is not None or os.path.isfile(self.paths.composition_db):
                return self.controller.composition_storage()
            return None
        if self._composition_store is None:
            if not create and not os.path.isfile(self.paths.composition_db):
                return None
            store = CompositionStore(self.paths.composition_db, self.paths.composition_library)
            store.recover_library()
            self._composition_store = store
        return self._composition_store

    def get_composition_backups(self, *, create_store=False):
        store = self.get_composition_store(create=create_store)
        if store is None:
            return None
        return Backups(store, Path(self.paths.composition_backups_dir))

    def get_clipboard_timestamps(self):
        if self.controller is not None and hasattr(self.controller, "clipboard_timestamps"):
            return self.controller.clipboard_timestamps
        return ClipboardTimestampStore(self.paths.clipboard_timestamp_file)

    def flush_composition_ui(self):
        if self.controller is None:
            return True
        popup = getattr(self.controller, "popup", None)
        comp = getattr(popup, "composition", None)
        if comp is not None and hasattr(comp, "flush"):
            if not comp.flush():
                raise AppError(
                    "STORAGE_ERROR",
                    "桌面端组合输入存在尚未保存成功的编辑内容，无法安全继续。",
                    mutated=False,
                )
        return True

    def sync_composition_ui(self):
        if self.controller is None:
            return
        popup = getattr(self.controller, "popup", None)
        comp = getattr(popup, "composition", None)
        if comp is not None:
            if hasattr(comp, "reload_from_store"):
                comp.reload_from_store()
            elif hasattr(comp, "store") and comp.store is not None:
                from core.composition.groups import Catalog
                comp.catalog = Catalog.load(comp.store.get("catalog"))
                if hasattr(comp, "load_session"):
                    comp.load_session(comp.store.get("active_session", comp.catalog.selected_module))
                if hasattr(comp, "refresh_navigation"):
                    comp.refresh_navigation()

    def reload_libraries(self):
        if self.controller is not None:
            self.controller.perform_full_reload()
            if getattr(self.controller, "library_menu", None) is not None:
                self.controller.rebuild_library_menu()
            if getattr(self.controller, "auto_library_menu", None) is not None:
                self.controller.rebuild_auto_library_menu()
            return
        self.word_manager.reload_all()

    @classmethod
    def create_composition_reader(cls, target):
        """Open the committed composition snapshot without loading mutable profile services."""
        from configparser import ConfigParser, Error as ConfigError
        from types import SimpleNamespace

        config = ConfigParser()
        try:
            config.read(target.paths.config_file, encoding="utf-8-sig")
            permissions = {
                "cli_enabled": config.getboolean("CLI", "enabled", fallback=True),
                **{f"cli_allow_{name}": config.getboolean("CLI", f"allow_{name}", fallback=False)
                   for name in ("paste_injection", "key_simulation", "clipboard_history_read")},
            }
        except (ConfigError, OSError, ValueError) as exc:
            raise AppError("STORAGE_ERROR", "无法读取 QuickKV CLI 权限配置。", mutated=False) from exc
        return cls(
            mode="offline", paths=target.paths, profile_dict=target.to_profile_dict(),
            settings=SimpleNamespace(**permissions), word_manager=None,
            ranking_state=None, template_renderer=None,
        )

    @classmethod
    def create_offline(cls, target):
        """Construct an isolated offline AppContext for a resolved target profile."""
        paths = target.paths
        os.makedirs(paths.user_data_dir, exist_ok=True)
        os.makedirs(paths.auto_load_dir, exist_ok=True)
        refresh_paths(paths.data_root)

        settings = SettingsManager(paths.config_file, word_file=paths.word_file)
        ranking_state = RankingStateManager(paths.ranking_state_file)
        template_renderer = TemplateRenderer()
        composition_store = None
        composition_blocked = False
        if os.path.isfile(paths.composition_db):
            try:
                composition_store = CompositionStore(paths.composition_db, paths.composition_library)
                composition_store.recover_library()
            except STORAGE_ERRORS:
                composition_blocked = True
        word_manager = WordManager(
            settings,
            ranking_state,
            composition_blocked=composition_blocked,
            paths=paths,
        )
        if composition_store is not None:
            def _publish(before, after):
                composition_store.publish_library(before, after, {})
                return True
            word_manager.composition_writer = _publish
        return cls(
            mode="offline",
            paths=paths,
            profile_dict=target.to_profile_dict(),
            settings=settings,
            word_manager=word_manager,
            ranking_state=ranking_state,
            template_renderer=template_renderer,
            composition_store=composition_store,
            profile_manager=target.profile_manager,
            controller=None,
        )

    @classmethod
    def create_online(cls, controller, *, profile, profile_manager=None, desktop_actions=None):
        """Wrap an active GUI MainController as an online AppContext."""
        data_root = os.path.abspath(os.fspath(profile.root))
        paths = RuntimePaths.from_root(data_root)
        profile_dict = {
            "id": make_profile_id(data_root),
            "name": profile.name,
            "kind": profile.kind,
            "root": data_root,
            "resolution": "active_desktop",
        }
        return cls(
            mode="ipc",
            paths=paths,
            profile_dict=profile_dict,
            settings=controller.settings,
            word_manager=controller.word_manager,
            ranking_state=controller.ranking_state,
            template_renderer=controller.template_renderer,
            composition_store=getattr(controller, "_composition_store", None),
            profile_manager=profile_manager,
            controller=controller,
            desktop_actions=desktop_actions,
        )
