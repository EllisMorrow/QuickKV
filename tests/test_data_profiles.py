import configparser
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.data_profiles import DATA, LIBRARIES, DataProfiles, ProfileError


class DataProfileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.program = self.root / "program"
        self.program.mkdir()
        self.local = self.root / "Local"
        self.manager = DataProfiles(self.local, self.program)

    def legacy(self):
        path = self.program / LIBRARIES / "词库.md"
        path.parent.mkdir()
        path.write_text("- 例词", encoding="utf-8")
        return path

    def test_silent_initial_profile_shared_by_new_program_entries(self):
        (self.program / DATA).mkdir()
        (self.program / DATA / ".gitkeep").touch()
        self.manager.create("个人")
        initial = self.manager.resolve()
        self.assertEqual(initial.name, "初始配置")
        self.assertEqual(initial.root, self.local / "QuickKV" / "Profiles" / "initial")
        self.manager.rename(initial, "日常")
        second = DataProfiles(self.local, self.root / "new-program")
        self.assertEqual(second.resolve().name, "日常")
        self.assertEqual(second.resolve().root, initial.root)
        self.assertFalse((self.program / LIBRARIES).exists())
        self.assertFalse(self.manager.entry.exists())

    def test_legacy_unchanged_explicit_choice_wins_and_is_per_entry(self):
        old = self.legacy()
        legacy = self.manager.resolve()
        self.assertEqual(legacy.root, self.program)
        self.assertFalse(self.manager.home.exists())
        blank = self.manager.create("空白测试", blank=True)
        self.assertTrue(blank.blank)
        rollback = self.manager.choose(blank)
        self.assertEqual(self.manager.resolve(), blank)
        second = DataProfiles(self.local, self.root / "second")
        self.assertNotEqual(second.resolve(), blank)
        self.assertIn(blank, second.list_profiles())
        self.manager.pin(blank, True)
        initial = second.resolve()
        self.manager.pin(initial, True)
        self.assertEqual({p.root for p in self.manager.pinned()}, {blank.root, initial.root})
        rollback()  # A later preference change is never overwritten.
        self.assertEqual(self.manager.resolve(), blank)
        restore = self.manager.choose(legacy)
        self.assertEqual(self.manager.resolve(), legacy)
        restore()
        self.assertEqual(self.manager.resolve(), blank)
        self.assertEqual(old.read_text(encoding="utf-8"), "- 例词")
        blank.root.rename(blank.root.with_name("moved"))
        with self.assertRaisesRegex(ProfileError, "不可用"):
            self.manager.resolve()

    def test_custom_profiles_and_worktree_boundary(self):
        custom = self.root / "personal"
        created = self.manager.create("个人", path=custom)
        self.assertIn(created, self.manager.list_profiles())
        with self.assertRaisesRegex(ProfileError, "空文件夹"):
            self.manager.create("覆盖", path=custom)
        repo = self.root / "checkout"
        repo.mkdir()
        (repo / ".git").touch()
        with self.assertRaisesRegex(ProfileError, "Git"):
            self.manager.create("禁止", path=repo / "data")
        old = self.root / "existing"
        (old / DATA).mkdir(parents=True)
        (old / DATA / "config.ini").touch()
        selected = self.manager.add_existing(old)
        self.assertIn(selected, self.manager.list_profiles())
        with self.assertRaisesRegex(ProfileError, "嵌套"):
            self.manager.create("嵌套", path=custom / "child")

    def test_migration_copies_live_sqlite_and_relocates_only_owned_references(self):
        from core.composition.store import CompositionStore
        from core.ranking_state import RankingStateManager

        word = self.legacy()
        external = self.root / "外部.md"
        external.write_text("- 外部", encoding="utf-8")
        data = self.program / DATA
        data.mkdir()
        backup = data / "组合输入备份" / "saved.quickkv-backup"
        backup.parent.mkdir()
        backup.write_bytes(b"fixture")
        (data / "cache.json").write_text("{}", encoding="utf-8")
        ranking = RankingStateManager(data / "ranking_state.json")
        old_identity = ranking.make_entry_id(word, "- 例词")
        ranking.set_favorite(old_identity, True)
        ranking.save()
        config = configparser.ConfigParser()
        config["General"] = {
            "libraries": json.dumps([{"path": str(word)}, {"path": str(external)}], ensure_ascii=False).replace("%", "%%"),
        }
        with (data / "config.ini").open("w", encoding="utf-8") as stream:
            config.write(stream)
        database = data / "组合输入.sqlite3"
        store = CompositionStore(database, word.parent / "组合输入.md")
        store.set("catalog", {"groups": [{"options": [{"source": str(word)}]}]})
        connection = sqlite3.connect(database)
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO records VALUES (?, ?)", ("fixture", json.dumps("已提交")))
        connection.commit()
        legacy = self.manager.resolve()
        first = self.manager.migrate(legacy, "个人")
        second = self.manager.migrate(legacy, "个人")
        self.assertNotEqual(first.root, second.root)
        self.assertEqual({p.root for p in self.manager.migrations(legacy)}, {first.root, second.root})
        self.assertFalse((first.root / DATA / "cache.json").exists())
        self.assertEqual((first.root / backup.relative_to(self.program)).read_bytes(), b"fixture")
        target_word = first.root / word.relative_to(self.program)
        self.assertEqual(target_word.read_bytes(), word.read_bytes())
        target_ranking = RankingStateManager(first.root / DATA / "ranking_state.json")
        self.assertTrue(target_ranking.is_favorite(target_ranking.make_entry_id(target_word, "- 例词")))
        self.assertTrue(RankingStateManager(data / "ranking_state.json").is_favorite(old_identity))
        copied = CompositionStore(first.root / database.relative_to(self.program), first.root / LIBRARIES / "组合输入.md")
        self.assertEqual(copied.get("fixture"), "已提交")
        self.assertEqual(copied.get("catalog")["groups"][0]["options"][0]["source"], str(target_word))
        config.read(first.root / DATA / "config.ini", encoding="utf-8")
        self.assertEqual([entry["path"] for entry in json.loads(config["General"]["libraries"])],
                         [str(target_word), str(external)])
        self.assertEqual(self.manager.resolve(), legacy)
        self.manager.choose(first)
        self.assertEqual(self.manager.resolve(), first)
        connection.close()

    def test_failed_copy_does_not_publish_or_switch(self):
        word = self.legacy()
        legacy = self.manager.resolve()
        with patch("core.data_profiles.shutil.copy2", side_effect=PermissionError("fixture")):
            with self.assertRaises(PermissionError):
                self.manager.migrate(legacy, "个人")
        self.assertEqual(self.manager.list_profiles(), [legacy])
        self.assertEqual(list(self.manager.managed.iterdir()), [])
        self.assertFalse(self.manager.entry.exists())
        self.assertTrue(word.is_file())

    def test_dialog_lists_legacy_and_managed_and_pins_independently(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from ui.data_profiles import DataProfilesDialog

        app = QApplication.instance() or QApplication([])
        self.legacy()
        legacy = self.manager.resolve()
        test = self.manager.create("测试", blank=True)
        personal = self.manager.create("个人")
        selected = []

        def activate(profile, migration_name):
            selected.append((profile, migration_name))
            return True

        dialog = DataProfilesDialog(self.manager, legacy, activate)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.show()
        app.processEvents()
        by_root = {dialog.entries.item(i).data(Qt.UserRole).root: dialog.entries.item(i)
                   for i in range(dialog.entries.count())}
        self.assertEqual(set(by_root), {legacy.root, test.root, personal.root})
        self.assertFalse(dialog.use_button.isEnabled())
        by_root[test.root].setCheckState(Qt.Checked)
        by_root[personal.root].setCheckState(Qt.Checked)
        self.assertEqual({p.root for p in self.manager.pinned()}, {test.root, personal.root})
        self.assertEqual(self.manager.resolve(), legacy)
        dialog.entries.setCurrentItem(by_root[test.root])
        QTest.mouseClick(dialog.use_button, Qt.LeftButton)
        self.assertEqual(selected, [(test, None)])
        dialog.close()

    def test_create_dialog_requires_name_and_custom_path_and_keeps_current(self):
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QComboBox, QFileDialog, QLineEdit, QPushButton
        from ui.data_profiles import DataProfilesDialog

        app = QApplication.instance() or QApplication([])
        current = self.manager.resolve()
        activate = Mock()
        dialog = DataProfilesDialog(self.manager, current, activate)
        dialog.show()
        self.addCleanup(dialog.close)
        checks = []
        folder = self.root / "External"
        folder.mkdir()

        def fill_form():
            editor = app.activeModalWidget()
            name, path = editor.findChildren(QLineEdit)
            content, storage = editor.findChildren(QComboBox)
            buttons = {button.text(): button for button in editor.findChildren(QPushButton)}
            create = buttons["创建"]
            checks.append((create.isEnabled(), path.isVisible()))
            QTest.keyClicks(name, "Sandbox")
            checks.append((create.isEnabled(), path.isVisible()))
            content.setCurrentIndex(1)
            storage.setCurrentIndex(1)
            checks.append((create.isEnabled(), path.isVisible()))
            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)):
                QTest.mouseClick(buttons["选择…"], Qt.LeftButton)
            checks.append((create.isEnabled(), path.isVisible()))
            QTest.mouseClick(create, Qt.LeftButton)

        self.assertFalse(dialog.migrate_button.isEnabled())
        QTimer.singleShot(0, fill_form)
        dialog.create()
        self.assertEqual(checks, [(False, False), (True, False), (False, True), (True, True)])
        self.assertTrue(dialog.selected().blank)
        self.assertEqual(dialog.selected().root, folder.resolve())
        self.assertEqual(dialog.location.text(), str(folder.resolve()))
        self.assertEqual(self.manager.resolve(), current)
        activate.assert_not_called()

    def test_migration_dialog_cancel_then_copy_and_reopen(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QInputDialog
        from ui.data_profiles import DataProfilesDialog

        app = QApplication.instance() or QApplication([])
        original = self.legacy()
        current = self.manager.resolve()

        def activate(profile, name):
            self.manager.choose(self.manager.migrate(profile, name))
            return True

        dialog = DataProfilesDialog(self.manager, current, activate)
        dialog.show()
        self.addCleanup(dialog.close)
        app.processEvents()
        self.assertTrue(dialog.migrate_button.isEnabled())
        with patch.object(QInputDialog, "getText", return_value=("", False)):
            QTest.mouseClick(dialog.migrate_button, Qt.LeftButton)
        self.assertEqual(self.manager.resolve(), current)
        with patch.object(QInputDialog, "getText", return_value=("迁移演示", True)):
            QTest.mouseClick(dialog.migrate_button, Qt.LeftButton)
        reopened = DataProfiles(self.local, self.program).resolve()
        self.assertEqual(reopened.root.parent, self.manager.managed)
        self.assertEqual((reopened.root / LIBRARIES / original.name).read_bytes(), original.read_bytes())
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
