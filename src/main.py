# -*- coding: utf-8 -*-
import sys
import os
import webbrowser
import configparser
import hashlib
import json
import subprocess
import re
import itertools
import threading
import ctypes
from ctypes import wintypes
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLineEdit,
                             QListWidget, QListWidgetItem, QSystemTrayIcon, QMenu, QSizeGrip,
                             QGraphicsDropShadowEffect, QPushButton,
                             QInputDialog, QMessageBox, QStyledItemDelegate, QStyle, QFileDialog,
                             QCheckBox, QWidgetAction, QScrollArea, QLabel, QFrame, QDialog)
from PySide6.QtCore import (Qt, Signal, Slot, QObject,
                          QTimer, QEvent, QRect, QProcess)
from PySide6.QtGui import QIcon, QAction, QCursor, QPixmap, QPainter, QColor, QPalette, QActionGroup
import pyperclip
from pypinyin import pinyin, Style
from pynput import keyboard
from fuzzywuzzy import fuzz
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# --- 拼音库修正 ---
# 导入 pypinyin-dict 的高质量词典数据，以修正 pypinyin 默认词典中的罕见音问题
try:
    from pypinyin_dict.pinyin_data import kxhc1983
    kxhc1983.load()
    from pypinyin_dict.phrase_pinyin_data import cc_cedict
    cc_cedict.load()
    print("成功加载 pypinyin-dict 修正词典。")
except ImportError:
    print("警告: 未找到 pypinyin-dict 库，拼音首字母可能不准确。建议安装: pip install pypinyin-dict")


from pathlib import Path


if __name__ == "__main__":
    from PySide6.QtCore import QStandardPaths
    from core.data_profiles import DataProfiles, Profile
    from ui.data_profiles import DataProfilesDialog
    from utils.paths import get_base_path, set_data_root

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    isolated = os.environ.get("QUICKKV_DATA_ROOT")
    if isolated is not None:
        if not Path(isolated).is_absolute():
            QMessageBox.critical(None, "资料库路径无效", "测试资料目录必须使用绝对路径。")
            sys.exit(1)
        profile_manager = None
        profile = Profile(Path(isolated).resolve(), "隔离运行", "隔离运行")
    else:
        profile_base = os.environ.get("QUICKKV_PROFILE_BASE")
        local = profile_base
        if local is None:
            local = QStandardPaths.writableLocation(QStandardPaths.GenericDataLocation)
        if not local or not Path(local).is_absolute():
            QMessageBox.critical(None, "资料库位置不可用", "无法取得 Windows 当前用户的数据目录。")
            sys.exit(1)
        profile_manager = DataProfiles(local, get_base_path(), isolated=profile_base is not None)
        try:
            profile = profile_manager.resolve()
        except (OSError, ValueError) as error:
            chosen = []

            def recover(item, _):
                profile_manager.choose(item, recover=True)
                chosen.append(item)
                return True

            dialog = DataProfilesDialog(profile_manager, None, recover, error=str(error), retry=profile_manager.resolve)
            if dialog.exec() != QDialog.Accepted:
                sys.exit(1)
            profile = chosen[0]
    set_data_root(profile.root)


from core.config import *
from core.ranking_state import RankingStateManager
from core.settings import SettingsManager
from core.template_renderer import TemplateRenderer
from core.word_manager import WordManager
from main_controller import MainController
from ui.components import DisclaimerDialog
from core.single_instance import SingleInstanceManager
from core.composition.store import CompositionStore, STORAGE_ERRORS, replace_library
from core.starter_content import initialize_starter_content


