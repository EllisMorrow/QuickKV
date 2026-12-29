# -*- coding: utf-8 -*-
"""Comprehensive automated tests for QuickKV CLI, bidirectional IPC, safety guards, and MCP."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from app.context import AppContext
from app.handlers import build_default_dispatcher
from app.protocol import AppError
from cli.client import execute_command
from cli.formatter import envelope_exit_code
from core.config import DISCLAIMER_REVISION, refresh_paths
from core.data_profiles import DataProfiles, Profile
from core.logging_utils import configure_logging
from core.runtime_paths import RuntimePaths
from core.single_instance import (
    IpcCallResult,
    SingleInstanceManager,
    send_ipc_command,
)
from mcp.server import McpServer, run_mcp_stdio_server


def _init_isolated_profile(root: Path, *, initial_words="- 项目日报 ``k:rb`` ``bm:周报、rb``\n  今日进展：{{输入:进展|默认:顺利}}\n- 测试词条\n"):
    paths = RuntimePaths.from_root(root)
    os.makedirs(paths.user_data_dir, exist_ok=True)
    os.makedirs(paths.auto_load_dir, exist_ok=True)
    Path(paths.word_file).write_text(initial_words, encoding="utf-8")
    return paths


class _FakeLegacySocket:
    """Simulates a legacy QuickKV owner that drops the connection without replying."""

    def __init__(self):
        self.writes = []
        self.disconnected_called = False
        self.closed_by_peer = True

    def connectToServer(self, _name):
        pass

    def waitForConnected(self, _timeout):
        return True

    def write(self, data):
        self.writes.append(data)
        return len(data)

    def flush(self):
        pass

    def waitForBytesWritten(self, _timeout):
        return True

    def bytesAvailable(self):
        return 0

    def readAll(self):
        return b""

    def waitForReadyRead(self, _timeout):
        return False

    def disconnectFromServer(self):
        self.disconnected_called = True


class _FakeTimeoutSocket:
    """Simulates a server that accepts and processes the write, but replies after CLI timeout."""

    def __init__(self, on_write):
        self.on_write = on_write
        self.writes = []

    def connectToServer(self, _name):
        pass

    def waitForConnected(self, _timeout):
        return True

    def write(self, data):
        self.writes.append(data)
        self.on_write(data)
        return len(data)

    def flush(self):
        pass

    def waitForBytesWritten(self, _timeout):
        return True

    def bytesAvailable(self):
        return 0

    def readAll(self):
        return b""

    def waitForReadyRead(self, _timeout):
        time.sleep(0.03)
        return False

    def state(self):
        return "ConnectedState"

    def disconnectFromServer(self):
        pass


class _FakeHeldOwnership:
    def __init__(self, held=True):
        self.held = held

    def try_acquire(self):
        return not self.held

    def release(self):
        pass


class _TestIpcOwner:
    """Real QLocalServer + Windows Mutex owner running in a background Qt event loop or subprocess."""

    def __init__(self, data_root: Path, registry_dir: Path, profile_name="测试桌面库"):
        self.data_root = data_root
        self.registry_dir = registry_dir
        self.profile_name = profile_name
        self.proc = None

    def start(self, *, delay_ms=0):
        script = f"""
import json, os, sys, time
sys.path.insert(0, {str(SRC_ROOT)!r})
os.environ["QUICKKV_DATA_ROOT"] = {str(self.data_root)!r}
os.environ["QUICKKV_RUNTIME_DIR"] = {str(self.registry_dir)!r}
from core.logging_utils import configure_logging
configure_logging(enabled=False, stream=sys.stderr)
from PySide6.QtCore import QCoreApplication, QTimer
from core.runtime_paths import RuntimePaths
from core.single_instance import SingleInstanceManager
from core.data_profiles import Profile
from core.settings import SettingsManager
from core.ranking_state import RankingStateManager
from core.template_renderer import TemplateRenderer
from core.word_manager import WordManager
from app.context import AppContext
from app.handlers import build_default_dispatcher
from pathlib import Path

app = QCoreApplication(sys.argv)
root = Path({str(self.data_root)!r}).resolve()
paths = RuntimePaths.from_root(root)
os.makedirs(paths.user_data_dir, exist_ok=True)
os.makedirs(paths.auto_load_dir, exist_ok=True)

mgr = SingleInstanceManager(
    paths.user_data_dir,
    instance_metadata={{
        "data_root": str(root),
        "profile_name": {self.profile_name!r},
        "profile_kind": "测试目录",
        "program_root": {str(SRC_ROOT)!r},
    }},
    registry_dir={str(self.registry_dir)!r},
)
assert mgr.acquire() == SingleInstanceManager.OWNER

settings = SettingsManager(paths.config_file, word_file=paths.word_file)
ranking = RankingStateManager(paths.ranking_state_file)
renderer = TemplateRenderer()
wm = WordManager(settings, ranking, paths=paths)

class FakePopup:
    def __init__(self):
        self.visible = True
        self.refreshed_queries = []
        self.search_box = type("Box", (), {{"text": lambda self: ""}})()
        self.composition = type("Comp", (), {{"flush": lambda self: True, "store": None}})()
        self.input_mode = type("Mode", (), {{"value": "search"}})()
    def isVisible(self):
        return self.visible
    def update_list(self, q):
        self.refreshed_queries.append(q)
    def hide(self):
        self.visible = False

class FakeController:
    def __init__(self):
        self.settings = settings
        self.word_manager = wm
        self.ranking_state = ranking
        self.template_renderer = renderer
        self._composition_store = None
        self.popup = FakePopup()
        self.reload_count = 0
        self.ignore_next_clipboard_change = False
        self.last_popup_target_hwnd = 0
    def composition_storage(self):
        if self._composition_store is None:
            from core.composition.store import CompositionStore
            self._composition_store = CompositionStore(paths.composition_db, paths.composition_library)
            self._composition_store.recover_library()
        return self._composition_store
    def perform_full_reload(self):
        self.word_manager.reload_all()
        self.reload_count += 1
        self.popup.update_list("")
    def restart_file_observer(self):
        pass
    def _get_foreground_hwnd(self):
        return 0
    def _is_quickkv_foreground(self, hwnd):
        return False
    def _get_window_process_id(self, hwnd):
        return 0

controller = FakeController()
ctx = AppContext.create_online(
    controller,
    profile=Profile(root, {self.profile_name!r}, "测试目录"),
    desktop_actions={{"schedule_stop": lambda: QTimer.singleShot(30, app.quit)}},
)
disp = build_default_dispatcher()
delay_ms = {int(delay_ms)}

def handle(req):
    if delay_ms > 0 and req.get("op") == "word.add":
        time.sleep(delay_ms / 1000.0)
    resp = disp.dispatch(
        ctx,
        req.get("op"),
        req.get("args"),
        request_id=req.get("id"),
        expected_data_root=req.get("expected_data_root"),
    )
    if resp.get("ok") and isinstance(resp.get("data"), dict):
        resp["data"]["_test_reload_count"] = controller.reload_count
    return resp

