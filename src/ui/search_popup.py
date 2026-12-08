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
                             QCheckBox, QWidgetAction, QScrollArea, QLabel, QFrame)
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


from core.config import *
from ui.delegates import StyledItemDelegate
from ui.components import EditDialog, ScrollableMessageBox
from ui.continuous_editor import ContinuousEditor
from core.composition.mode import InputMode
from ui.library_target_menu import populate_library_target_menu


# --- 搜索弹出窗口UI (滚动条修复) ---
class SearchPopup(QWidget):
    suggestion_selected = Signal(str)

    def __init__(self, word_manager, settings_manager):
        super().__init__()
        self.word_manager = word_manager
        self.settings = settings_manager
        self.controller = None # 用于存储 MainController 的引用
        self.drag_position = None
        self.resizing = False
        self.resize_margin = 8
        self.resize_edge = {"top": False, "bottom": False, "left": False, "right": False}
        self.resize_start_pos = None
        self.resize_start_geom = None
        self.continuous_input_visible = False
        self.draft_input_visible = False
        self.input_mode = InputMode.SEARCH
        self.mode_sizes = {}

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground) # 重新禁用透明属性
        self.setMouseTracking(True) # 启用鼠标跟踪以更新光标
        self.container = QWidget(self) # 将 container 直接作为子控件
        self.container.setMouseTracking(True)
        
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0) # 移除边距，让 container 填满窗口
        main_layout.addWidget(self.container)
        shadow = QGraphicsDropShadowEffect(self); shadow.setBlurRadius(15); shadow.setColor(QColor(0, 0, 0, 80)); shadow.setOffset(0, 2)
        self.container.setGraphicsEffect(shadow)
        self.popup_shadow = shadow # 移除阴影
        
        container_layout = QVBoxLayout(self.container)
        container_layout.setContentsMargins(1, 1, 1, 1) # 恢复紧凑的边距
        container_layout.setSpacing(4)
        
        title_bar_layout = QHBoxLayout()
        title_bar_layout.setContentsMargins(8, 4, 4, 0)
        
        self.title_label = QLabel(f"QuickKV v{VERSION}")
        title_bar_layout.addWidget(self.title_label)
        
        title_bar_layout.addStretch()

        self.composition_button = QPushButton("组合输入")
        self.composition_button.setCheckable(True)
        self.composition_button.clicked.connect(lambda: self.toggle_mode(InputMode.COMPOSITION))
        title_bar_layout.addWidget(self.composition_button)

        self.mode_button = QPushButton("连续联想")
        self.mode_button.setCheckable(True)
        self.mode_button.setToolTip("切换快捷搜索和连续联想")
        self.mode_button.clicked.connect(lambda: self.toggle_mode(InputMode.CONTINUOUS))
        title_bar_layout.addWidget(self.mode_button)
        
        self.close_button = QPushButton("✕")
        self.close_button.setFixedSize(24, 24)
        self.close_button.clicked.connect(self.hide)
        title_bar_layout.addWidget(self.close_button)
        
        self.search_box = QLineEdit(placeholderText="搜索...")
        self.list_widget = QListWidget(); self.list_widget.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded); self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        # self.list_widget.setAutoFillBackground(True) # 移除此行，因为它无效
        self.search_box.setMouseTracking(True)
        self.list_widget.setMouseTracking(True)

        container_layout.addLayout(title_bar_layout)
        container_layout.addWidget(self.search_box)
        container_layout.addWidget(self.list_widget, 1)
        self.continuous_editor = ContinuousEditor(word_manager, settings_manager, self.container)
        self.continuous_editor.escape_requested.connect(self.hide)
        self.continuous_editor.results.setContextMenuPolicy(Qt.CustomContextMenu)
        self.continuous_editor.results.customContextMenuRequested.connect(
            lambda pos: self.show_list_widget_context_menu(pos, self.continuous_editor.results)
        )
        self.continuous_editor.lookup.setContextMenuPolicy(Qt.CustomContextMenu)
        self.continuous_editor.lookup.customContextMenuRequested.connect(
            lambda pos: self.show_search_box_context_menu(pos, self.continuous_editor.lookup)
        )
        container_layout.addWidget(self.continuous_editor, 1)
        self.continuous_editor.hide()
        from ui.composition_workspace import CompositionWorkspace
        self.composition = CompositionWorkspace(word_manager, settings_manager, self.container)
        self.composition.escape_requested.connect(self.hide)
        container_layout.addWidget(self.composition, 1)
        self.composition.hide()

        # 添加 QSizeGrip 用于右下角缩放
        self.size_grip = QSizeGrip(self)
        container_layout.addWidget(self.size_grip, 0, Qt.AlignBottom | Qt.AlignRight)
        
        # 设置自定义的绘图代理来完全控制项目渲染
        self.delegate = StyledItemDelegate(THEMES, self.settings)
        self.list_widget.setItemDelegate(self.delegate)
        
        self.apply_theme()
        self.resize(self.settings.width, self.settings.height)
        self.setMinimumSize(250, 150) # 设置一个合理的最小尺寸
        
        # 【性能优化】搜索框防抖 (Debounce)
        # 避免极速打字时每敲一个字母触发一次几十万级别的全库搜寻尖刺
        self.search_debounce_timer = QTimer(self)
        self.search_debounce_timer.setSingleShot(True)
        self.search_debounce_timer.setInterval(200) # 停顿200毫秒才开始搜寻
        self.search_debounce_timer.timeout.connect(self._trigger_update_list)
        self.search_box.textChanged.connect(self.search_debounce_timer.start)
        
        self.list_widget.itemClicked.connect(self.on_item_selected)
        self.list_widget.itemActivated.connect(self.on_item_selected)
        # 【终极修复】连接信号，在选中项改变时强制刷新整个列表，杜绝一切渲染残留
        self.list_widget.currentItemChanged.connect(self.force_list_update)

        # 启用上下文菜单
        self.search_box.setContextMenuPolicy(Qt.CustomContextMenu)
        self.search_box.customContextMenuRequested.connect(self.show_search_box_context_menu)
        self.list_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self.show_list_widget_context_menu)

        # 【关键修复】为所有子控件安装事件过滤器
        # 无边框窗口中，QLineEdit/QListWidget等交互控件会抢占鼠标事件，
        # 导致窗口边缘的缩放逻辑无法被触发。通过事件过滤器拦截边缘区域的鼠标事件来解决。
        for w in [self.container, self.search_box, self.list_widget,
                  self.list_widget.viewport(), self.title_label, self.composition_button, self.mode_button, self.close_button,
                  self.composition.editor.viewport()]:
            w.installEventFilter(self)

    @Slot()
    def force_list_update(self):
        """强制列表视口刷新"""
        self.list_widget.viewport().update()

    def _check_edge(self, window_pos):
        """检查窗口坐标是否处于边缘区域，更新 resize_edge 字典并返回对应的光标形状（或 None）。"""
        m = self.resize_margin
        rect = self.rect()

        on_top = abs(window_pos.y()) < m
        on_bottom = abs(window_pos.y() - rect.height()) < m
        on_left = abs(window_pos.x()) < m
        on_right = abs(window_pos.x() - rect.width()) < m

        self.resize_edge["top"] = on_top
        self.resize_edge["bottom"] = on_bottom
        self.resize_edge["left"] = on_left
        self.resize_edge["right"] = on_right

        if (on_top and on_left) or (on_bottom and on_right):
            return Qt.SizeFDiagCursor
        elif (on_top and on_right) or (on_bottom and on_left):
            return Qt.SizeBDiagCursor
        elif on_top or on_bottom:
            return Qt.SizeVerCursor
        elif on_left or on_right:
            return Qt.SizeHorCursor
        return None

    def _apply_resize_geometry(self, global_pos):
        """根据当前缩放边缘和鼠标全局位置，计算并设置新的窗口几何尺寸。"""
        delta = global_pos - self.resize_start_pos
        new_geom = QRect(self.resize_start_geom)

        if self.resize_edge["top"]: new_geom.setTop(self.resize_start_geom.top() + delta.y())
        if self.resize_edge["bottom"]: new_geom.setBottom(self.resize_start_geom.bottom() + delta.y())
        if self.resize_edge["left"]: new_geom.setLeft(self.resize_start_geom.left() + delta.x())
        if self.resize_edge["right"]: new_geom.setRight(self.resize_start_geom.right() + delta.x())

        # 确保尺寸不会小于最小值
        if new_geom.width() < self.minimumWidth():
            if self.resize_edge["left"]: new_geom.setLeft(self.resize_start_geom.right() - self.minimumWidth())
            else: new_geom.setWidth(self.minimumWidth())
        if new_geom.height() < self.minimumHeight():
            if self.resize_edge["top"]: new_geom.setTop(self.resize_start_geom.bottom() - self.minimumHeight())
            else: new_geom.setHeight(self.minimumHeight())

        self.setGeometry(new_geom)

    def eventFilter(self, watched, event):
        if watched in (self.mode_button, self.composition_button) and event.type() in (
                QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
            self.end_resize()
            self.restore_edge_cursor()
            return super().eventFilter(watched, event)
        """
        事件过滤器：拦截子控件上的鼠标事件，使无边框窗口的全方位边缘缩放正常工作。
        核心问题：QLineEdit、QListWidget 等交互控件会抢先消费鼠标事件，导致 SearchPopup
        自身的 mousePressEvent/mouseMoveEvent 在窗口边缘区域无法被触发。
        本过滤器在子控件之前拦截事件，当鼠标处于窗口边缘 resize_margin 范围内时，
        优先执行缩放逻辑。
        """
        if event.type() in (QEvent.Leave, QEvent.Hide, QEvent.WindowDeactivate, QEvent.UngrabMouse):
            self.restore_edge_cursor()
            if event.type() in (QEvent.Hide, QEvent.WindowDeactivate, QEvent.UngrabMouse):
                self.end_resize()
        if event.type() == QEvent.MouseMove:
            # 将子控件坐标映射到窗口级坐标
            window_pos = self.mapFromGlobal(watched.mapToGlobal(event.position().toPoint()))

            if self.resizing:
                # 缩放进行中 - 更新窗口几何尺寸
                self._apply_resize_geometry(event.globalPosition().toPoint())
                return True  # 消费事件，不让子控件处理

            # 检测鼠标是否在窗口边缘
            cursor_shape = self._check_edge(window_pos)
            if cursor_shape is not None and watched not in (self.mode_button, self.composition_button, self.close_button):
                # 在边缘区域 → 覆盖子控件（如 QLineEdit 的 I-beam）的光标
                if getattr(self, "_edge_widget", None) is not watched:
                    self.restore_edge_cursor()
                    self._edge_widget = watched
                    self._edge_cursor = watched.cursor() if watched.testAttribute(Qt.WA_SetCursor) else None
                watched.setCursor(cursor_shape)
            else:
                # 不在边缘 → 恢复子控件的默认光标
                self.restore_edge_cursor()

        elif event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            window_pos = self.mapFromGlobal(watched.mapToGlobal(event.position().toPoint()))
            cursor_shape = self._check_edge(window_pos)
            if cursor_shape is not None and watched not in (self.mode_button, self.composition_button, self.close_button):
                # 在边缘按下鼠标 → 启动缩放，完全拦截事件
                self.resizing = True
                self.resize_start_pos = event.globalPosition().toPoint()
                self.resize_start_geom = self.geometry()
                return True  # 消费事件，阻止子控件处理（如文本框获焦）

        elif event.type() == QEvent.MouseButtonRelease:
            if self.resizing:
                self.end_resize()
                return True

        return super().eventFilter(watched, event)

    def end_resize(self):
        if self.resizing:
            self.resizing = False
            self.resize_start_pos = None
            self.resize_start_geom = None
            self.resize_edge = dict.fromkeys(self.resize_edge, False)
            self.unsetCursor()
            self.restore_edge_cursor()

    def restore_edge_cursor(self):
        widget = getattr(self, "_edge_widget", None)
        if widget is not None:
            self._edge_widget = None
            if self._edge_cursor is None:
                widget.unsetCursor()
            else:
                widget.setCursor(self._edge_cursor)

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow():
            self.restore_edge_cursor()
            self.unsetCursor()
            self.resizing = False
            self.drag_position = None
        super().changeEvent(event)

    def _update_resize_cursor(self, pos):
        """供 SearchPopup 自身的 mouseMoveEvent 使用（当事件直接到达父窗口时）"""
        cursor_shape = self._check_edge(pos)
        if cursor_shape is not None:
            self.setCursor(cursor_shape)
        else:
            self.unsetCursor()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            global_pos = event.globalPosition().toPoint()
            # log(f"mousePressEvent: pos={pos}, global_pos={global_pos}")
            self._update_resize_cursor(pos) # 在按下时就判断是否在边缘

            if any(self.resize_edge.values()):
                self.resizing = True
                self.resize_start_pos = global_pos
                self.resize_start_geom = self.geometry()
                # log(f"开始缩放: resize_edge={self.resize_edge}")
            # 仅当鼠标在标题栏区域（例如高度小于35）且未点击关闭按钮时，才开始拖动，并且此时不应该处于缩放状态
            elif pos.y() < 35 and not self.resizing:
                actual_widget = QApplication.widgetAt(global_pos)
                if actual_widget != self.close_button:
                    self.drag_position = global_pos - self.frameGeometry().topLeft()
                    # log(f"开始拖动: drag_position={self.drag_position}")
            event.accept()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        global_pos = event.globalPosition().toPoint()
        # log(f"mouseMoveEvent: pos={pos}, global_pos={global_pos}, resizing={self.resizing}, drag_position={self.drag_position}")

        if self.resizing:
            self._apply_resize_geometry(global_pos)

        elif event.buttons() & Qt.LeftButton and self.drag_position is not None:
            self.move(global_pos - self.drag_position)
            # log(f"拖动中: new_pos={global_pos - self.drag_position}")
        else:
            self._update_resize_cursor(pos)
        
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        # 重置所有状态
        self.resizing = False
        self.drag_position = None
        self.resize_start_pos = None
        self.resize_start_geom = None
        for k in self.resize_edge: self.resize_edge[k] = False
        self.unsetCursor()
        super().mouseReleaseEvent(event)



    def showEvent(self, event):
        self._track_draft_visibility(True)
        super().showEvent(event)

    def hide(self):
        if self.composition.flush():
            super().hide()

    def closeEvent(self, event):
        if not self.composition.flush():
            event.ignore()
            return
        super().closeEvent(event)

    def hideEvent(self, event):
        self._track_draft_visibility(False)
        self._save_mode_size()
        if self.is_continuous_mode():
            self.continuous_editor.dismiss_candidates()
        self.composition.flush()
        super().hideEvent(event)

    def _track_draft_visibility(self, visible):
        self.continuous_input_visible = self.is_continuous_mode() and visible
        self.draft_input_visible = self.input_mode != InputMode.SEARCH and visible

    def _save_mode_size(self):
        self.mode_sizes[self.input_mode] = self.size()
        if self.input_mode == InputMode.SEARCH:
            previous = self.settings.width, self.settings.height
            self.settings.width, self.settings.height = self.width(), self.height()
            if not self.settings.save():
                self.settings.width, self.settings.height = previous
                log("窗口尺寸保存失败，已保留上次的配置尺寸。")

    def is_continuous_mode(self):
        return self.input_mode == InputMode.CONTINUOUS

    def toggle_mode(self, mode):
        self.set_input_mode(InputMode.SEARCH if self.input_mode == mode else mode)
        # A checkable button toggles before clicked, even when a failed save blocks the switch.
        self.mode_button.setChecked(self.input_mode == InputMode.CONTINUOUS)
        self.composition_button.setChecked(self.input_mode == InputMode.COMPOSITION)

    def set_input_mode(self, mode):
        if self.input_mode == mode:
            return
        if self.input_mode == InputMode.COMPOSITION and not self.composition.flush():
            return
        self.restore_edge_cursor()
        self._save_mode_size()
        if self.is_continuous_mode():
            self.continuous_editor.dismiss_candidates()
        if self.input_mode == InputMode.COMPOSITION:
            self.composition.dismiss_panel()
        self.input_mode = mode
        self.popup_shadow.setEnabled(mode != InputMode.COMPOSITION)
        self._track_draft_visibility(self.isVisible())
        self.mode_button.setChecked(mode == InputMode.CONTINUOUS)
        self.composition_button.setChecked(mode == InputMode.COMPOSITION)
        self.search_debounce_timer.stop()
        self.search_box.setVisible(mode == InputMode.SEARCH)
        self.list_widget.setVisible(mode == InputMode.SEARCH)
        self.continuous_editor.setVisible(mode == InputMode.CONTINUOUS)
        self.composition.setVisible(mode == InputMode.COMPOSITION)
        dimensions = {
            InputMode.SEARCH: (250, 150, self.settings.width, self.settings.height),
            InputMode.CONTINUOUS: (360, 235, max(500, self.width()), max(320, self.height())),
            InputMode.COMPOSITION: (465, 275, max(650, self.width()), max(465, self.height())),
        }
        minimum_width, minimum_height, width, height = dimensions[mode]
        self.setMinimumSize(minimum_width, minimum_height)
        if mode in self.mode_sizes:
            self.resize(self.mode_sizes[mode])
        else:
            self.resize(width, height)
        if mode != InputMode.SEARCH:
            screen = QApplication.screenAt(self.frameGeometry().center()) or QApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                self.resize(min(self.width(), area.width()), min(self.height(), area.height()))
                self.move(max(area.left(), min(self.x(), area.right() - self.width() + 1)),
                          max(area.top(), min(self.y(), area.bottom() - self.height() + 1)))
        self._focus_mode(clear_search=False)
        # Refresh the shadow's cached source after switching the visible editor.
        self.layout().activate()
        self.popup_shadow.update()
        self.container.update()
        self.update()
        QTimer.singleShot(0, self, self.repaint)

    def _focus_mode(self, *, clear_search):
        if self.input_mode == InputMode.COMPOSITION:
            self.composition.focus_editor()
        elif self.is_continuous_mode():
            self.continuous_editor.focus_editor()
        else:
            self.search_box.setFocus()
            if clear_search:
                self.search_box.clear()
            self.update_list(self.search_box.text())

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "composition"):
            self.composition.position_panel()

    def resume_continuous_after_paste_failure(self):
        if self.is_continuous_mode() and not self.isVisible():
            self.reappear_in_place()

    def apply_global_font(self):
        app = QApplication.instance()
        baseline = app.property("quickkvSystemFont")
        if baseline is None:
            baseline = app.font()
            app.setProperty("quickkvSystemFont", baseline)
        from PySide6.QtGui import QFont
        font = QFont(baseline)
        family = getattr(self.settings, "font_family", "")
        if family:
            font.setFamily(family)
        font.setPixelSize(self.settings.font_size)
        app.setFont(font)
        self.apply_theme()
        self.composition.position_panel()

    def apply_theme(self):
        from ui.menu_theme import menu_style

        font = QApplication.font()
        family = getattr(self.settings, "font_family", "")
        if family:
            font.setFamily(family)
        font.setPixelSize(self.settings.font_size)
        self.setFont(font)
        theme = THEMES[self.settings.theme]
        font_size = self.settings.font_size
        QApplication.instance().setStyleSheet(menu_style(theme, font_size))
        self.title_label.setStyleSheet(f"color: {theme['title_color']}; font-size: {font_size-2}px; font-weight: normal; background-color: transparent; border: none; padding-left: 4px;")
        self.container.setStyleSheet(f"background-color: {theme['bg_color']}; border: 1px solid {theme['border_color']}; border-radius: 8px;")
        self.search_box.setStyleSheet(f"background-color: {theme['input_bg_color']}; color: {theme['text_color']}; border: 1px solid {theme['border_color']}; border-radius: 0px; padding: 8px; font-size: {font_size}px; margin: 0px 0px 4px 0px;")
        # 绘图代理接管了 item 的样式，这里只需设置基础样式
        self.list_widget.setStyleSheet(f"""
            QListWidget {{
                background-color: {theme['bg_color']}; /* 【最终修复】确保列表自身有坚实的背景色 */
                color: {theme['text_color']};
                border: none;
                font-size: {font_size}px;
            }}
        """)
        # 设置 QSizeGrip 的样式，使其背景色与窗口背景色一致
        self.size_grip.setStyleSheet(f"""
            QSizeGrip {{
                background-color: transparent; /* 设置为完全透明 */
                border: none;
                padding: 8px; /* 增加内边距，使其向内移动 */
                margin: -8px; /* 负外边距抵消部分 padding，使其不占用额外空间 */
            }}
        """)
        self.close_button.setStyleSheet(f"QPushButton {{ background-color: transparent; color: {theme['text_color']}; border: none; font-size: 16px; font-weight: bold; }} QPushButton:hover {{ color: white; background-color: #E81123; border-radius: 4px; }}")
        self.mode_button.setStyleSheet(
            f"QPushButton {{ color: {theme['text_color']}; background: transparent; border: 1px solid transparent;"
            f" border-radius: 4px; padding: 2px 6px; font-size: {font_size - 2}px; }}"
            f" QPushButton:hover, QPushButton:focus {{ border-color: {theme['border_color']}; }}"
            f" QPushButton:checked {{ background: {theme['item_selected_bg']}; }}"
        )
        self.composition_button.setStyleSheet(self.mode_button.styleSheet())
        self.continuous_editor.apply_theme()
        self.composition.apply_theme()
        # self._update_pin_button_style() # 应用主题时更新图钉按钮样式
        self.list_widget.viewport().update() # 强制列表刷新以应用新主题

    def show_and_focus(self):
        log("显示并聚焦搜索窗口。")
        cursor_pos = QCursor.pos()
        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        screen_geom = screen.availableGeometry(); window_size = self.size()
        pos_x = cursor_pos.x() + 15; pos_y = cursor_pos.y() + 15
        # if pos_y + window_size.height() > screen_geom.y() + screen_geom.height():
        #     log("下方空间不足，窗口向上翻转。"); pos_y = cursor_pos.y() - window_size.height() - 15
        if pos_x + window_size.width() > screen_geom.x() + screen_geom.width():
            pos_x = screen_geom.x() + screen_geom.width() - window_size.width()
        if self.input_mode != InputMode.SEARCH:
            pos_x = max(screen_geom.left(), pos_x)
            pos_y = max(screen_geom.top(), min(pos_y, screen_geom.bottom() - window_size.height() + 1))
        self.move(pos_x, pos_y)
        self.reappear_in_place()

    def reappear_in_place(self):
        """在原位重新显示窗口，并抢夺焦点"""
        self.show()
        self.activateWindow()
        self._focus_mode(clear_search=True)
        self.list_widget.viewport().update()

    def gentle_reappear(self):
        """温柔地重新显示窗口，但不抢夺焦点"""
        log("执行温柔的窗口返回...")
        if self.input_mode == InputMode.SEARCH:
            self.search_box.clear()
            self.update_list("")
        self.show() # 只显示，不激活，不设置焦点
    
    @Slot()
    def _trigger_update_list(self):
        """防抖定时器触发的实际搜索"""
        self.update_list(self.search_box.text())

    @Slot(str)
    def update_list(self, text):
        if self.input_mode == InputMode.COMPOSITION:
            if self.isVisible():
                self.composition.refresh_lookup()
            return
        if self.is_continuous_mode():
            if self.isVisible():
                self.continuous_editor.refresh_candidates()
            return

        # 根据设置动态调整横向滚动条状态
        if self.settings.word_wrap_enabled:
            self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        else:
            self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self.list_widget.clear()
        matched_blocks = self.word_manager.find_matches(
            text, self.settings.multi_word_search, self.settings.pinyin_initial_search
        )
        
        for block in matched_blocks:
            item = QListWidgetItem(block['full_content'])
            item.setData(Qt.UserRole, block)
            self.list_widget.addItem(item)
            
        if self.list_widget.count() > 0: self.list_widget.setCurrentRow(0)
    
    @Slot("QListWidgetItem")
    def on_item_selected(self, item):
        self.suggestion_selected.emit(item.text())
        self.hide()

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Escape:
            self.hide()
        elif key in [Qt.Key_Return, Qt.Key_Enter] and self.search_box.hasFocus():
             if self.list_widget.currentItem(): self.on_item_selected(self.list_widget.currentItem())
        elif key == Qt.Key_Down and self.search_box.hasFocus() and self.list_widget.count() > 0: self.list_widget.setFocus()
        elif key == Qt.Key_Up and self.list_widget.hasFocus() and self.list_widget.currentRow() == 0: self.search_box.setFocus()
        else: super().keyPressEvent(event)

    def show_search_box_context_menu(self, pos, search_box=None):
        if not self.controller:
            return
        search_box = self.search_box if search_box is None else search_box
        menu = QMenu(self)
        
        # 创建“添加到词库”子菜单
        add_to_library_menu = QMenu("添加到词库", self)

        writable_targets = self.controller.get_writable_library_targets() if self.controller else []
        populate_library_target_menu(
            add_to_library_menu,
            writable_targets,
            lambda target_path: self.add_from_search_box_to_specific_library(target_path, search_box),
        )
        
        menu.addMenu(add_to_library_menu)
        
        # 应用主题

        menu.exec(search_box.mapToGlobal(pos))
        menu.deleteLater()

    def add_from_search_box_to_specific_library(self, target_path, search_box=None):
        text = (self.search_box if search_box is None else search_box).text()
        if text:
            self.controller.add_entry(text, target_path)

    def show_list_widget_context_menu(self, pos, results=None):
        if not self.controller:
            return
        results = self.list_widget if results is None else results
        item = results.itemAt(pos)
        if not item: return
        
        selected_block = item.data(Qt.UserRole)
        if not selected_block: return

        menu = QMenu(self)
        
        if selected_block.get('is_clipboard', False):
            # 剪贴板历史的右键菜单
            add_to_library_menu = QMenu("添加到词库", self)
            writable_targets = self.controller.get_writable_library_targets() if self.controller else []
            populate_library_target_menu(
                add_to_library_menu,
                writable_targets,
                lambda target_path: self.controller.move_clipboard_item_to_library(
                    selected_block['full_content'], target_path
                ),
            )
            menu.addMenu(add_to_library_menu)

        else:
            # 普通词库的右键菜单
            favorite_action = QAction("取消收藏" if selected_block.get('is_favorite') else "收藏", self)
            favorite_action.triggered.connect(lambda checked=False, b=selected_block: self.controller.toggle_block_favorite(b))
            menu.addAction(favorite_action)

            menu.addSeparator()

        edit_action = QAction("编辑", menu)
        edit_action.triggered.connect(lambda: self.controller.edit_entry(selected_block))
        menu.addAction(edit_action)

        delete_action = QAction("删除", menu)
        delete_action.triggered.connect(lambda: self.controller.delete_entry(selected_block))
        menu.addAction(delete_action)
        
        # 应用主题
             
        menu.exec(results.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def add_from_search_box(self):
        text = self.search_box.text()
        if text:
            self.controller.add_entry(text)

    def edit_item(self, item):
        selected_block = item.data(Qt.UserRole)
        if selected_block:
            self.controller.edit_entry(selected_block)

    def delete_item(self, item):
        selected_block = item.data(Qt.UserRole)
        if selected_block:
            self.controller.delete_entry(selected_block)

    def add_clipboard_item_to_library(self, item):
        text = item.text().replace('- ', '', 1).strip()
        self.controller.add_entry(text)