def ensure_current_disclaimer_accepted(settings_manager, revision, dialog_factory=DisclaimerDialog):
    """Return only after the required acceptance is durably recorded."""
    accepted_info = settings_manager.accepted_disclaimer_info
    if accepted_info.get('revision') == revision:
        return True

    disclaimer_dialog = dialog_factory(
        theme=THEMES.get(settings_manager.theme),
        font_size=settings_manager.font_size,
    )
    if disclaimer_dialog.exec() != QDialog.Accepted:
        log("用户未接受协议，程序退出。")
        return False

    previous_info = dict(accepted_info)
    settings_manager.accepted_disclaimer_info = {'revision': revision}
    if settings_manager.save():
        log(f"用户已接受声明修订版 {revision}。")
        return True

    settings_manager.accepted_disclaimer_info = previous_info
    log("协议接受记录保存失败，程序退出。")
    QMessageBox.critical(None, "保存失败", "无法保存协议接受记录，程序不会继续启动。")
    return False


def cleanup_after_startup_failure(controller):
    """Release every controller-owned resource after startup cannot continue."""
    controller.cleanup_and_exit()



# --- main入口 ---
if __name__ == "__main__":
    app.setWindowIcon(QIcon(ICON_PATH))

    # Own the IPC endpoint before opening any files under the shared data root.
    instance_manager = SingleInstanceManager(
        USER_DATA_DIR,
        instance_metadata={
            "data_root": str(profile.root),
            "profile_name": profile.name,
            "profile_kind": profile.kind,
            "program_root": get_base_path(),
        },
    )
    instance_result = instance_manager.acquire()
    if instance_result != SingleInstanceManager.OWNER:
        if instance_result == SingleInstanceManager.UNAVAILABLE:
            print("QuickKV 未能安全确认单实例所有权，已退出。")
        sys.exit(0)
    
    # --- 确保应用目录结构存在 ---
    if not os.path.exists(USER_DATA_DIR):
        try: os.makedirs(USER_DATA_DIR)
        except Exception: pass

    if not os.path.exists(AUTO_LOAD_DIR):
        try:
            os.makedirs(AUTO_LOAD_DIR)
            log(f"已创建自动加载词库文件夹: {AUTO_LOAD_DIR}")
        except Exception as e:
            log(f"创建自动加载文件夹失败: {e}")

    try:
        if not profile.blank and (profile.kind != "旧版目录" or os.path.isfile(COMPOSITION_DB)):
            initialize_starter_content(CONFIG_FILE, WORD_FILE, COMPOSITION_DB, COMPOSITION_LIBRARY)
    except STORAGE_ERRORS:
        log("首次启动预设未能完整初始化。")
    if not os.path.exists(WORD_FILE):
        try:
            replace_library(Path(WORD_FILE), None, b"")
        except OSError:
            log("创建默认词库文件失败。")

    settings_manager = SettingsManager(CONFIG_FILE)
    ranking_state_manager = RankingStateManager(RANKING_STATE_FILE)
    template_renderer = TemplateRenderer()
    composition_store = None
    composition_blocked = False
    if os.path.isfile(COMPOSITION_DB):
        try:
            composition_store = CompositionStore(COMPOSITION_DB, COMPOSITION_LIBRARY)
            composition_store.recover_library()
        except STORAGE_ERRORS:
            composition_blocked = True
    word_manager = WordManager(settings_manager, ranking_state_manager, composition_blocked=composition_blocked)
    controller = MainController(
        app,
        word_manager,
        settings_manager,
        ranking_state_manager,
        template_renderer,
        instance_manager=instance_manager,
        composition_store=composition_store,
    )
    instance_manager.set_activation_handler(controller.activate_from_second_instance)
    
    # --- 首次启动与声明实质更新检查 ---
    if not ensure_current_disclaimer_accepted(settings_manager, DISCLAIMER_REVISION):
        cleanup_after_startup_failure(controller)
        sys.exit(0)

    # --- 绑定本地 CLI / MCP JSON IPC 命令处理器 ---
    from app.context import AppContext
    from app.handlers import build_default_dispatcher

    _ipc_dispatcher = build_default_dispatcher()
    _ipc_context = AppContext.create_online(
        controller,
        profile=profile,
        profile_manager=profile_manager,
        desktop_actions={
            "schedule_stop": lambda: QTimer.singleShot(50, app.quit),
            "schedule_restart": lambda: QTimer.singleShot(50, controller.perform_restart),
        },
    )

    def _handle_ipc_command(request):
        return _ipc_dispatcher.dispatch(
            _ipc_context,
            request.get("op"),
            request.get("args"),
            request_id=request.get("id"),
            expected_data_root=request.get("expected_data_root"),
            is_retry=bool(request.get("is_retry", False)),
        )

    instance_manager.set_command_handler(_handle_ipc_command)

    if settings_manager.shortcut_code_enabled:
        controller.shortcut_listener.start()

    tray_icon = QSystemTrayIcon(QIcon(ICON_PATH), app); tray_icon.setToolTip("QuickKV")
    
    # 点击托盘图标触发主界面
    def on_tray_activated(reason):
        if reason == QSystemTrayIcon.Trigger:
            controller.on_hotkey_triggered()
            
    tray_icon.activated.connect(on_tray_activated)
    menu = QMenu()
    controller.menu = menu # 将menu实例传递给controller
    
    # --- 版本号标题 ---
    version_action = QAction(f"QuickKV v{VERSION}")
    version_action.setEnabled(False)
    menu.addAction(version_action)
    menu.addSeparator()
    
    # --- 重要声明与用户协议 ---
    show_disclaimer_action = QAction("重要声明与用户协议")
    show_disclaimer_action.triggered.connect(controller.show_disclaimer)
    menu.addAction(show_disclaimer_action)
    menu.addSeparator()

    if profile_manager:
        def activate_profile(target, migration_name):
            if not controller.popup.composition.flush() or not controller.confirm_exit():
                return False

            def prepare():
                selected = target
                if migration_name is not None:
                    QApplication.setOverrideCursor(Qt.WaitCursor)
                    try:
                        store = controller._composition_store
                        if store is not None:
                            store.recover_library()
                        selected = profile_manager.migrate(profile, migration_name)
                    finally:
                        QApplication.restoreOverrideCursor()
                return profile_manager.choose(selected)

            return controller.perform_restart(prepare)

        profiles_action = QAction("用户数据库选择…", menu)
        profiles_action.triggered.connect(lambda: DataProfilesDialog(profile_manager, profile, activate_profile).exec())
        menu.addAction(profiles_action)
        quick_profiles = menu.addMenu("快速切换资料库")
        quick_profiles.setToolTipsVisible(True)

        def refresh_quick_profiles():
            quick_profiles.clear()
            pinned = profile_manager.pinned()
            quick_profiles.menuAction().setVisible(bool(pinned))
            for item in pinned:
                title = item.name if sum(other.name == item.name for other in pinned) == 1 else f"{item.name} · {item.root.name}"
                action = quick_profiles.addAction(title)
                action.setEnabled(item.root != profile.root)
                action.setToolTip(str(item.root))
                action.triggered.connect(lambda checked=False, selected=item: switch_pinned(selected))

        def switch_pinned(selected):
            try:
                activate_profile(selected, None)
            except (OSError, ValueError) as error:
                QMessageBox.warning(None, "资料库切换失败", str(error))

        menu.aboutToShow.connect(refresh_quick_profiles)
        menu.addSeparator()

    composition_hotkey_action = QAction("设置组合输入回载快捷键…", menu)
    composition_hotkey_action.triggered.connect(controller.set_composition_hotkey)
    menu.addAction(composition_hotkey_action)

    # --- 主要功能 ---
    controller.toggle_hotkeys_action = QAction("启用快捷键", checkable=True)
    controller.toggle_hotkeys_action.setChecked(settings_manager.hotkeys_enabled)
    controller.toggle_hotkeys_action.triggered.connect(controller.toggle_hotkeys_enabled)
    menu.addAction(controller.toggle_hotkeys_action)
    
    set_hotkey_action = QAction("自定义快捷键...")
    set_hotkey_action.triggered.connect(controller.set_hotkey)
    menu.addAction(set_hotkey_action)

    controller.toggle_shortcut_code_action = QAction("开启快捷码", checkable=True)
    controller.toggle_shortcut_code_action.setChecked(settings_manager.shortcut_code_enabled)
    controller.toggle_shortcut_code_action.triggered.connect(controller.toggle_shortcut_code_enabled)
    menu.addAction(controller.toggle_shortcut_code_action)

    # --- 自动重启 ---
    restart_menu = QMenu("间隔时间自动重启")
    controller.auto_restart_action = QAction("间隔时间自动重启", checkable=True)
    controller.auto_restart_action.setChecked(settings_manager.auto_restart_enabled)
    controller.auto_restart_action.triggered.connect(controller.toggle_auto_restart)
    restart_menu.addAction(controller.auto_restart_action)

    set_restart_interval_action = QAction("设定间隔时间...")
    set_restart_interval_action.triggered.connect(controller.set_auto_restart_interval)
    restart_menu.addAction(set_restart_interval_action)
    restart_menu.addSeparator()
    restart_now_action = QAction("立即重启")
    restart_now_action.triggered.connect(controller.request_restart)
    restart_menu.addAction(restart_now_action)
    
    menu.addMenu(restart_menu)

    # --- 粘贴方式 ---
    paste_mode_menu = QMenu("软件粘贴方式")
    paste_mode_group = QActionGroup(paste_mode_menu)
    paste_mode_group.setExclusive(True)

    paste_ctrl_v_action = QAction("Ctrl+V (默认)", checkable=True)
    paste_ctrl_v_action.setChecked(settings_manager.paste_mode == PASTE_MODE_CTRL_V)
    paste_ctrl_v_action.triggered.connect(lambda: controller.set_paste_mode(PASTE_MODE_CTRL_V))
    paste_mode_menu.addAction(paste_ctrl_v_action)
    paste_mode_group.addAction(paste_ctrl_v_action)
    paste_mode_menu.addSeparator()
    paste_ctrl_shift_v_action = QAction("Ctrl+Shift+V", checkable=True)
    paste_ctrl_shift_v_action.setChecked(settings_manager.paste_mode == PASTE_MODE_CTRL_SHIFT_V)
    paste_ctrl_shift_v_action.triggered.connect(lambda: controller.set_paste_mode(PASTE_MODE_CTRL_SHIFT_V))
    paste_mode_menu.addAction(paste_ctrl_shift_v_action)
    paste_mode_group.addAction(paste_ctrl_shift_v_action)
    paste_mode_menu.addSeparator()
    paste_typing_action = QAction("输入模式", checkable=True)
    paste_typing_action.setChecked(settings_manager.paste_mode == PASTE_MODE_TYPING)
    paste_typing_action.triggered.connect(lambda: controller.set_paste_mode(PASTE_MODE_TYPING))
    paste_mode_menu.addAction(paste_typing_action)
    paste_mode_group.addAction(paste_typing_action)

    menu.addMenu(paste_mode_menu)
    menu.addSeparator()

    # --- 词库选择 ---
    library_menu = QMenu("词库选择")
    controller.library_menu = library_menu
    menu.addMenu(library_menu)

    # --- 自动载入的MD词库 ---
    auto_library_menu = QMenu("自动载入的md词库")
    controller.auto_library_menu = auto_library_menu
    menu.addMenu(auto_library_menu) # 直接添加到主菜单
    transcription_action = QAction("转写功能", menu)
    transcription_action.triggered.connect(controller.show_transcription_settings)
    menu.addAction(transcription_action)
    
    # --- 设置 ---
    menu.addSeparator()
    controller.multi_word_search_action = QAction("打空格多词包含搜索", checkable=True)
    controller.multi_word_search_action.setChecked(settings_manager.multi_word_search)
    controller.multi_word_search_action.triggered.connect(controller.toggle_multi_word_search)
    menu.addAction(controller.multi_word_search_action)

    controller.pinyin_search_action = QAction("拼音首字母匹配", checkable=True)
    controller.pinyin_search_action.setChecked(settings_manager.pinyin_initial_search)
    controller.pinyin_search_action.triggered.connect(controller.toggle_pinyin_initial_search)
    menu.addAction(controller.pinyin_search_action)

    # --- 剪贴板记忆 ---
    clipboard_menu = QMenu("剪贴板文字记忆")
    controller.clipboard_memory_action = QAction("剪贴板文字记忆", checkable=True)
    controller.clipboard_memory_action.setChecked(settings_manager.clipboard_memory_enabled)
    controller.clipboard_memory_action.triggered.connect(controller.toggle_clipboard_memory)
    clipboard_menu.addAction(controller.clipboard_memory_action)

    set_count_action = QAction("记忆次数...")
    set_count_action.triggered.connect(controller.set_clipboard_memory_count)
    clipboard_menu.addAction(set_count_action)

    controller.clipboard_auto_clear_action = QAction("启用定时清除", checkable=True)
    controller.clipboard_auto_clear_action.setChecked(settings_manager.clipboard_auto_clear_enabled)
    controller.clipboard_auto_clear_action.triggered.connect(controller.toggle_clipboard_auto_clear)
    clipboard_menu.addAction(controller.clipboard_auto_clear_action)

    set_auto_clear_time_action = QAction("设置清除时间...")
    set_auto_clear_time_action.triggered.connect(controller.set_clipboard_auto_clear_minutes)
    clipboard_menu.addAction(set_auto_clear_time_action)

    clipboard_menu.addSeparator()
    clear_history_action = QAction("清空")
    clear_history_action.triggered.connect(controller.clear_clipboard_history_menu)
    clipboard_menu.addAction(clear_history_action)
    
    menu.addMenu(clipboard_menu)
    menu.addSeparator()
    
    initial_toggle_text = f"切换到 {'夜间' if settings_manager.theme == 'light' else '日间'} 模式"
    controller.toggle_theme_action = QAction(initial_toggle_text); controller.toggle_theme_action.triggered.connect(controller.toggle_theme); menu.addAction(controller.toggle_theme_action)
    
    controller.highlight_matches_action = QAction("高亮匹配字符", checkable=True)
    controller.highlight_matches_action.setChecked(settings_manager.highlight_matches)
    controller.highlight_matches_action.triggered.connect(controller.toggle_highlight_matches)
    menu.addAction(controller.highlight_matches_action)

    controller.word_wrap_action = QAction("词条-自动换行", checkable=True)
    controller.word_wrap_action.setChecked(settings_manager.word_wrap_enabled)
    controller.word_wrap_action.triggered.connect(controller.toggle_word_wrap)
    menu.addAction(controller.word_wrap_action)

    controller.show_source_action = QAction("词条-归属显示", checkable=True)
    controller.show_source_action.setChecked(settings_manager.show_source_enabled)
    controller.show_source_action.triggered.connect(controller.toggle_show_source)
    menu.addAction(controller.show_source_action)
    menu.addSeparator()

    font_size_action = QAction("字体设置(&F)..."); font_size_action.triggered.connect(controller.set_font_size); menu.addAction(font_size_action)

    # --- AI / CLI 本地控制权限 ---
    cli_menu = QMenu("AI / CLI 控制权限")

    def _make_cli_toggle(attr, action):
        def _toggle():
            previous = getattr(settings_manager, attr)
            setattr(settings_manager, attr, action.isChecked())
            if not settings_manager.save():
                setattr(settings_manager, attr, previous)
                action.setChecked(previous)
                QMessageBox.warning(None, "保存失败", "无法保存 CLI 权限设置，已恢复原状态。")
        return _toggle

    cli_enabled_action = QAction("启用本地 CLI / MCP 控制", checkable=True)
    cli_enabled_action.setChecked(settings_manager.cli_enabled)
    cli_enabled_action.triggered.connect(_make_cli_toggle("cli_enabled", cli_enabled_action))
    cli_menu.addAction(cli_enabled_action)
    cli_menu.addSeparator()

    cli_paste_action = QAction("允许落字（模拟粘贴）", checkable=True)
    cli_paste_action.setChecked(settings_manager.cli_allow_paste_injection)
    cli_paste_action.triggered.connect(_make_cli_toggle("cli_allow_paste_injection", cli_paste_action))
    cli_menu.addAction(cli_paste_action)

    cli_keys_action = QAction("允许模拟按键（输入模式）", checkable=True)
    cli_keys_action.setChecked(settings_manager.cli_allow_key_simulation)
    cli_keys_action.triggered.connect(_make_cli_toggle("cli_allow_key_simulation", cli_keys_action))
    cli_menu.addAction(cli_keys_action)

    cli_clip_action = QAction("允许读取剪贴板历史", checkable=True)
    cli_clip_action.setChecked(settings_manager.cli_allow_clipboard_history_read)
    cli_clip_action.triggered.connect(_make_cli_toggle("cli_allow_clipboard_history_read", cli_clip_action))
    cli_menu.addAction(cli_clip_action)

    cli_unattended_action = QAction("高影响操作免人工二次确认（谨慎开启）", checkable=True)
    cli_unattended_action.setChecked(settings_manager.cli_allow_unattended_destructive)
    cli_unattended_action.triggered.connect(_make_cli_toggle("cli_allow_unattended_destructive", cli_unattended_action))
    cli_menu.addAction(cli_unattended_action)

    cli_tty_confirm_action = QAction("允许交互终端审批高影响操作（默认关闭）", checkable=True)
    cli_tty_confirm_action.setChecked(settings_manager.cli_allow_tty_confirm)
    cli_tty_confirm_action.triggered.connect(_make_cli_toggle("cli_allow_tty_confirm", cli_tty_confirm_action))
    cli_menu.addAction(cli_tty_confirm_action)

    cli_menu.addSeparator()
    review_confirmations_action = QAction("审核待确认的高影响操作…")

    def _review_pending_confirmations():
        pending = _ipc_context.confirmations.list_pending()
        if not pending:
            QMessageBox.information(None, "待确认操作", "当前没有等待人工确认的高影响操作。")
            return
        for rec in pending:
            cid = rec["confirmation_id"]
            msg = (
                f"确认单：{cid}\n"
                f"目标资料库：{profile.name} ({profile.root})\n"
                f"操作：{rec.get('op')}\n"
                f"影响摘要：{rec.get('impact_summary')}\n\n"
                f"是否批准执行该操作？（批准后仅单次有效）"
            )
            box = QMessageBox()
            box.setWindowTitle("QuickKV 高影响操作人工审核")
            box.setIcon(QMessageBox.Warning)
            box.setText(msg)
            approve_btn = box.addButton("批准执行", QMessageBox.AcceptRole)
            reject_btn = box.addButton("拒绝", QMessageBox.DestructiveRole)
            box.addButton("稍后决定", QMessageBox.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked == approve_btn:
                _ipc_context.confirmations.approve_by_user(cid, approver="desktop_ui")
            elif clicked == reject_btn:
                _ipc_context.confirmations.reject_by_user(cid, approver="desktop_ui")

    review_confirmations_action.triggered.connect(_review_pending_confirmations)
    cli_menu.addAction(review_confirmations_action)
    menu.addMenu(cli_menu)

    # --- 帮助 ---
    menu.addSeparator()
    help_action = QAction("帮助与更新")
    help_action.triggered.connect(controller.open_help_docs)
    menu.addAction(help_action)

    # --- 退出 ---
    menu.addSeparator()
    quit_action = QAction("退出(&Q)")
    quit_action.triggered.connect(lambda: app.quit() if controller.confirm_exit() else None)
    menu.addAction(quit_action)

    controller.rebuild_library_menu() # 首次构建手动词库菜单
    if controller.scan_and_update_auto_libraries():
        controller.perform_full_reload()
    else:
        controller.rebuild_auto_library_menu()
    tray_icon.setContextMenu(menu); tray_icon.show()
    
    log("程序启动成功，正在后台运行。")
    print(f"按下 '{settings_manager.hotkey}' 来激活或关闭窗口。")
    print(f"当前主题: {settings_manager.theme}。右键点击托盘图标可进行设置。")
    
    # 连接 aboutToQuit 信号到清理函数
    app.aboutToQuit.connect(controller.cleanup_and_exit)
    
    sys.exit(app.exec())
