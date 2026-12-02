"""Tray dialog for selecting and migrating named data profiles."""

import sqlite3

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout,
)


class DataProfilesDialog(QDialog):
    def __init__(self, profiles, current, activate, parent=None, *, error="", retry=None):
        super().__init__(parent)
        self.profiles, self.current, self.activate = profiles, current, activate
        self.setWindowTitle("用户资料库")
        self.resize(600, 445)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        self.destination = "隔离测试目录" if profiles.isolated else "Windows 本地数据目录"
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setText(f"当前使用  {current.name}" if current else str(error))
        self.summary.setStyleSheet("font-weight: bold")
        layout.addWidget(self.summary)
        layout.addWidget(QLabel("选中资料库可查看位置或切换。勾选可固定到托盘。"))
        self.entries = QListWidget()
        layout.addWidget(self.entries)
        details = QFormLayout()
        self.location = QLineEdit()
        self.location.setReadOnly(True)
        details.addRow("所选位置", self.location)
        layout.addLayout(details)
        manage = QHBoxLayout()
        layout.addLayout(manage)
        self.button(manage, "新建资料库…", self.create)
        self.button(manage, "添加已有资料库…", self.add_existing)
        self.rename_button = self.button(manage, "重命名…", self.rename)
        self.open_button = self.button(manage, "打开文件夹", self.open_folder)
        manage.addStretch()
        actions = QHBoxLayout()
        if current:
            self.migrate_button = self.button(actions, "迁移当前资料库…", self.migrate)
            self.migrate_button.setEnabled(current.kind != "Windows 数据目录")
            status = QLabel(f"当前资料库已在{self.destination}。" if not self.migrate_button.isEnabled()
                            else f"可将当前资料库复制到{self.destination}，原目录保留。")
            status.setWordWrap(True)
            layout.addWidget(status)
        layout.addLayout(actions)
        if retry:
            self.button(actions, "重试原位置", lambda: self.retry(retry))
        actions.addStretch()
        self.use_button = self.button(actions, "切换并重启" if current else "使用所选资料库", self.use)
        self.button(actions, "关闭", self.reject)
        self.entries.currentItemChanged.connect(self.update_actions)
        self.entries.itemChanged.connect(self.pin)
        self.entries.itemDoubleClicked.connect(lambda _: self.use())
        self.refresh()

    @staticmethod
    def button(layout, text, action):
        button = QPushButton(text)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def run(self, operation):
        try:
            return operation()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            QMessageBox.warning(self, "资料库操作未完成", str(error))
            return None

    def refresh(self, root=None):
        pinned = {item.root for item in self.profiles.pinned()}
        self.entries.blockSignals(True)
        self.entries.clear()
        try:
            for profile in self.profiles.list_profiles():
                current = self.current and self.current.root == profile.root
                kind = self.destination if profile.kind == "Windows 数据目录" else profile.kind
                label = profile.name + (" · 当前使用" if current else "") + f" · {kind}"
                item = QListWidgetItem(label)
                item.setData(Qt.UserRole, profile)
                item.setToolTip(f"{profile.root}\n来源：{profile.origin}" if profile.origin else str(profile.root))
                item.setCheckState(Qt.Checked if profile.root in pinned else Qt.Unchecked)
                self.entries.addItem(item)
                if profile.root == root or (root is None and current):
                    self.entries.setCurrentItem(item)
                if current:
                    self.summary.setText(f"当前使用  {profile.name}")
                    self.summary.setToolTip(str(profile.root))
        finally:
            self.entries.blockSignals(False)
        if not self.entries.currentItem() and self.entries.count():
            self.entries.setCurrentRow(0)
        self.update_actions()

    def selected(self):
        item = self.entries.currentItem()
        return item.data(Qt.UserRole) if item else None

    def update_actions(self):
        profile = self.selected()
        self.location.setText(str(profile.root) if profile else "")
        self.location.setCursorPosition(0)
        self.location.setToolTip(self.entries.currentItem().toolTip() if profile else "")
        self.use_button.setEnabled(bool(profile and (not self.current or profile.root != self.current.root)))
        self.rename_button.setEnabled(bool(profile and profile.kind != "旧版目录"))
        self.open_button.setEnabled(bool(profile))

    def pin(self, item):
        profile = item.data(Qt.UserRole)
        checked = item.checkState() == Qt.Checked

        def save():
            self.profiles.pin(profile, checked)
            return True

        if not self.run(save):
            QTimer.singleShot(0, self, lambda: self.refresh(profile.root))

    def use(self):
        if self.use_button.isEnabled() and self.run(lambda: self.activate(self.selected(), None)):
            self.accept()

    def retry(self, resolve):
        if self.run(lambda: self.activate(resolve(), None)):
            self.accept()

    def open_folder(self):
        if self.selected():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.selected().root)))

    def create(self):
        editor = QDialog(self)
        editor.setWindowTitle("新建资料库")
        editor.resize(505, 240)
        layout = QVBoxLayout(editor)
        layout.setContentsMargins(16, 14, 16, 14)
        form = QFormLayout()
        layout.addLayout(form)
        name = QLineEdit()
        name.setPlaceholderText("例如：个人笔记")
        form.addRow("名称", name)
        content = QComboBox()
        content.addItems(["带通用示例", "空白资料库"])
        form.addRow("初始内容", content)
        storage = QComboBox()
        storage.addItems([self.destination, "自定义文件夹"])
        form.addRow("保存位置", storage)
        location = QLineEdit()
        location.setReadOnly(True)
        location.setPlaceholderText("请选择空文件夹")
        row = QHBoxLayout()
        row.addWidget(location, 1)
        form.addRow("", row)

        def browse():
            path = QFileDialog.getExistingDirectory(editor, "选择自定义空文件夹")
            if path:
                location.setText(path)
                location.setToolTip(path)

        browse_button = self.button(row, "选择…", browse)
        hint = QLabel("创建后可在列表中切换。")
        layout.addWidget(hint)
        layout.addStretch()
        row = QHBoxLayout()
        layout.addLayout(row)
        result = []

        def save():
            path = location.text() if storage.currentIndex() else None
            profile = self.run(lambda: self.profiles.create(name.text(), path=path,
                                                           blank=content.currentIndex() == 1))
            if profile:
                result.append(profile)
                editor.accept()

        row.addStretch()
        self.button(row, "取消", editor.reject)
        create = self.button(row, "创建", save)
        create.setDefault(True)

        def update_form():
            custom = storage.currentIndex() == 1
            location.setVisible(custom)
            browse_button.setVisible(custom)
            storage.setToolTip("" if custom else str(self.profiles.managed))
            create.setEnabled(bool(name.text().strip() and (not custom or location.text())))

        name.textChanged.connect(update_form)
        location.textChanged.connect(update_form)
        storage.currentIndexChanged.connect(update_form)
        update_form()
        name.setFocus()
        if editor.exec() == QDialog.Accepted and result:
            self.refresh(result[0].root)

    def add_existing(self):
        path = QFileDialog.getExistingDirectory(self, "选择已有 QuickKV 资料库根目录")
        if path:
            profile = self.run(lambda: self.profiles.add_existing(path))
            if profile:
                self.refresh(profile.root)

    def rename(self):
        profile = self.selected()
        if profile:
            name, ok = QInputDialog.getText(self, "重命名资料库", "名称", text=profile.name)
            if ok:
                self.run(lambda: self.profiles.rename(profile, name))
                self.refresh(profile.root)

    def migrate(self):
        prior = self.run(lambda: self.profiles.migrations(self.current))
        if prior is None:
            return
        if prior:
            choice = QMessageBox.question(self, "已有迁移结果", f"使用上次迁移的「{prior[0].name}」？\n"
                                          "选择否可保留旧结果并创建另一份。",
                                          QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
            if choice == QMessageBox.Cancel:
                return
            if choice == QMessageBox.Yes:
                if self.run(lambda: self.activate(prior[0], None)):
                    self.accept()
                return
        name, ok = QInputDialog.getText(
            self, f"迁移至{self.destination}",
            f"来源：{self.current.root}\n目标：{self.profiles.managed}\n"
            "保存并复制用户数据和词库，校验后切换。旧目录会保留。\n新资料库名称",
            text="个人")
        if ok and self.run(lambda: self.activate(self.current, name)):
            self.accept()
