import base64
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.paths import get_system_powershell_path


@unittest.skipUnless(sys.platform == "win32", "Requires Windows PowerShell")
class SecurityMaintenanceTests(unittest.TestCase):
    def test_windows_system_path_ignores_environment(self):
        original = get_system_powershell_path()
        with mock.patch.dict(os.environ, {"PATH": r"Z:\Fixture", "SystemRoot": r"Y:\Fixture"}):
            self.assertEqual(get_system_powershell_path(), original)
        command = base64.b64encode("'QKV fixture'".encode("utf-16-le")).decode("ascii")
        process = subprocess.run(
            [original, "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
            executable=original, creationflags=subprocess.CREATE_NO_WINDOW,
            capture_output=True, timeout=15, check=True,
        )
        self.assertEqual(process.stdout.strip(), b"QKV fixture")

    def test_long_system_directory_and_missing_executable(self):
        directory = "D:\\隔离 目录\\" + "a" * 260

        def get_directory(buffer, capacity):
            if capacity <= len(directory):
                return len(directory) + 1
            buffer.value = directory
            return len(directory)

        get_system_directory = mock.Mock(side_effect=get_directory)
        with (mock.patch("utils.paths.ctypes.WinDLL") as load,
              mock.patch("utils.paths.os.path.isfile", return_value=True) as exists):
            load.return_value.GetSystemDirectoryW = get_system_directory
            expected = os.path.join(directory, "WindowsPowerShell", "v1.0", "powershell.exe")
            self.assertEqual(get_system_powershell_path(), expected)
            self.assertEqual(get_system_directory.call_count, 2)
            exists.assert_called_once_with(expected)
            exists.return_value = False
            with self.assertRaises(FileNotFoundError):
                get_system_powershell_path()

    def test_windows_directory_lookup_error_is_reported(self):
        with (mock.patch("utils.paths.ctypes.WinDLL") as load,
              mock.patch("utils.paths.ctypes.get_last_error", return_value=5)):
            load.return_value.GetSystemDirectoryW.return_value = 0
            with self.assertRaises(OSError) as raised:
                get_system_powershell_path()
            self.assertEqual(raised.exception.winerror, 5)

    def test_both_callers_use_explicit_executable_and_fail_without_fallback(self):
        import main_controller as main
        from services.composition_capture import CompositionCapture

        executable = r"D:\隔离 目录\WindowsPowerShell\v1.0\powershell.exe"
        paste = SimpleNamespace(_paste_commands=main.MainController._paste_commands)
        request = dict(hwnd=41, pid=7, sequence=31, mode=main.PASTE_MODE_CTRL_V)
        capture = SimpleNamespace(process=None)
        for module, call, success, failure in (
            ("main_controller", lambda: main.MainController.perform_paste_now(paste, request), None, None),
            ("services.composition_capture", lambda: CompositionCapture.start_process(capture, 41, 7, 31), True, False),
        ):
            with (self.subTest(module=module),
                  mock.patch(f"{module}.get_system_powershell_path", return_value=executable) as resolve,
                  mock.patch(f"{module}.subprocess.Popen") as launch):
                self.assertIs(call(), launch.return_value if success is None else success)
                args, kwargs = launch.call_args
                self.assertEqual(args[0][:4], [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand"])
                self.assertIn("GetClipboardSequenceNumber", base64.b64decode(args[0][4]).decode("utf-16-le"))
                self.assertEqual(kwargs, dict(executable=executable, creationflags=subprocess.CREATE_NO_WINDOW,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                launch.side_effect = OSError("fixture launch error")
                self.assertIs(call(), failure)
                launch.reset_mock()
                resolve.side_effect = FileNotFoundError()
                self.assertIs(call(), failure)
                launch.assert_not_called()

    def test_match_and_dispatch_keep_data_out_of_debug_output(self):
        from main_controller import MainController
        from services.shortcut_listener import ShortcutListener

        prefix, code, body = "fixture-prefix-", "fixture-key", "fixture-body"
        listener = SimpleNamespace(
            _running=True, suppress_shortcuts=None, last_input_monotonic=0, idle_reset_seconds=10,
            MODIFIER_KEYS=set(), RESET_KEYS=set(), typed_buffer="",
            _normalize_key_to_char=lambda key: key, _trim_buffer=mock.Mock(), sorted_codes=[code],
            shortcut_map={code: {"full_content": body}}, shortcut_matched=mock.Mock(),
        )
        controller = SimpleNamespace(
            _capture_target_hwnd=lambda: 41, is_draft_foreground=lambda hwnd: False,
            shortcut_erase_grace_ms=20, _commit_shortcut_match=mock.Mock(),
        )
        output = io.StringIO()
        with redirect_stdout(output), mock.patch("main_controller.QTimer.singleShot") as schedule:
            for _ in range(2):
                listener.typed_buffer = prefix
                ShortcutListener._on_press(listener, code)
                self.assertEqual(listener.typed_buffer, "")
            MainController.on_shortcut_matched(controller, body, code)
            delay, callback = schedule.call_args.args
            self.assertEqual(delay, 20)
            callback()
            listener._trim_buffer.side_effect = RuntimeError(prefix + code + body)
            ShortcutListener._on_press(listener, code)
        self.assertEqual(listener.typed_buffer, "")
        self.assertEqual(listener.shortcut_matched.emit.call_args_list, [mock.call(body, code)] * 2)
        controller._commit_shortcut_match.assert_called_once_with(body, code, 41)
        logs = output.getvalue()
        self.assertIn("快捷码匹配成功", logs)
        self.assertIn("target_hwnd=41", logs)
        self.assertIn("RuntimeError", logs)
        for value in (prefix, code, body):
            self.assertNotIn(value, logs)