mgr.set_command_handler(handle)
print("READY", flush=True)
app.aboutToQuit.connect(mgr.release)
sys.exit(app.exec())
"""
        self.proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        line = self.proc.stdout.readline().strip()
        if line != "READY":
            err = self.proc.stderr.read()
            raise RuntimeError(f"Test IPC owner failed to start: out={line!r}, err={err!r}")

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                paths = RuntimePaths.from_root(self.data_root)
                send_ipc_command(
                    paths.user_data_dir,
                    {"v": 1, "id": "stop-helper", "op": "app.stop", "args": {}},
                    timeout_ms=2000,
                )
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc is not None:
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream:
                    stream.close()
            self.proc = None


class CliAndMcpTests(unittest.TestCase):
    def setUp(self):
        configure_logging(enabled=False, stream=sys.stderr)
        self.tmp = tempfile.TemporaryDirectory(prefix="quickkv-cli-test-")
        self.tmp_path = Path(self.tmp.name)
        self.local_root = self.tmp_path / "LocalAppData"
        self.registry_dir = self.local_root / "QuickKV" / "Runtime"
        self.program_root = self.tmp_path / "Program"
        self.local_root.mkdir(parents=True)
        self.program_root.mkdir(parents=True)
        self._prev_runtime_dir = os.environ.get("QUICKKV_RUNTIME_DIR")
        os.environ["QUICKKV_RUNTIME_DIR"] = str(self.registry_dir)

    def tearDown(self):
        if self._prev_runtime_dir is None:
            os.environ.pop("QUICKKV_RUNTIME_DIR", None)
        else:
            os.environ["QUICKKV_RUNTIME_DIR"] = self._prev_runtime_dir
        configure_logging(enabled=True, stream=None)
        self.tmp.cleanup()

    def test_phase1_core_workflow_offline_and_online(self):
        """End-to-end: search -> add -> update -> comp recognize -> desktop reload visible."""
        root = self.tmp_path / "profile_main"
        _init_isolated_profile(root)

        # --- OFFLINE PASS ---
        res_search = execute_command("word.search", {"query": "xmrb"}, data_root=str(root), mode="offline")
        self.assertTrue(res_search["ok"], res_search)
        self.assertEqual(res_search["mode"], "offline")
        self.assertEqual(res_search["profile"]["root"], str(root.resolve()))
        self.assertEqual(res_search["data"]["items"][0]["parent"], "项目日报")

        res_add = execute_command(
            "word.add",
            {"parent": "上线清单", "body": "1. 备份\n2. 验证", "shortcut_code": "sxqd", "aliases": ["发布检查"]},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(res_add["ok"], res_add)
        entry_id = res_add["data"]["entry_id"]
        rev = res_add["data"]["item"]["source_revision"]

        res_upd = execute_command(
            "word.update",
            {"entry_id": entry_id, "parent": "上线核对清单", "expected_revision": rev},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(res_upd["ok"], res_upd)
        self.assertEqual(res_upd["data"]["item"]["parent"], "上线核对清单")

        res_rec = execute_command(
            "comp.recognize",
            {"text": "- 日期：20310408 状态:上线核对清单"},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(res_rec["ok"], res_rec)
        self.assertGreaterEqual(res_rec["data"]["total_candidates"], 2)
        self.assertGreaterEqual(res_rec["data"]["auto_attached_count"], 1)

        # --- ONLINE PASS (with real IPC owner process) ---
        owner = _TestIpcOwner(root, self.registry_dir, profile_name="主工作库")
        owner.start()
        try:
            # Online status must never self-deadlock while inspecting live instances
            res_online_status = execute_command(
                "system.status",
                {},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
                timeout_ms=2000,
            )
            self.assertTrue(res_online_status["ok"], res_online_status)
            self.assertEqual(res_online_status["mode"], "ipc")
            self.assertTrue(res_online_status["data"]["online"])

            # Auto-follows the single live desktop instance without passing --profile / --data-root!
            res_online_search = execute_command(
                "word.search",
                {"query": "上线核对"},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
            )
            self.assertTrue(res_online_search["ok"], res_online_search)
            self.assertEqual(res_online_search["mode"], "ipc")
            self.assertEqual(res_online_search["profile"]["resolution"], "active_desktop")
            self.assertEqual(res_online_search["data"]["total"], 1)

            res_online_add = execute_command(
                "word.add",
                {"parent": "桌面联动词条", "aliases": ["联动词"]},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
            )
            self.assertTrue(res_online_add["ok"], res_online_add)
            self.assertEqual(res_online_add["mode"], "ipc")
            # Desktop reload ran immediately and refreshed visible popup list
            self.assertGreaterEqual(res_online_add["data"]["_test_reload_count"], 1)

            res_online_rec = execute_command(
                "comp.recognize",
                {"text": "- 项目：桌面联动词条 时间：20310408"},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
            )
            self.assertTrue(res_online_rec["ok"], res_online_rec)
            self.assertEqual(res_online_rec["mode"], "ipc")
            self.assertGreaterEqual(res_online_rec["data"]["auto_attached_count"], 2)

            # Offline mode while GUI owns lock must fail closed with mutated=False
            conflict = execute_command("word.add", {"parent": "不应写入"}, data_root=str(root), mode="offline")
            self.assertFalse(conflict["ok"])
            self.assertEqual(conflict["error"]["code"], "INSTANCE_RUNNING_CONFLICT")
            self.assertIs(conflict["error"]["mutated"], False)
        finally:
            owner.stop()

    def test_two_live_instances_ambiguity_and_explicit_profile_selection(self):
        root_a = self.tmp_path / "profile_a"
        root_b = self.tmp_path / "profile_b"
        _init_isolated_profile(root_a, initial_words="- 甲库词条\n")
        _init_isolated_profile(root_b, initial_words="- 乙库词条\n")

        owner_a = _TestIpcOwner(root_a, self.registry_dir, profile_name="工作库A")
        owner_b = _TestIpcOwner(root_b, self.registry_dir, profile_name="个人库B")
        owner_a.start()
        owner_b.start()
        try:
            ambig = execute_command(
                "word.search",
                {"query": "词条"},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
            )
            self.assertFalse(ambig["ok"])
            self.assertEqual(ambig["error"]["code"], "AMBIGUOUS_RUNNING_INSTANCES")
            self.assertEqual(envelope_exit_code(ambig), 5)
            self.assertEqual(len(ambig["error"]["details"]["instances"]), 2)

            targeted = execute_command(
                "word.search",
                {"query": "乙库"},
                profile_selector="个人库B",
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
            )
            self.assertTrue(targeted["ok"], targeted)
            self.assertEqual(targeted["mode"], "ipc")
            self.assertEqual(targeted["profile"]["name"], "个人库B")
            self.assertEqual(targeted["data"]["items"][0]["parent"], "乙库词条")
        finally:
            owner_a.stop()
            owner_b.stop()

    def test_timeout_uncertain_then_idempotent_retry_prevents_duplicates(self):
        root = self.tmp_path / "profile_timeout"
        _init_isolated_profile(root, initial_words="- 已有词条\n")

        owner = _TestIpcOwner(root, self.registry_dir, profile_name="超时库")
        # Server takes 450ms to finish word.add, while first CLI call times out at 120ms.
        owner.start(delay_ms=450)
        try:
            req_id = "idem-test-001"
            first = execute_command(
                "word.add",
                {"parent": "幂等唯一词条"},
                data_root=str(root),
                mode="ipc",
                request_id=req_id,
                timeout_ms=120,
            )
            self.assertFalse(first["ok"])
            self.assertEqual(first["error"]["code"], "IPC_TIMEOUT_UNCERTAIN")
            self.assertTrue(first["error"]["state_uncertain"])
            self.assertEqual(first["error"]["mutated"], "unknown")
            self.assertTrue(first["error"]["details"]["fallback_offline_blocked"])

            # Wait for the server to finish processing the first delivered request.
            time.sleep(0.6)

            # Retry with the SAME request_id -> must replay original response without duplicating!
            retry = execute_command(
                "word.add",
                {"parent": "幂等唯一词条"},
                data_root=str(root),
                mode="ipc",
                request_id=req_id,
                timeout_ms=3000,
            )
            self.assertTrue(retry["ok"], retry)
            self.assertTrue(retry.get("idempotent_replay"))

            # Verify only ONE entry exists in the Markdown library!
            listed = execute_command("word.list", {"limit": 50}, data_root=str(root), mode="ipc")
            matches = [item for item in listed["data"]["items"] if item["parent"] == "幂等唯一词条"]
            self.assertEqual(len(matches), 1)
        finally:
            owner.stop()

    def test_legacy_activate_only_instance_fails_closed(self):
        root = self.tmp_path / "profile_legacy"
        _init_isolated_profile(root)

        res = execute_command(
            "word.add",
            {"parent": "不得绕过锁"},
            data_root=str(root),
            mode="auto",
            socket_factory=_FakeLegacySocket,
            ownership_factory=lambda _name: _FakeHeldOwnership(held=True),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "LEGACY_INSTANCE_UNSUPPORTED")
        self.assertIs(res["error"]["mutated"], False)

    def test_target_profile_mismatch_blocks_wrong_library_write(self):
        root_a = self.tmp_path / "lock_a"
        root_b = self.tmp_path / "lock_b"
        _init_isolated_profile(root_a)
        _init_isolated_profile(root_b)

        disp = build_default_dispatcher()
        from app.target_resolver import resolve_target
        target_a = resolve_target(data_root_override=str(root_a))
        ctx_a = AppContext.create_offline(target_a)

        res = disp.dispatch(
            ctx_a,
            "word.add",
            {"parent": "误写测试"},
            expected_data_root=str(root_b),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "TARGET_PROFILE_MISMATCH")
        self.assertIs(res["error"]["mutated"], False)

    def test_write_failure_and_revision_conflict_report_mutated_false(self):
        root = self.tmp_path / "profile_conflict"
        _init_isolated_profile(root)

        listed = execute_command("word.list", {}, data_root=str(root), mode="offline")
        item = listed["data"]["items"][0]

        bad_rev = execute_command(
            "word.update",
            {"entry_id": item["entry_id"], "parent": "修改失败", "expected_revision": "deadbeef"},
            data_root=str(root),
            mode="offline",
        )
        self.assertFalse(bad_rev["ok"])
        self.assertEqual(bad_rev["error"]["code"], "REVISION_CONFLICT")
        self.assertIs(bad_rev["error"]["mutated"], False)
        self.assertEqual(envelope_exit_code(bad_rev), 4)

        # Destructive delete without user approval must report USER_CONFIRMATION_REQUIRED & mutated=False
        # even if AI passes yes=True!
        no_approval = execute_command(
            "word.delete",
            {"entry_id": item["entry_id"], "yes": True},
            data_root=str(root),
            mode="offline",
        )
        self.assertFalse(no_approval["ok"])
        self.assertEqual(no_approval["error"]["code"], "USER_CONFIRMATION_REQUIRED")
        self.assertIs(no_approval["error"]["mutated"], False)
        self.assertTrue(no_approval["error"]["details"]["confirmation_id"].startswith("cfm-"))

    def test_security_permissions_and_protected_settings(self):
        root = self.tmp_path / "profile_sec"
        _init_isolated_profile(root)

        # AI cannot self-escalate protected CLI permissions or disclaimer acceptance.
        for key in (
            "accepted_disclaimer_info",
            "cli_enabled",
            "cli_allow_paste_injection",
            "cli_allow_key_simulation",
            "cli_allow_clipboard_history_read",
        ):
            r = execute_command("config.set", {"key": key, "value": True}, data_root=str(root), mode="offline")
            self.assertFalse(r["ok"], key)
            self.assertEqual(r["error"]["code"], "POLICY_DENIED")
            self.assertIs(r["error"]["mutated"], False)

        # Reading clipboard history is denied until user explicitly enables it.
        clip_denied = execute_command("clipboard.list", {}, data_root=str(root), mode="offline")
        self.assertFalse(clip_denied["ok"])
        self.assertEqual(clip_denied["error"]["code"], "POLICY_DENIED")
        self.assertEqual(envelope_exit_code(clip_denied), 6)

        # Enabling shortcut_code_enabled without accepted disclaimer is denied.
        disc = execute_command("config.set", {"key": "shortcut_code_enabled", "value": True}, data_root=str(root), mode="offline")
        self.assertFalse(disc["ok"])
        self.assertEqual(disc["error"]["code"], "DISCLAIMER_REQUIRED")

        # Online paste without allow_paste_injection -> POLICY_DENIED;
        # after user enables it in config.ini, missing target window -> TARGET_WINDOW_UNRESOLVED.
        owner = _TestIpcOwner(root, self.registry_dir, profile_name="权限库")
        owner.start()
        try:
            denied_paste = execute_command(
                "output.paste",
                {"text": "hello", "allow_inject": True},
                data_root=str(root),
                mode="ipc",
            )
            self.assertFalse(denied_paste["ok"])
            self.assertEqual(denied_paste["error"]["code"], "POLICY_DENIED")
        finally:
            owner.stop()

        # Simulate user explicitly enabling allow_paste_injection in config.ini.
        cfg_path = Path(RuntimePaths.from_root(root).config_file)
        cfg_path.write_text("[CLI]\nenabled = True\nallow_paste_injection = True\n", encoding="utf-8")
        owner2 = _TestIpcOwner(root, self.registry_dir, profile_name="权限库")
        owner2.start()
        try:
            no_win = execute_command(
                "output.paste",
                {"text": "hello", "allow_inject": True},
                data_root=str(root),
                mode="ipc",
            )
            self.assertFalse(no_win["ok"])
            self.assertEqual(no_win["error"]["code"], "TARGET_WINDOW_UNRESOLVED")
            self.assertIs(no_win["error"]["mutated"], False)
        finally:
            owner2.stop()

    def test_full_composition_template_transcribe_continuous_and_profiles(self):
        root = self.tmp_path / "profile_full"
        _init_isolated_profile(root)

        # Template inspect + render + transcribe
        listed = execute_command("word.list", {}, data_root=str(root), mode="offline")
        tpl_id = next(x["entry_id"] for x in listed["data"]["items"] if x["parent"] == "项目日报")
        insp = execute_command("template.inspect", {"entry_id": tpl_id}, data_root=str(root), mode="offline")
        self.assertTrue(insp["ok"])
        self.assertEqual(insp["data"]["input_fields"][0]["label"], "进展")

        set_tr = execute_command("transcribe.set", {"rules": '"：" => ":"', "enabled": True}, data_root=str(root), mode="offline")
        self.assertTrue(set_tr["ok"])
        prev = execute_command("output.preview", {"entry_id": tpl_id, "variables": {"进展": "已完成"}}, data_root=str(root), mode="offline")
        self.assertTrue(prev["ok"])
        self.assertIn("今日进展:已完成", prev["data"]["text"])

        # Continuous matcher
        cm = execute_command("continuous.match", {"before": "rb"}, data_root=str(root), mode="offline")
        self.assertTrue(cm["ok"])
        self.assertEqual(cm["data"]["fragment"], "rb")
        self.assertGreaterEqual(cm["data"]["total"], 1)

        # Composition full workflow: group -> option -> module -> doc -> token -> snippet -> framework -> backup -> restore
        g = execute_command("comp.group.create", {"name": "状态"}, data_root=str(root), mode="offline")
        self.assertTrue(g["ok"], g)
        gid = g["data"]["group"]["id"]

        opt = execute_command("comp.option.add", {"group": gid, "text": "已完成"}, data_root=str(root), mode="offline")
        self.assertTrue(opt["ok"], opt)
        oid = opt["data"]["option"]["id"]

        mod = execute_command("comp.module.create", {"name": "项目跟进", "groups": [gid], "select": True}, data_root=str(root), mode="offline")
        self.assertTrue(mod["ok"], mod)
        mid = mod["data"]["module"]["id"]

        doc_set = execute_command("comp.doc.set", {"module": mid, "text": "- 任务："}, data_root=str(root), mode="offline")
        self.assertTrue(doc_set["ok"], doc_set)
        tok = execute_command(
            "comp.doc.insert_token",
            {"module": mid, "main": {"text": "已完成", "group_id": gid, "option_id": oid}},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(tok["ok"], tok)
        self.assertIn("已完成", tok["data"]["text"])

        snip = execute_command("comp.snippet.create", {"name": "结论段", "module": mid, "text": "- 结论：通过"}, data_root=str(root), mode="offline")
        self.assertTrue(snip["ok"], snip)
        snapshot = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        found = execute_command(
            "comp.snippet.list", {"query": "项目跟进", "summary": True},
            data_root=str(root), mode="offline", read_only=True,
        )
        self.assertTrue(found["ok"], found)
        self.assertEqual(found["data"]["items"][0]["id"], snip["data"]["id"])
        self.assertNotIn("text", found["data"]["items"][0])
        detail = execute_command(
            "comp.snippet.list", {"id": snip["data"]["id"]},
            data_root=str(root), mode="offline", read_only=True,
        )
        self.assertTrue(detail["ok"], detail)
        self.assertIn("结论：通过", detail["data"]["items"][0]["text"])
        choice = {"text": "已完成", "group_id": gid, "option_id": oid}
        compose = execute_command(
            "comp.compose", {"module_id": mid, "field_separator": "，", "nodes": [
                {"fields": [{"key": "任务", "values": ["已完成", choice]},
                            {"key": "结论", "values": [choice]}]},
            ]}, data_root=str(root), mode="offline", read_only=True,
        )
        self.assertTrue(compose["ok"], compose)
        item = compose["data"]["items"][0]
        self.assertEqual(item["status"], "verified", item)
        self.assertEqual(item["verification"]["verified_count"], 2)
        self.assertIn("任务：已完成、已完成，结论：已完成", item["markdown"])
        self.assertEqual(snapshot, {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()})
        from app.handlers import composition
        recognize = composition._recognize_document

        def lose_one_occurrence(*args, **kwargs):
            recognized = recognize(*args, **kwargs)
            recognized["auto_attached_tokens"] = recognized["auto_attached_tokens"][:1]
            return recognized

        same_choices = {"nodes": [{"fields": {"状态": [choice, choice]}}]}
        with mock.patch.object(composition, "_recognize_document", side_effect=lose_one_occurrence):
            lost = execute_command("comp.compose", same_choices, data_root=str(root), mode="offline", read_only=True)
        self.assertTrue(lost["ok"], lost)
        self.assertEqual(lost["data"]["items"][0]["verification"]["unresolved_count"], 1)
        ins = execute_command("comp.snippet.insert", {"module": mid, "snippet_ids": [snip["data"]["id"]]}, data_root=str(root), mode="offline")
        self.assertTrue(ins["ok"], ins)
        self.assertIn("结论：通过", ins["data"]["text"])

        from core.composition.document import Document
        from core.composition.store import CompositionStore

        paths = RuntimePaths.from_root(root)
        store = CompositionStore(paths.composition_db, paths.composition_library)
        templates = store.get("templates")
        templates[snip["data"]["id"]]["fragment"] = Document.from_raw("- 结论：重新审阅").to_record()
        store.set("templates", templates)
        updated = execute_command(
            "comp.snippet.list", {"id": snip["data"]["id"]},
            data_root=str(root), mode="offline", read_only=True,
        )
        self.assertIn("结论：重新审阅", updated["data"]["items"][0]["text"])
        fw = execute_command("comp.framework.save", {"name": "核对框架", "paths": ["任务", "结论"]}, data_root=str(root), mode="offline")
        self.assertTrue(fw["ok"], fw)

        bk = execute_command("comp.backup.create", {"name": "测试备份"}, data_root=str(root), mode="offline")
        self.assertTrue(bk["ok"], bk)
        bk_path = bk["data"]["path"]
        ver = execute_command("comp.backup.verify", {"path": bk_path}, data_root=str(root), mode="offline")
        self.assertTrue(ver["ok"], ver)

        # Restore requires real user confirmation (passing yes=True alone is rejected!)
        rst_no = execute_command("comp.backup.restore", {"path": bk_path, "include_drafts": True, "yes": True}, data_root=str(root), mode="offline")
        self.assertFalse(rst_no["ok"])
        self.assertEqual(rst_no["error"]["code"], "USER_CONFIRMATION_REQUIRED")
        cid = rst_no["error"]["details"]["confirmation_id"]
        # Simulate user approving via desktop UI
        from app.confirmations import ConfirmationStore
        cstore = ConfirmationStore(Path(RuntimePaths.from_root(root).user_data_dir) / ".cli_confirmations.json")
        cstore.approve_by_user(cid, approver="desktop_ui")
        rst_yes = execute_command(
            "comp.backup.restore",
            {"path": bk_path, "include_drafts": True, "confirmation_id": cid},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(rst_yes["ok"], rst_yes)

    def test_mcp_server_shares_business_layer_and_permissions(self):
        root = self.tmp_path / "profile_mcp"
        _init_isolated_profile(root)

        server = McpServer(default_mode="offline", data_root=str(root))
        init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "quickkv")

        listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in listed["result"]["tools"]}
        self.assertIn("qkv_word_search", tool_names)
        self.assertIn("qkv_comp_recognize", tool_names)
        self.assertIn("qkv_output_paste", tool_names)

        called = server.handle_message({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "qkv_word_search", "arguments": {"query": "xmrb"}},
        })
        self.assertFalse(called["result"]["isError"])
        env = called["result"]["structuredContent"]
        self.assertEqual(env["data"]["items"][0]["parent"], "项目日报")

        # Same authorization guard applies via MCP!
        denied = server.handle_message({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "qkv_clipboard_list", "arguments": {}},
        })
        self.assertTrue(denied["result"]["isError"])
        self.assertEqual(denied["result"]["structuredContent"]["error"]["code"], "POLICY_DENIED")

    def test_cli_subprocess_pure_json_stdout_and_utf8(self):
        root = self.tmp_path / "profile_cli_sub"
        _init_isolated_profile(root)
        env = os.environ.copy()
        env["QUICKKV_DATA_ROOT"] = str(root)
        env["QUICKKV_RUNTIME_DIR"] = str(self.registry_dir)

        proc = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli_main.py"), "search", "xmrb", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # stdout must be 100% pure JSON with Chinese preserved
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["data"]["items"][0]["parent"], "项目日报")

    def test_scenario_a_profile_switch_data_isolation(self):
        """Scenario A: write in profile A -> switch desktop to profile B -> verify strict isolation."""
        root_a = self.tmp_path / "scen_a_prof_a"
        root_b = self.tmp_path / "scen_a_prof_b"
        _init_isolated_profile(root_a, initial_words="- A库初始词条\n")
        _init_isolated_profile(root_b, initial_words="- B库初始词条\n")

        owner_a = _TestIpcOwner(root_a, self.registry_dir, profile_name="资料库A")
        owner_a.start()
        try:
            s_a = execute_command(
                "word.search", {"query": "初始"},
                local_root=str(self.local_root), program_root=str(self.program_root), registry_dir=str(self.registry_dir),
            )
            self.assertTrue(s_a["ok"])
            self.assertEqual(s_a["profile"]["name"], "资料库A")
            self.assertEqual(s_a["data"]["items"][0]["parent"], "A库初始词条")

            add_a = execute_command(
                "word.add", {"parent": "仅属于A库的词条"},
                local_root=str(self.local_root), program_root=str(self.program_root), registry_dir=str(self.registry_dir),
            )
            self.assertTrue(add_a["ok"])
            self.assertEqual(add_a["profile"]["root"], str(root_a.resolve()))
        finally:
            owner_a.stop()

        # Desktop switches to profile B
        owner_b = _TestIpcOwner(root_b, self.registry_dir, profile_name="资料库B")
        owner_b.start()
        try:
            s_b = execute_command(
                "word.search", {"query": "仅属于A库"},
                local_root=str(self.local_root), program_root=str(self.program_root), registry_dir=str(self.registry_dir),
            )
            self.assertTrue(s_b["ok"])
            self.assertEqual(s_b["profile"]["name"], "资料库B")
            self.assertEqual(s_b["data"]["total"], 0)

            add_b = execute_command(
                "word.add", {"parent": "仅属于B库的词条"},
                local_root=str(self.local_root), program_root=str(self.program_root), registry_dir=str(self.registry_dir),
            )
            self.assertTrue(add_b["ok"])
            self.assertEqual(add_b["profile"]["root"], str(root_b.resolve()))
        finally:
            owner_b.stop()

        # Re-verify A and B remain strictly isolated on disk
        check_a = execute_command("word.list", {"limit": 50}, data_root=str(root_a), mode="offline")
        check_b = execute_command("word.list", {"limit": 50}, data_root=str(root_b), mode="offline")
        parents_a = {x["parent"] for x in check_a["data"]["items"]}
        parents_b = {x["parent"] for x in check_b["data"]["items"]}
        self.assertIn("仅属于A库的词条", parents_a)
        self.assertNotIn("仅属于B库的词条", parents_a)
        self.assertIn("仅属于B库的词条", parents_b)
        self.assertNotIn("仅属于A库的词条", parents_b)

    def test_scenario_b_timeout_then_desktop_switch_profile_retry_locks_original_profile(self):
        """Scenario B: timeout in A -> desktop switches to B -> retry with same request_id stays locked to A."""
        root_a = self.tmp_path / "scen_b_prof_a"
        root_b = self.tmp_path / "scen_b_prof_b"
        _init_isolated_profile(root_a, initial_words="- A库基线\n")
        _init_isolated_profile(root_b, initial_words="- B库基线\n")

        req_id = "retry-lock-profile-a-001"
        owner_a = _TestIpcOwner(root_a, self.registry_dir, profile_name="原库A")
        owner_a.start(delay_ms=400)
        try:
            first = execute_command(
                "word.add",
                {"parent": "超时但A库已写入的词条"},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
                request_id=req_id,
                timeout_ms=100,
            )
            self.assertFalse(first["ok"])
            self.assertEqual(first["error"]["code"], "IPC_TIMEOUT_UNCERTAIN")
            self.assertEqual(first["error"]["details"]["locked_data_root"], str(root_a.resolve()))
            # Let A finish writing and committing its WAL idempotency record
            time.sleep(0.55)
        finally:
            owner_a.stop()

        # Now desktop switches to B!
        owner_b = _TestIpcOwner(root_b, self.registry_dir, profile_name="新库B")
        owner_b.start()
        try:
            # Retry with the SAME request_id and NO --profile: MUST lock back to A, NOT follow B!
            retry = execute_command(
                "word.add",
                {"parent": "超时但A库已写入的词条"},
                local_root=str(self.local_root),
                program_root=str(self.program_root),
                registry_dir=str(self.registry_dir),
                request_id=req_id,
                timeout_ms=3000,
            )
            self.assertTrue(retry["ok"], retry)
            self.assertTrue(retry.get("idempotent_replay"))
            self.assertEqual(retry["profile"]["root"], str(root_a.resolve()))
            self.assertEqual(retry["profile"]["resolution"], "request_id_locked")

            # Explicitly trying to redirect the same request_id to B must be rejected!
            mismatch = execute_command(
                "word.add",
                {"parent": "超时但A库已写入的词条"},
                data_root=str(root_b),
                registry_dir=str(self.registry_dir),
                request_id=req_id,
            )
            self.assertFalse(mismatch["ok"])
            self.assertEqual(mismatch["error"]["code"], "TARGET_PROFILE_MISMATCH")
            self.assertIs(mismatch["error"]["mutated"], False)

            # Confirm B was NOT polluted and A has exactly 1 copy
            b_list = execute_command("word.list", {"limit": 50}, data_root=str(root_b), mode="ipc")
            self.assertFalse(any(x["parent"] == "超时但A库已写入的词条" for x in b_list["data"]["items"]))
        finally:
            owner_b.stop()

        a_list = execute_command("word.list", {"limit": 50}, data_root=str(root_a), mode="offline")
        self.assertEqual(sum(1 for x in a_list["data"]["items"] if x["parent"] == "超时但A库已写入的词条"), 1)

    def test_scenario_c_wal_idempotency_crash_restart_and_ledger_write_failure(self):
        """Scenario C: crash between write & ledger commit, and ledger persistence failures return outcome_unknown."""
        from unittest import mock
        from app.idempotency import IdempotencyLedger, compute_args_fingerprint

        root = self.tmp_path / "scen_c_wal"
        paths = _init_isolated_profile(root, initial_words="- 原有词条\n")
        ledger_path = Path(paths.user_data_dir) / ".cli_idempotency.json"

        # 1. Simulate a crashed process that left an in_progress WAL intent on disk
        req_crash = "wal-crash-req-001"
        args_crash = {"parent": "崩溃遗留词条"}
        ledger1 = IdempotencyLedger(file_path=ledger_path)
        self.assertIsNone(ledger1.begin(req_crash, "word.add", args_crash, data_root=str(root)))
        # Process exits/crashes without calling complete()!
        # Fresh invocation loads WAL -> MUST block re-execution with REQUEST_OUTCOME_UNKNOWN!
        after_restart = execute_command(
            "word.add",
            args_crash,
            data_root=str(root),
            mode="offline",
            request_id=req_crash,
        )
        self.assertFalse(after_restart["ok"])
        self.assertEqual(after_restart["error"]["code"], "REQUEST_OUTCOME_UNKNOWN")
        self.assertEqual(after_restart["error"]["mutated"], "unknown")
        self.assertTrue(after_restart["error"]["state_uncertain"])
        self.assertEqual(envelope_exit_code(after_restart), 4)

        # 2. Simulate WAL write failure BEFORE mutation -> mutation must NOT happen (mutated=False)
        with mock.patch.object(IdempotencyLedger, "_save_strict", side_effect=OSError("disk full")):
            fail_before = execute_command(
                "word.add",
                {"parent": "不得写入词条"},
                data_root=str(root),
                mode="offline",
                request_id="wal-fail-before-001",
            )
        self.assertFalse(fail_before["ok"])
        self.assertEqual(fail_before["error"]["code"], "STORAGE_ERROR")
        self.assertIs(fail_before["error"]["mutated"], False)
        listed = execute_command("word.list", {"limit": 50}, data_root=str(root), mode="offline")
        self.assertFalse(any(x["parent"] == "不得写入词条" for x in listed["data"]["items"]))

        # 3. Simulate WAL write succeeding on begin(), then FAILING on complete() after mutation
        orig_save = IdempotencyLedger._save_strict
        calls = {"n": 0}

        def _fail_second_save(self_ledger):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated io error on complete")
            return orig_save(self_ledger)

        with mock.patch.object(IdempotencyLedger, "_save_strict", new=_fail_second_save):
            fail_after = execute_command(
                "word.add",
                {"parent": "终态落盘失败词条"},
                data_root=str(root),
                mode="offline",
                request_id="wal-fail-after-001",
            )
        self.assertFalse(fail_after["ok"])
        self.assertEqual(fail_after["error"]["code"], "IDEMPOTENCY_PERSIST_FAILED")
        self.assertEqual(fail_after["error"]["mutated"], "unknown")
        self.assertTrue(fail_after["error"]["state_uncertain"])

        # Subsequent retry with the same ID must be blocked (never duplicate!)
        retry_after = execute_command(
            "word.add",
            {"parent": "终态落盘失败词条"},
            data_root=str(root),
            mode="offline",
            request_id="wal-fail-after-001",
        )
        self.assertFalse(retry_after["ok"])
        self.assertEqual(retry_after["error"]["code"], "REQUEST_OUTCOME_UNKNOWN")
        listed2 = execute_command("word.list", {"limit": 50}, data_root=str(root), mode="offline")
        self.assertEqual(sum(1 for x in listed2["data"]["items"] if x["parent"] == "终态落盘失败词条"), 1)

    def test_scenario_d_human_confirmation_enforced_across_cli_call_and_mcp(self):
        """Scenario D: --yes cannot bypass human approval across CLI, `qkv call`, and MCP; non-TTY cannot self-approve."""
        from app.confirmations import ConfirmationStore

        root = self.tmp_path / "scen_d_confirm"
        paths = _init_isolated_profile(root, initial_words="- 待删词条一\n- 待删词条二\n")
        listed = execute_command("word.list", {}, data_root=str(root), mode="offline")
        id1 = next(x["entry_id"] for x in listed["data"]["items"] if x["parent"] == "待删词条一")
        id2 = next(x["entry_id"] for x in listed["data"]["items"] if x["parent"] == "待删词条二")

        # 1. MCP tool list must NEVER expose an approval tool
        server = McpServer(default_mode="offline", data_root=str(root))
        tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertFalse(any("confirm" in name and "approve" in name for name in tool_names))

        # 2. AI trying to delete via MCP with yes=True is blocked and receives preview + confirmation_id
        batch_args = {"operations": [{"action": "delete", "entry_id": id1}, {"action": "delete", "entry_id": id2}], "yes": True}
        mcp_preview = server.handle_message({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "qkv_word_batch", "arguments": batch_args},
        })
        self.assertTrue(mcp_preview["result"]["isError"])
        env = mcp_preview["result"]["structuredContent"]
        self.assertEqual(env["error"]["code"], "USER_CONFIRMATION_REQUIRED")
        self.assertIs(env["error"]["mutated"], False)
        cid = env["error"]["details"]["confirmation_id"]
        self.assertIn("2", env["error"]["details"]["impact_summary"])

        # 3. `qkv call` with yes=True is equally blocked
        cli_env = os.environ.copy()
        cli_env["QUICKKV_DATA_ROOT"] = str(root)
        cli_env["QUICKKV_RUNTIME_DIR"] = str(self.registry_dir)
        call_proc = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli_main.py"), "call", "clipboard.clear", "--args-json", '{"yes": true}', "--json"],
            capture_output=True, text=True, encoding="utf-8", env=cli_env, timeout=15,
        )
        self.assertEqual(call_proc.returncode, 6)
        self.assertEqual(json.loads(call_proc.stdout)["error"]["code"], "USER_CONFIRMATION_REQUIRED")

        # 4. Non-TTY AI pipe trying to self-approve via `qkv confirm approve` is denied!
        self_approve = subprocess.run(
            [sys.executable, str(SRC_ROOT / "cli_main.py"), "confirm", "approve", cid, "--json"],
            input="APPROVE\n",
            capture_output=True, text=True, encoding="utf-8", env=cli_env, timeout=15,
        )
        self.assertEqual(self_approve.returncode, 6)
        self.assertEqual(json.loads(self_approve.stdout)["error"]["code"], "POLICY_DENIED")

        # 5. AI trying to self-enable unattended destructive via config.set is denied!
        escalate = execute_command("config.set", {"key": "cli_allow_unattended_destructive", "value": True}, data_root=str(root), mode="offline")
        self.assertFalse(escalate["ok"])
        self.assertEqual(escalate["error"]["code"], "POLICY_DENIED")

        # 6. User actually approves cid via desktop UI
        cstore = ConfirmationStore(Path(paths.user_data_dir) / ".cli_confirmations.json")
        cstore.approve_by_user(cid, approver="desktop_ui")

        # Misusing approved cid on different parameters/op is rejected!
        misuse = server.handle_message({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "qkv_clipboard_clear", "arguments": {"confirmation_id": cid}},
        })
        self.assertTrue(misuse["result"]["isError"])
        self.assertEqual(misuse["result"]["structuredContent"]["error"]["code"], "POLICY_DENIED")

        # Calling exact approved MCP batch with confirmation_id succeeds!
        exec_ok = server.handle_message({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "qkv_word_batch", "arguments": {**batch_args, "confirmation_id": cid}},
        })
        self.assertFalse(exec_ok["result"]["isError"], exec_ok)
        self.assertEqual(exec_ok["result"]["structuredContent"]["data"]["total"], 2)

        # Replaying the same consumed confirmation_id is rejected!
        replay_cid = server.handle_message({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "qkv_word_batch", "arguments": {**batch_args, "confirmation_id": cid}},
        })
        self.assertTrue(replay_cid["result"]["isError"])
        self.assertEqual(replay_cid["result"]["structuredContent"]["error"]["code"], "POLICY_DENIED")

    def test_tty_confirmation_disabled_by_default_even_with_real_tty(self):
        """Even if an agent spawns a pseudo-TTY (isatty()=True), TTY approval is denied unless user opted in."""
        from types import SimpleNamespace
        from unittest import mock
        from app.confirmations import ConfirmationStore
        import cli_main

        root = self.tmp_path / "tty_gate"
        paths = _init_isolated_profile(root, initial_words="- 测试\n")
        cstore = ConfirmationStore(Path(paths.user_data_dir) / ".cli_confirmations.json")
        rec = cstore.create_pending(op="clipboard.clear", args={}, data_root=str(root), impact_summary="清空剪贴板")
        cid = rec["confirmation_id"]

        # AI cannot enable cli_allow_tty_confirm via config.set
        esc = execute_command("config.set", {"key": "cli_allow_tty_confirm", "value": True}, data_root=str(root), mode="offline")
        self.assertFalse(esc["ok"])
        self.assertEqual(esc["error"]["code"], "POLICY_DENIED")

        class _FakeTty(io.StringIO):
            def isatty(self):
                return True

        ns = SimpleNamespace(profile=None, data_root=str(root), action="approve", confirmation_id=cid)
        # Default: allow_tty_confirm=False -> DENIED even with real TTY!
        with mock.patch.object(sys, "stdin", _FakeTty("APPROVE\n")), mock.patch.object(sys, "stdout", _FakeTty()):
            denied = cli_main._run_human_confirm_command(ns)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], "POLICY_DENIED")
        self.assertEqual(cstore.get(cid)["status"], "pending")

        # After user explicitly enables allow_tty_confirm = True in config.ini -> real TTY succeeds
        Path(paths.config_file).write_text("[CLI]\nenabled = True\nallow_tty_confirm = True\n", encoding="utf-8")
        with mock.patch.object(sys, "stdin", _FakeTty("APPROVE\n")), mock.patch.object(sys, "stdout", _FakeTty()):
            ok = cli_main._run_human_confirm_command(ns)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(cstore.get(cid)["status"], "approved")

    def test_wal_eviction_of_outcome_unknown_and_retry_ttl_expiry(self):
        """Evicted outcome_unknown and expired completed requests must NEVER execute as fresh writes."""
        from app.idempotency import IdempotencyLedger

        root = self.tmp_path / "wal_evict"
        paths = _init_isolated_profile(root, initial_words="- 基线\n")
        ledger_path = Path(paths.user_data_dir) / ".cli_idempotency.json"

        # 1. Eviction prefers dropping completed before outcome_unknown, and records tombstones for both
        ledger = IdempotencyLedger(max_entries=2, retry_ttl_seconds=60, file_path=ledger_path)
        t0 = 1000000.0
        # req_c1 completed
        self.assertIsNone(ledger.begin("req-c1", "word.add", {"parent": "C1"}, data_root=str(root), now=t0))
        ledger.complete("req-c1", "word.add", {"parent": "C1"}, {"ok": True, "data": {"n": 1}}, data_root=str(root), now=t0)
        # req_u1 left in_progress (simulates crash)
        self.assertIsNone(ledger.begin("req-u1", "word.add", {"parent": "U1"}, data_root=str(root), now=t0 + 1))

        # Reload simulates restart -> req-u1 becomes outcome_unknown
        ledger2 = IdempotencyLedger(max_entries=2, retry_ttl_seconds=60, file_path=ledger_path)
        # Adding req-u2 should evict req-c1 (completed) FIRST, keeping req-u1 (outcome_unknown)!
        self.assertIsNone(ledger2.begin("req-u2", "word.add", {"parent": "U2"}, data_root=str(root), now=t0 + 2))
        # Now force req-u1 itself to be evicted by adding req-u3 (restart first so req-u2 is also outcome_unknown)
        ledger3 = IdempotencyLedger(max_entries=2, retry_ttl_seconds=60, file_path=ledger_path)
        self.assertIsNone(ledger3.begin("req-u3", "word.add", {"parent": "U3"}, data_root=str(root), now=t0 + 3))

        # Reload fresh ledger and retry the EVICTED outcome_unknown req-u1 -> MUST fail with REQUEST_OUTCOME_UNKNOWN!
        ledger4 = IdempotencyLedger(max_entries=2, retry_ttl_seconds=60, file_path=ledger_path)
        with self.assertRaises(AppError) as ctx_u1:
            ledger4.begin("req-u1", "word.add", {"parent": "U1"}, data_root=str(root), now=t0 + 10)
        self.assertEqual(ctx_u1.exception.code, "REQUEST_OUTCOME_UNKNOWN")
        self.assertEqual(ctx_u1.exception.mutated, "unknown")
        self.assertTrue(ctx_u1.exception.state_uncertain)
        self.assertTrue(ctx_u1.exception.details.get("evicted"))

        # Retry evicted completed req-c1 -> MUST fail with REQUEST_RETRY_EXPIRED (never re-execute as fresh!)
        with self.assertRaises(AppError) as ctx_c1:
            ledger4.begin("req-c1", "word.add", {"parent": "C1"}, data_root=str(root), now=t0 + 10)
        self.assertEqual(ctx_c1.exception.code, "REQUEST_RETRY_EXPIRED")
        self.assertTrue(ctx_c1.exception.details.get("evicted"))

        # 2. Completed entry past retry_ttl_seconds -> REQUEST_RETRY_EXPIRED
        ledger_ttl = IdempotencyLedger(max_entries=4, retry_ttl_seconds=60, file_path=self.tmp_path / "ttl.json")
        self.assertIsNone(ledger_ttl.begin("req-ttl", "word.add", {"parent": "TTL"}, data_root=str(root), now=t0))
        ledger_ttl.complete("req-ttl", "word.add", {"parent": "TTL"}, {"ok": True}, data_root=str(root), now=t0)
        # Within TTL -> replays cleanly
        replayed = ledger_ttl.begin("req-ttl", "word.add", {"parent": "TTL"}, data_root=str(root), now=t0 + 30)
        self.assertTrue(replayed["idempotent_replay"])
        # Past TTL -> refuses replay/re-execution
        with self.assertRaises(AppError) as ctx_ttl:
            ledger_ttl.begin("req-ttl", "word.add", {"parent": "TTL"}, data_root=str(root), now=t0 + 61)
        self.assertEqual(ctx_ttl.exception.code, "REQUEST_RETRY_EXPIRED")

        # 3. Client is_retry=True safety net when ledger has no record at all -> refuses fresh write!
        with self.assertRaises(AppError) as ctx_missing:
            ledger_ttl.begin("req-completely-evicted", "word.add", {"parent": "X"}, data_root=str(root), is_retry=True, now=t0 + 100)
        self.assertEqual(ctx_missing.exception.code, "REQUEST_RETRY_EXPIRED")
        self.assertEqual(ctx_missing.exception.mutated, "unknown")

    def test_tracked_paste_status_keys_sent_cancelled_failed_and_continuous_submit(self):
        """Verify output.paste, continuous.draft.submit, and output.paste_status share exact outcome tracking."""
        import types
        from unittest import mock
        from tests.test_word_source_data_safety import main_controller_module

        root = self.tmp_path / "paste_status"
        paths = _init_isolated_profile(root, initial_words="- 落字测试文本\n")
        Path(paths.config_file).write_text("[CLI]\nenabled = True\nallow_paste_injection = True\n", encoding="utf-8")

        from core.settings import SettingsManager
        from core.ranking_state import RankingStateManager
        from core.template_renderer import TemplateRenderer
        from core.word_manager import WordManager

        settings = SettingsManager(paths.config_file, word_file=paths.word_file)
        ranking = RankingStateManager(paths.ranking_state_file)
        renderer = TemplateRenderer()
        wm = WordManager(settings, ranking, paths=paths)
        draft_text = {"value": "连续联想草稿正文"}

        class _FakeDraftEdit:
            def toPlainText(self):
                return draft_text["value"]
            def clear(self):
                draft_text["value"] = ""

        state = {"foreground": 1001, "pid": 555, "seq": 10, "worker_exit": 0, "worker_launch_ok": True}

        def _fake_perform_paste_now(self_ctrl, req):
            if not state["worker_launch_ok"]:
                return None
            proc = mock.Mock()
            proc.poll.return_value = state["worker_exit"]
            return proc

        user32 = mock.Mock()
        user32.IsWindow.return_value = 1
        user32.GetClipboardSequenceNumber.side_effect = lambda: state["seq"]
        user32.GetClassNameW.side_effect = lambda hwnd, buf, size: None

        controller = types.SimpleNamespace(
            settings=settings,
            word_manager=wm,
            ranking_state=ranking,
            template_renderer=renderer,
            _composition_store=None,
            pending_paste_request=None,
            pending_paste_timer=mock.Mock(),
            quickkv_pid=999999,
            popup_paste_grace_ms=0,
            shortcut_paste_grace_ms=0,
            paste_timeout_ms=50,
            ignore_next_clipboard_change=False,
            last_popup_target_hwnd=0,
            user32=user32,
            popup=types.SimpleNamespace(continuous_editor=types.SimpleNamespace(editor=_FakeDraftEdit())),
            _get_foreground_hwnd=lambda: state["foreground"],
            _is_quickkv_foreground=lambda hwnd: False,
            _get_window_process_id=lambda hwnd: state["pid"] if hwnd == 1001 else 0,
            _get_pressed_modifiers=lambda: [],
            _verify_paste_clipboard=lambda expected: state["seq"],
            record_entry_usage=mock.Mock(),
        )
        for name in ("schedule_paste", "_poll_pending_paste", "_finish_pending_paste", "_cancel_pending_paste"):
            setattr(controller, name, types.MethodType(getattr(main_controller_module.MainController, name), controller))
        controller.perform_paste_now = types.MethodType(_fake_perform_paste_now, controller)

        ctx = AppContext.create_online(controller, profile=Profile(root, "落字库", "测试目录"))
        disp = build_default_dispatcher()

        # Case 1: Target stays foreground -> keys_sent (and target_confirmed=False, never claims text_written)
        with mock.patch("pyperclip.copy"):
            res1 = disp.dispatch(ctx, "output.paste", {"text": "落字测试文本", "target_hwnd": 1001, "allow_inject": True})
        self.assertTrue(res1["ok"], res1)
        op1 = res1["data"]["operation_id"]
        self.assertEqual(res1["data"]["status"], "pending")
        self.assertFalse(res1["data"]["target_confirmed"])
        # Advance controller timer ticks: 2 stable hits -> spawn worker -> worker exits 0
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        st1 = disp.dispatch(ctx, "output.paste_status", {"operation_id": op1})
        self.assertTrue(st1["ok"], st1)
        self.assertEqual(st1["data"]["status"], "keys_sent")
        self.assertTrue(st1["data"]["terminal"])
        self.assertFalse(st1["data"]["target_confirmed"])
        self.assertEqual(st1["data"]["delivery_guarantee"], "keys_sent_only")

        # Case 2: Target loses focus before send -> cancelled with target_window_lost_focus (and continuous draft preserved!)
        state["foreground"] = 2002  # switched away from target 1001!
        with mock.patch("pyperclip.copy"):
            res2 = disp.dispatch(
                ctx,
                "continuous.draft.submit",
                {"target_hwnd": 1001, "allow_inject": True, "clear_after_submit": True},
            )
        self.assertTrue(res2["ok"], res2)
        op2 = res2["data"]["operation_id"]
        # Force timeout past paste_timeout_ms while foreground != target_hwnd
        controller.pending_paste_request["started"] -= 1.0
        controller._poll_pending_paste()
        st2 = disp.dispatch(ctx, "output.paste_status", {"operation_id": op2})
        self.assertTrue(st2["ok"], st2)
        self.assertEqual(st2["data"]["status"], "cancelled")
        self.assertEqual(st2["data"]["reason"], "target_window_lost_focus")
        self.assertEqual(st2["data"]["origin"], "cli_continuous_submit")
        # Draft MUST NOT be cleared when cancelled!
        self.assertEqual(draft_text["value"], "连续联想草稿正文")

        # Case 3: Paste worker reports SendInput failure (exit code 3) -> failed with send_input_failed
        state["foreground"] = 1001
        state["worker_exit"] = 3
        with mock.patch("pyperclip.copy"):
            res3 = disp.dispatch(ctx, "output.paste", {"text": "落字失败测试", "target_hwnd": 1001, "allow_inject": True})
        op3 = res3["data"]["operation_id"]
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        st3 = disp.dispatch(ctx, "output.paste_status", {"operation_id": op3})
        self.assertEqual(st3["data"]["status"], "failed")
        self.assertEqual(st3["data"]["reason"], "send_input_failed")
        self.assertEqual(st3["data"]["exit_code"], 3)

        # Case 4: Continuous submit succeeds (exit code 0) -> keys_sent AND draft cleared
        state["worker_exit"] = 0
        with mock.patch("pyperclip.copy"):
            res4 = disp.dispatch(
                ctx,
                "continuous.draft.submit",
                {"target_hwnd": 1001, "allow_inject": True, "clear_after_submit": True},
            )
        op4 = res4["data"]["operation_id"]
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        st4 = disp.dispatch(ctx, "output.paste_status", {"operation_id": op4})
        self.assertEqual(st4["data"]["status"], "keys_sent")
        self.assertEqual(draft_text["value"], "")

        # Case 5: PasteGuard cancels on focus loss at exact send instant (exit code 22)
        state["worker_exit"] = 22
        with mock.patch("pyperclip.copy"):
            res5 = disp.dispatch(ctx, "output.paste", {"text": "瞬间失焦测试", "target_hwnd": 1001, "allow_inject": True})
        op5 = res5["data"]["operation_id"]
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        controller._poll_pending_paste()
        st5 = disp.dispatch(ctx, "output.paste_status", {"operation_id": op5})
        self.assertEqual(st5["data"]["status"], "cancelled")
        self.assertEqual(st5["data"]["reason"], "target_window_lost_focus")
        self.assertEqual(st5["data"]["exit_code"], 22)

    def test_comp_option_and_group_cli_routing_add_update_delete(self):
        """Regression test for `comp option add/update/delete` & `comp group get/update/delete` CLI routing."""
        from app.confirmations import ConfirmationStore
        import cli_main

        root = self.tmp_path / "comp_cli_routing"
        paths = _init_isolated_profile(root, initial_words="- 初始\n")

        def _invoke(*argv):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = cli_main.run_cli(list(argv))
            return rc, json.loads(buf.getvalue())

        # Create a group
        rc, created = _invoke("--json", "--data-root", str(root), "--mode", "offline", "comp", "group", "create", "状态组")
        self.assertEqual(rc, 0, created)
        gid = created["data"]["group"]["id"]

        # comp group get & update (previously broken by dest="group" collision!)
        rc, got = _invoke("--json", "--data-root", str(root), "--mode", "offline", "comp", "group", "get", gid)
        self.assertEqual(rc, 0, got)
        self.assertEqual(got["data"]["id"], gid)

        rc, gupd = _invoke("comp", "group", "update", gid, "--name", "状态词组", "--data-root", str(root), "--mode", "offline", "--json")
        self.assertEqual(rc, 0, gupd)
        self.assertEqual(gupd["data"]["group"]["name"], "状态词组")

        # Exact reproducer: qkv --json --data-root <dir> --mode offline comp option add <group_id> "示例词条"
        rc, opt_add = _invoke("--json", "--data-root", str(root), "--mode", "offline", "comp", "option", "add", gid, "示例词条", "--definition", "初始定义")
        self.assertEqual(rc, 0, opt_add)
        oid = opt_add["data"]["option"]["id"]
        self.assertEqual(opt_add["data"]["option"]["text"], "示例词条")
        self.assertIn("- 示例词条", Path(paths.composition_library).read_text(encoding="utf-8"))

        # Trailing global flags with comp option update
        rc, opt_upd = _invoke(
            "comp", "option", "update", gid, oid,
            "--text", "修订词条", "--definition", "新定义",
            "--data-root", str(root), "--mode", "offline", "--json",
        )
        self.assertEqual(rc, 0, opt_upd)
        self.assertEqual(opt_upd["data"]["option"]["text"], "修订词条")
        self.assertEqual(opt_upd["data"]["option"]["definition"], "新定义")
        self.assertIn("- 修订词条", Path(paths.composition_library).read_text(encoding="utf-8"))

        # comp option delete --dry-run, then human-approved delete
        rc, opt_dry = _invoke("comp", "option", "delete", gid, oid, "--dry-run", "--data-root", str(root), "--mode", "offline", "--json")
        self.assertEqual(rc, 0, opt_dry)
        self.assertTrue(opt_dry["data"]["dry_run"])

        rc, opt_req = _invoke("comp", "option", "delete", gid, oid, "--yes", "--data-root", str(root), "--mode", "offline", "--json")
        self.assertEqual(rc, 6, opt_req)
        cid = opt_req["error"]["details"]["confirmation_id"]
        ConfirmationStore(Path(paths.user_data_dir) / ".cli_confirmations.json").approve_by_user(cid, approver="tray_ui")

        rc, opt_del = _invoke("comp", "option", "delete", gid, oid, "--confirm-id", cid, "--data-root", str(root), "--mode", "offline", "--json")
        self.assertEqual(rc, 0, opt_del)
        self.assertTrue(opt_del["data"]["deleted"])

        # Real subprocess check for exact reproducer command
        cli_py = str(SRC_ROOT / "cli_main.py")
        proc = subprocess.run(
            [sys.executable, cli_py, "--json", "--data-root", str(root), "--mode", "offline", "comp", "option", "add", gid, "子进程词条"],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        sub_out = json.loads(proc.stdout)
        self.assertTrue(sub_out["ok"])
        self.assertEqual(sub_out["data"]["option"]["text"], "子进程词条")

    def test_comp_option_batch_add_and_catalog_apply(self):
        """Verify comp.option.batch_add atomic publish and comp.catalog.apply declarative idempotency & rollback."""
        from app.confirmations import ConfirmationStore
        import cli_main

        root = self.tmp_path / "comp_batch_apply"
        paths = _init_isolated_profile(root, initial_words="- 基线\n")

        def _invoke(*argv, stdin_text=None):
            buf = io.StringIO()
            patches = [mock.patch.object(sys, "stdout", buf)]
            if stdin_text is not None:
                patches.append(mock.patch.object(sys, "stdin", io.StringIO(stdin_text)))
            with patches[0]:
                if len(patches) > 1:
                    with patches[1]:
                        rc = cli_main.run_cli(list(argv))
                else:
                    rc = cli_main.run_cli(list(argv))
            return rc, json.loads(buf.getvalue())

        # 1. comp.option.batch_add with category + parent resolution by name + dry-run + skip-duplicates
        rc, grp = _invoke("comp", "group", "create", "批量组", "--data-root", str(root), "--mode", "offline", "--json")
        self.assertEqual(rc, 0, grp)
        gid = grp["data"]["group"]["id"]

        batch_payload = json.dumps([
            {"text": "核心分类", "category": True},
            {"text": "词条甲", "parent": "核心分类", "definition": "甲定义"},
            "词条乙",
            "词条丙",
        ], ensure_ascii=False)
        rc, dry = _invoke("comp", "option", "batch-add", gid, "--stdin", "--dry-run", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=batch_payload)
        self.assertEqual(rc, 0, dry)
        self.assertTrue(dry["data"]["dry_run"])
        self.assertEqual(dry["data"]["added_count"], 4)
        self.assertFalse(Path(paths.composition_library).exists())

        rc, added = _invoke("comp", "option", "batch-add", gid, "--stdin", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=batch_payload)
        self.assertEqual(rc, 0, added)
        self.assertEqual(added["data"]["added_count"], 4)
        self.assertEqual(added["data"]["published_words_count"], 3)
        lib_text = Path(paths.composition_library).read_text(encoding="utf-8")
        for word in ("词条甲", "词条乙", "词条丙"):
            self.assertIn(f"- {word}", lib_text)

        # Re-add with --skip-duplicates skips all 4
        rc, skipped = _invoke("comp", "option", "batch-add", gid, "--stdin", "--skip-duplicates", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=batch_payload)
        self.assertEqual(rc, 0, skipped)
        self.assertEqual(skipped["data"]["added_count"], 0)
        self.assertEqual(skipped["data"]["skipped_count"], 4)

        # 2. Declarative comp.catalog.apply with cross-group name refs, dry-run, idempotent re-apply, and rollback
        manifest = {
            "groups": [
                {"name": "前缀A", "options": ["甲前", "乙前"]},
                {"name": "前缀B", "options": ["丙前"]},
                {"name": "前缀C", "options": ["丁前"]},
                {
                    "name": "主词组",
                    "prefixes": ["前缀A", "前缀B", "前缀C"],
                    "options": [
                        {"text": "一级类", "category": True},
                        {"text": "核心主词", "parent": "一级类", "definition": "主词说明"},
                        "辅助主词",
                    ],
                },
            ],
            "modules": [
                {"name": "知识库模块", "groups": ["前缀A", "前缀B", "前缀C", "主词组"], "select": True}
            ],
        }
        manifest_str = json.dumps(manifest, ensure_ascii=False)

        rc, preview = _invoke("comp", "catalog", "apply", "--stdin", "--dry-run", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=manifest_str)
        self.assertEqual(rc, 0, preview)
        self.assertTrue(preview["data"]["dry_run"])
        self.assertTrue(preview["data"]["has_changes"])
        self.assertEqual(preview["data"]["summary"]["groups_created"], 4)
        self.assertEqual(preview["data"]["summary"]["modules_created"], 1)

        rc, applied = _invoke("comp", "catalog", "apply", "--stdin", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=manifest_str)
        self.assertEqual(rc, 0, applied)
        self.assertTrue(applied["data"]["applied"])
        self.assertTrue(applied["data"]["has_changes"])
        self.assertEqual(applied["data"]["summary"]["groups_created"], 4)

        # Idempotent re-apply -> zero changes!
        rc, reapplied = _invoke("comp", "catalog", "apply", "--stdin", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=manifest_str)
        self.assertEqual(rc, 0, reapplied)
        self.assertFalse(reapplied["data"]["has_changes"])
        self.assertEqual(reapplied["data"]["summary"]["groups_created"], 0)
        self.assertEqual(reapplied["data"]["summary"]["groups_updated"], 0)
        self.assertEqual(reapplied["data"]["summary"]["options_created"], 0)

        # Invalid manifest (self-referencing prefix) -> atomic rollback, mutated=False, catalog untouched!
        bad_manifest = json.dumps({
            "groups": [{"name": "坏组", "prefixes": ["坏组"], "options": ["绝不落盘词"]}],
        }, ensure_ascii=False)
        rc, bad_res = _invoke("comp", "catalog", "apply", "--stdin", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=bad_manifest)
        self.assertEqual(rc, 2, bad_res)
        self.assertFalse(bad_res["error"]["mutated"])
        self.assertNotIn("绝不落盘词", Path(paths.composition_library).read_text(encoding="utf-8"))

        # Prune mode requires human confirmation before deleting omitted group/options
        rc, prune_gate = _invoke("comp", "catalog", "apply", "--stdin", "--prune", "--yes", "--data-root", str(root), "--mode", "offline", "--json", stdin_text=manifest_str)
        self.assertEqual(rc, 6, prune_gate)
        self.assertEqual(prune_gate["error"]["code"], "USER_CONFIRMATION_REQUIRED")
        cid = prune_gate["error"]["details"]["confirmation_id"]
        ConfirmationStore(Path(paths.user_data_dir) / ".cli_confirmations.json").approve_by_user(cid, approver="tray_ui")
        rc, pruned = _invoke("comp", "catalog", "apply", "--stdin", "--prune", "--confirm-id", cid, "--data-root", str(root), "--mode", "offline", "--json", stdin_text=manifest_str)
        self.assertEqual(rc, 0, pruned)
        self.assertEqual(pruned["data"]["summary"]["groups_deleted"], 1)  # 批量组 pruned

    def test_general_cli_batch_jsonl_offline_and_ipc(self):
        """Verify `qkv batch --stdin` executes JSONL/JSON array in one process reusing offline lock or IPC target."""
        import cli_main

        root = self.tmp_path / "cli_batch_test"
        _init_isolated_profile(root, initial_words="- 基线\n")

        jsonl_input = "\n".join([
            json.dumps({"op": "comp.group.create", "args": {"name": "批组1"}}, ensure_ascii=False),
            json.dumps({"op": "comp.group.create", "args": {"name": "批组2"}}, ensure_ascii=False),
            json.dumps({"op": "comp.group.list", "args": {}}, ensure_ascii=False),
        ]) + "\n"

        buf = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(jsonl_input)), mock.patch.object(sys, "stdout", buf):
            rc = cli_main.run_cli(["batch", "--stdin", "--data-root", str(root), "--mode", "offline", "--json"])
        self.assertEqual(rc, 0, buf.getvalue())
        res = json.loads(buf.getvalue())
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["total"], 3)
        self.assertEqual(res["data"]["succeeded"], 3)
        self.assertEqual(res["data"]["failed"], 0)
        names = [g["name"] for g in res["data"]["results"][2]["data"]["items"]]
        self.assertIn("批组1", names)
        self.assertIn("批组2", names)

        # --stop-on-error stops immediately on first error and returns non-zero exit code
        err_jsonl = "\n".join([
            json.dumps({"op": "comp.group.get", "args": {"group": "不存在的组"}}, ensure_ascii=False),
            json.dumps({"op": "comp.group.create", "args": {"name": "不该创建"}}, ensure_ascii=False),
        ]) + "\n"
        buf2 = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(err_jsonl)), mock.patch.object(sys, "stdout", buf2):
            rc2 = cli_main.run_cli(["batch", "--stdin", "--stop-on-error", "--data-root", str(root), "--mode", "offline", "--json"])
        self.assertNotEqual(rc2, 0)
        res2 = json.loads(buf2.getvalue())
        self.assertFalse(res2["ok"])
        self.assertTrue(res2["error"]["details"]["stopped_early"])
        self.assertEqual(res2["error"]["details"]["executed"], 1)

        # Online IPC batch reuse via real _TestIpcOwner
        owner = _TestIpcOwner(root, self.registry_dir, profile_name="批处理IPC库")
        owner.start()
        try:
            from cli.client import execute_batch
            ipc_res = execute_batch(
                [
                    {"op": "comp.group.list", "args": {}},
                    {"op": "word.search", "args": {"query": "基线"}},
                ],
                mode="ipc",
                data_root=str(root),
                registry_dir=str(self.registry_dir),
            )
            self.assertTrue(ipc_res["ok"], ipc_res)
            self.assertEqual(ipc_res["mode"], "ipc")
            self.assertEqual(ipc_res["data"]["succeeded"], 2)

            # Read-only mode blocks mutating ops even over live IPC!
            ro_ipc = execute_batch(
                [
                    {"op": "comp.group.list", "args": {}},
                    {"op": "comp.group.create", "args": {"name": "IPC禁止写入"}},
                ],
                mode="ipc",
                data_root=str(root),
                read_only=True,
                registry_dir=str(self.registry_dir),
            )
            self.assertFalse(ro_ipc["ok"])
            self.assertEqual(ro_ipc["error"]["details"]["results"][0]["ok"], True)
            self.assertEqual(ro_ipc["error"]["details"]["results"][1]["ok"], False)
            self.assertEqual(ro_ipc["error"]["details"]["results"][1]["error"]["code"], "POLICY_DENIED")
        finally:
            owner.stop()

    def test_comp_recognize_canonical_prefix_markdown_noise_and_batch_dir(self):
        """Verify prefix_order_canonical / --strict-prefix-order, --kv-only Markdown noise filtering, and --dir --summary-only."""
        import cli_main

        root = self.tmp_path / "comp_rec_enhanced"
        _init_isolated_profile(root, initial_words="- 普通词\n")

        manifest = {
            "groups": [
                {"name": "前缀组A", "options": ["A词"]},
                {"name": "前缀组B", "options": ["B词"]},
                {"name": "前缀组C", "options": ["C词"]},
                {"name": "主词组", "prefixes": ["前缀组A", "前缀组B", "前缀组C"], "options": ["主词"]},
                {"name": "键组", "options": ["状态"]},
            ],
            "modules": [{"name": "测试模块", "groups": ["前缀组A", "前缀组B", "前缀组C", "主词组", "键组"], "select": True}],
        }
        apply_res = execute_command("comp.catalog.apply", {"manifest": manifest}, data_root=str(root), mode="offline")
        self.assertTrue(apply_res["ok"], apply_res)

        # 1. Canonical vs reversed prefix order
        sample_order = "- 状态：A词-B词-C词+主词、C词-B词-A词+主词\n"
        rec_default = execute_command("comp.recognize", {"text": sample_order}, data_root=str(root), mode="offline")
        self.assertTrue(rec_default["ok"], rec_default)
        # Default keeps tolerant auto-attach for both, while flagging prefix_order_canonical=False on reversed one
        tokens_by_lit = {t["literal"]: t for t in rec_default["data"]["auto_attached_tokens"]}
        self.assertTrue(tokens_by_lit["A词-B词-C词+主词"]["prefix_order_canonical"])
        self.assertFalse(tokens_by_lit["C词-B词-A词+主词"]["prefix_order_canonical"])
        self.assertEqual(rec_default["data"]["non_canonical_prefix_count"], 1)

        # With strict_prefix_order=True, reversed order is demoted to needs_confirmation
        rec_strict = execute_command(
            "comp.recognize",
            {"text": sample_order, "strict_prefix_order": True},
            data_root=str(root),
            mode="offline",
        )
        self.assertTrue(rec_strict["ok"], rec_strict)
        attached_lits = [t["literal"] for t in rec_strict["data"]["auto_attached_tokens"]]
        needs_lits = [c["literal"] for c in rec_strict["data"]["needs_confirmation"]]
        self.assertIn("A词-B词-C词+主词", attached_lits)
        self.assertNotIn("C词-B词-A词+主词", attached_lits)
        self.assertIn("C词-B词-A词+主词", needs_lits)

        # 2. Markdown noise filtering (--kv-only & --ignore-markdown)
        noisy_md = (
            "---\n"
            "title: 我的测试笔记\n"
            "author: 测试作者\n"
            "---\n\n"
            "## 第一章：背景说明 <a id=\"sec-1\"></a>\n\n"
            "<a id=\"sec-2\">锚点标题：噪声值</a>\n\n"
            "> 引用标题：引用噪声内容\n\n"
            "| 表格键 | 表格值 |\n"
            "| --- | --- |\n"
            "| 列甲：值甲 | 列乙 |\n\n"
            "```markdown\n"
            "- 代码块键：代码块值\n"
            "```\n\n"
            "这是一段普通叙述正文，里面有 方法甲+方法乙 和 [参考链接](https://example.com) 。\n\n"
            "- 状态：A词-B词-C词+主词\n"
        )
        rec_raw = execute_command("comp.recognize", {"text": noisy_md}, data_root=str(root), mode="offline")
        rec_kv = execute_command("comp.recognize", {"text": noisy_md, "kv_only": True}, data_root=str(root), mode="offline")
        self.assertTrue(rec_raw["ok"] and rec_kv["ok"])
        self.assertGreater(rec_raw["data"]["needs_confirmation_count"], 0)
        # Under kv_only, all frontmatter/headings/anchors/tables/blockquotes/code/prose noise is gone!
        self.assertEqual(rec_kv["data"]["needs_confirmation_count"], 0, rec_kv["data"]["needs_confirmation"])
        kv_attached = [t["literal"] for t in rec_kv["data"]["auto_attached_tokens"]]
        self.assertIn("状态", kv_attached)
        self.assertIn("A词-B词-C词+主词", kv_attached)

        # 3. Batch --dir + --summary-only via CLI
        notes_dir = self.tmp_path / "md_notes"
        (notes_dir / "sub").mkdir(parents=True)
        (notes_dir / "note1.md").write_text(noisy_md, encoding="utf-8")
        (notes_dir / "sub" / "note2.md").write_text("- 状态：C词-B词-A词+主词、未知值\n", encoding="utf-8")

        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = cli_main.run_cli([
                "comp", "recognize",
                "--dir", str(notes_dir),
                "--kv-only", "--strict-prefix-order", "--summary-only",
                "--data-root", str(root), "--mode", "offline", "--json",
            ])
        self.assertEqual(rc, 0, buf.getvalue())
        batch_rec = json.loads(buf.getvalue())
        self.assertTrue(batch_rec["ok"])
        data = batch_rec["data"]
        self.assertTrue(data["batch"])
        self.assertTrue(data["summary_only"])
        self.assertEqual(data["total_files"], 2)
        self.assertIn("A词-B词-C词+主词", data["unique_auto_attached"])
        self.assertIn("C词-B词-A词+主词", data["unique_needs_confirmation"])
        self.assertIn("C词-B词-A词+主词", data["unique_non_canonical_prefix"])
        self.assertIn("未知值", data["unique_needs_confirmation"])
        for f_entry in data["files"]:
            self.assertNotIn("all_candidates", f_entry)

    def test_ergonomics_trailing_flags_expected_params_and_sandbox_env_vars(self):
        """Verify trailing global flags, INVALID_ARGUMENT expected_params, and QKV_DATA_ROOT / QKV_MODE / QKV_READ_ONLY."""
        import cli_main
        from cli.parser import build_parser, hoist_global_flags

        root = self.tmp_path / "sandbox_env"
        _init_isolated_profile(root, initial_words="- 沙箱基线\n")

        # 1. Trailing global flags & ui show --mode disambiguation
        parser = build_parser()
        ns_ui = parser.parse_args(hoist_global_flags(["ui", "show", "--mode", "search", "--data-root", str(root), "--mode", "ipc", "--json"]))
        self.assertEqual(ns_ui.ui_mode, "search")
        self.assertEqual(ns_ui.mode, "ipc")
        self.assertEqual(ns_ui.data_root, str(root))
        self.assertTrue(ns_ui.force_json)

        # 2. INVALID_ARGUMENT includes expected_params (both CLI argparse and handler via qkv call)
        buf_cli_err = io.StringIO()
        with mock.patch.object(sys, "stdout", buf_cli_err):
            rc_err = cli_main.run_cli(["comp", "option", "add", "--json"])
        self.assertEqual(rc_err, 2)
        cli_err = json.loads(buf_cli_err.getvalue())
        self.assertEqual(cli_err["error"]["code"], "INVALID_ARGUMENT")
        self.assertIn("group", cli_err["error"]["details"]["expected_params"])
        self.assertIn("text", cli_err["error"]["details"]["expected_params"])

        call_err = execute_command("comp.option.delete", {"group": "g1"}, data_root=str(root), mode="offline")
        self.assertFalse(call_err["ok"])
        self.assertEqual(call_err["error"]["code"], "INVALID_ARGUMENT")
        self.assertIn("option_id", call_err["error"]["details"]["expected_params"])
        self.assertIn("group", call_err["error"]["details"]["expected_params"])

        # 3. Sandbox environment variables: QKV_DATA_ROOT, QKV_MODE, QKV_READ_ONLY=1
        sandbox_env = {
            "QKV_DATA_ROOT": str(root),
            "QKV_MODE": "offline",
            "QKV_READ_ONLY": "1",
        }
        with mock.patch.dict(os.environ, sandbox_env, clear=False):
            # Read command succeeds and locks to QKV_DATA_ROOT in offline mode without passing --data-root or --mode!
            buf_ro_read = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_ro_read):
                rc_r = cli_main.run_cli(["word", "search", "沙箱", "--json"])
            self.assertEqual(rc_r, 0, buf_ro_read.getvalue())
            read_out = json.loads(buf_ro_read.getvalue())
            self.assertTrue(read_out["ok"])
            self.assertEqual(read_out["mode"], "offline")
            self.assertEqual(Path(read_out["profile"]["root"]).resolve(), root.resolve())
            self.assertEqual(read_out["data"]["total"], 1)

            # Write command is blocked by QKV_READ_ONLY=1 with POLICY_DENIED (exit code 6) and zero mutations!
            buf_ro_write = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_ro_write):
                rc_w = cli_main.run_cli(["comp", "group", "create", "禁止写入组", "--json"])
            self.assertEqual(rc_w, 6, buf_ro_write.getvalue())
            write_out = json.loads(buf_ro_write.getvalue())
            self.assertFalse(write_out["ok"])
            self.assertEqual(write_out["error"]["code"], "POLICY_DENIED")
            self.assertFalse(write_out["error"]["mutated"])

            # Invalid QKV_MODE fails closed with INVALID_ARGUMENT
            with mock.patch.dict(os.environ, {"QKV_MODE": "bogus"}, clear=False):
                bad_mode = execute_command("system.status", {})
            self.assertFalse(bad_mode["ok"])
            self.assertEqual(bad_mode["error"]["code"], "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
