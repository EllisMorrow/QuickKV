import html

from ui.output_feedback import OutputFeedback

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QTextBrowser, QVBoxLayout, QWidget,
)

from core.config import THEMES
from core.continuous_matcher import ContinuousMatcher
from ui.candidate_text import highlighted_html
from ui.continuous_candidates import ContinuousCandidateDelegate, presentation


_VISIBLE_ROWS = 5


class PanelResizeHandle(QLabel):
    resized = Signal(int, int)
    finished = Signal()

    def __init__(self, panel):
        super().__init__("◢", panel)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedSize(16, 16)
        self.setCursor(Qt.SizeFDiagCursor)
        self.setToolTip("拖动调整宽度和高度")
        self._origin = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._origin = event.globalPosition().toPoint()
            self._size = self.parentWidget().size()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._origin is not None:
            delta = event.globalPosition().toPoint() - self._origin
            self.resized.emit(self._size.width() + delta.x(), self._size.height() + delta.y())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._origin is not None:
            self._origin = None
            self.finished.emit()
            event.accept()


class ContinuousEditor(QWidget):
    submit_requested = Signal(str)
    copy_requested = Signal(str)
    escape_requested = Signal()
    entry_inserted = Signal(dict)

    def __init__(self, word_manager, settings, parent=None):
        super().__init__(parent)
        self.word_manager = word_manager
        self.settings = settings
        self.expand_entry = None
        self._matcher = ContinuousMatcher(word_manager, settings)
        self._last_draft = ""
        self._replacement = None
        self._rendered_query = None
        self._manual = False
        self._ime_widget = None
        self._pending = False
        self._reserve_preview = False

        self.editor = QPlainTextEdit()
        self.editor.setAccessibleName("草稿正文")
        self.editor.setPlaceholderText("在这里写正文")

        self.candidates = QFrame(self.editor)
        self.candidates.setObjectName("continuousCandidates")
        overlay = QVBoxLayout(self.candidates)
        overlay.setContentsMargins(4, 4, 4, 4)
        overlay.setSpacing(2)
        self.lookup = QLineEdit()
        self.lookup.setAccessibleName("找词")
        self.lookup.setPlaceholderText("搜索词库…")
        self.range_label = QLabel()
        self.range_label.setTextFormat(Qt.PlainText)
        self.results = QListWidget()
        self.results.setAccessibleName("可插入的词条")
        self.results.setFocusPolicy(Qt.NoFocus)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results.setUniformItemSizes(True)
        self.results.setMouseTracking(True)
        self.results.setItemDelegate(ContinuousCandidateDelegate(settings, self.results))
        overlay.addWidget(self.lookup)
        overlay.addWidget(self.range_label)
        overlay.addWidget(self.results)
        self.candidates.hide()

        self.preview = QTextBrowser(self.editor)
        self.preview.setObjectName("continuousPreview")
        self.preview.setAccessibleName("完整词条预览")
        self.preview.setFocusPolicy(Qt.NoFocus)
        self.preview.setOpenLinks(False)
        self.preview.document().setDocumentMargin(9)
        self.preview.hide()
        self._panel_sizes = dict(getattr(settings, "continuous_sizes", {}))
        self._resize_handles = {}
        for name, panel in (("candidates", self.candidates), ("preview", self.preview)):
            handle = PanelResizeHandle(panel)
            handle.resized.connect(lambda w, h, key=name: self._resize_panel(key, w, h))
            handle.finished.connect(self._save_panel_sizes)
            self._resize_handles[name] = handle

        self.lookup_button = QPushButton("找词")
        self.lookup_button.setToolTip("找词（Ctrl+J）")
        self.copy_button = QPushButton("复制")
        self.recover_button = QPushButton("恢复上次草稿")
        self.send_button = QPushButton("落字")
        footer_widget = QWidget(self)
        footer_widget.setObjectName("editorOutputFooter")
        footer_widget.setStyleSheet("QWidget#editorOutputFooter { border: none; background: transparent; }")
        footer = QHBoxLayout(footer_widget)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(4)
        footer.addWidget(self.lookup_button)
        footer.addWidget(self.copy_button)
        footer.addWidget(self.recover_button)
        footer.addStretch()
        footer.addWidget(self.send_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.editor, 1)
        layout.addWidget(footer_widget)
        self.output_status = OutputFeedback(footer_widget)

        self._timer = QTimer(self, singleShot=True, interval=160)
        self._timer.timeout.connect(self._refresh_results)
        self._after_input = QTimer(self, singleShot=True, interval=0)
        self._after_input.timeout.connect(self._refresh_after_input)
        self.editor.installEventFilter(self)
        self.lookup.installEventFilter(self)
        self.editor.textChanged.connect(self._draft_changed)
        self.editor.cursorPositionChanged.connect(self.dismiss_candidates)
        self.editor.selectionChanged.connect(self.dismiss_candidates)
        self.editor.updateRequest.connect(self._position_candidates)
        self.lookup.textChanged.connect(self._queue_lookup)
        self.results.itemClicked.connect(self._accept)
        self.results.itemEntered.connect(self.results.setCurrentItem)
        self.results.currentItemChanged.connect(self._update_preview)
        self.lookup_button.clicked.connect(self._open_lookup)
        self.send_button.clicked.connect(self._submit)
        self.copy_button.clicked.connect(self._copy)
        self.recover_button.clicked.connect(self._recover)
        self.apply_theme()
        self._update_footer()

    def apply_theme(self):
        theme = THEMES[self.settings.theme]
        self.setStyleSheet(f"""
            QPlainTextEdit, QLineEdit, QListWidget {{
                background: {theme['input_bg_color']};
                color: {theme['text_color']};
                border: 1px solid {theme['border_color']};
                font-size: {self.settings.font_size}px;
            }}
            QPlainTextEdit {{ padding: 5px; }}
            QFrame#continuousCandidates, QTextBrowser#continuousPreview {{
                background: {theme['bg_color']};
                border: 1px solid {theme['border_color']};
                border-radius: 7px;
                color: {theme['text_color']};
                font-size: {self.settings.font_size}px;
            }}
            QListWidget::item:selected {{
                background: {theme['item_selected_bg']};
                color: {theme['item_selected_text']};
            }}
            QLabel {{ background: transparent; border: none; color: {theme['text_color']}; }}
            QPushButton {{
                background: {theme['input_bg_color']};
                color: {theme['text_color']};
                border: 1px solid {theme['border_color']};
                border-radius: 3px;
                padding: 4px;
            }}
            QPushButton:hover {{ background: {theme['item_hover_bg']}; }}
            QPushButton:disabled {{ color: {theme['title_color']}; }}
        """)
        self._update_preview()
        self._position_candidates()

    def report_output(self, text):
        self.output_status.display(text)

    def focus_editor(self):
        self.editor.setFocus()

    def has_draft(self):
        return not self.editor.document().isEmpty()

    def set_submission_pending(self, pending):
        self._pending = pending
        self.editor.setReadOnly(pending)
        self.dismiss_candidates()
        self._update_footer()

    def complete_submission(self, snapshot):
        self._last_draft = snapshot
        if self.editor.toPlainText() == snapshot:
            self.editor.clear()
        self._update_footer()

    def _recover(self):
        if not self.has_draft() and self._last_draft:
            self.editor.setPlainText(self._last_draft)
            self.editor.moveCursor(QTextCursor.End)
            self.focus_editor()

    def _draft_changed(self):
        self.dismiss_candidates()
        self._update_footer()

    def _update_footer(self):
        enabled = not self._pending and self.has_draft()
        self.send_button.setEnabled(enabled)
        self.copy_button.setEnabled(enabled)
        self.lookup_button.setEnabled(not self._pending)
        self.recover_button.setVisible(bool(self._last_draft) and not self.has_draft())
        self.recover_button.setEnabled(not self._pending)

    def _submit(self):
        if not self._pending and not self._manual and self._ime_widget is None:
            text = self.editor.toPlainText()
            if text.strip():
                self.dismiss_candidates()
                self.submit_requested.emit(text)

    def _copy(self):
        if not self._pending and self._ime_widget is None and self.has_draft():
            self.dismiss_candidates()
            self.copy_requested.emit(self.editor.toPlainText())

    def dismiss_candidates(self):
        was_open = not self.candidates.isHidden()
        self._timer.stop()
        self._manual = False
        self._replacement = None
        self._rendered_query = None
        self.candidates.hide()
        self.preview.hide()
        return was_open

    def hideEvent(self, event):
        self._after_input.stop()
        self.dismiss_candidates()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self._ime_widget is not None:
            event.accept()
            return
        super().keyPressEvent(event)

    @property
    def matcher(self):
        if self._matcher.word_manager is not self.word_manager:
            self._matcher = ContinuousMatcher(self.word_manager, self.settings)
        return self._matcher

    def _index_entries(self):
        self.matcher._index_entries()

    def _prefix_matches(self, query):
        return self.matcher._prefix_matches(query)

    def _automatic_match(self, cursor):
        # Qt offsets count UTF-16 units. Limit the examined context even on a long line.
        position = cursor.position()
        start = max(cursor.block().position(), position - 65)
        context = QTextCursor(cursor)
        context.setPosition(start)
        context.setPosition(position, QTextCursor.KeepAnchor)
        before = context.selectedText()
        context.setPosition(position)
        context.movePosition(QTextCursor.NextCharacter, QTextCursor.KeepAnchor)
        after = context.selectedText()
        return self.matcher.automatic_match(before, after)

    def _show_automatic(self):
        if self._manual or self._pending or self._ime_widget is not None or not self.editor.hasFocus():
            return
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            return
        fragment, matches = self._automatic_match(cursor)
        if not matches:
            self.dismiss_candidates()
            return
        end = cursor.position()
        start = end - len(fragment.encode("utf-16-le")) // 2
        self._replacement = (self.editor.document().revision(), start, end)
        self._render_results(fragment, matches, query=fragment)

    def _open_lookup(self):
        if self._pending or self._ime_widget is not None:
            return
        self._timer.stop()
        self._after_input.stop()
        cursor = self.editor.textCursor()
        self._replacement = (
            self.editor.document().revision(), cursor.selectionStart(), cursor.selectionEnd()
        )
        self._manual = True
        self.lookup.blockSignals(True)
        self.lookup.setText(cursor.selectedText().replace("\u2029", " "))
        self.lookup.blockSignals(False)
        self._update_lookup()
        self.lookup.setFocus()
        self.lookup.selectAll()

    def _update_lookup(self):
        if not self._manual or self._ime_widget is self.lookup:
            return
        query = self.lookup.text().strip()
        matches = self.matcher.lookup(query)
        _, start, end = self._replacement
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        self._render_results(cursor.selectedText(), matches, query=query)

    def _queue_lookup(self):
        if not self._manual:
            return
        self.results.clear()
        self.results.hide()
        self.range_label.setText("正在查找…" if self._ime_widget is None else "")
        self._position_candidates()
        self._timer.start()

    def _refresh_results(self):
        if self._manual:
            self._update_lookup()
        else:
            self._show_automatic()

    def refresh_candidates(self):
        if self._manual:
            self._update_lookup()
        elif not self.candidates.isHidden():
            if self.editor.hasFocus():
                self._show_automatic()
            else:
                self.dismiss_candidates()

    def _refresh_after_input(self):
        if self._ime_widget is not None:
            return
        if self._manual and self.lookup.hasFocus():
            self._update_lookup()
        elif self.editor.hasFocus():
            self._timer.start()

    @staticmethod
    def _candidate_identity(block):
        return block.get("entry_id") or (block.get("source_path"), block["full_content"])

    def _render_results(self, fragment, matches, *, query):
        render_key = (self._manual, query, self._replacement)
        current = self.results.currentItem()
        retained = (
            self._candidate_identity(current.data(Qt.UserRole))
            if current is not None and self._rendered_query == render_key else None
        )
        self._rendered_query = render_key
        self.lookup.setVisible(self._manual)
        snippet = fragment.replace("\u2029", " ").replace("\t", " ")
        if len(snippet) > 18:
            snippet = snippet[:17] + "…"
        context = f"替换「{snippet}」" if snippet else "插入光标处"
        self.range_label.setText(f"{context} · Tab 插入" if matches else "没有匹配词条")
        self.results.clear()
        self._reserve_preview = any(
            self._needs_preview(block, min(360, self.editor.viewport().width())) for block in matches
        )
        row = 0
        for index, block in enumerate(matches):
            item = QListWidgetItem(block["parent"])
            item.setData(Qt.UserRole, block)
            self.results.addItem(item)
            if retained is not None and self._candidate_identity(block) == retained:
                row = index
        if matches:
            self.results.setCurrentRow(row)
        self.results.setVisible(bool(matches))
        self.candidates.show()
        self._update_preview()

    def _needs_preview(self, block, width):
        title, newline, _ = block["full_content"].partition("\n")
        if newline:
            return True
        padding = 20
        if getattr(self.settings, "show_source_enabled", False) and block.get("source_path"):
            padding += int(width * .34)
        return self.results.fontMetrics().horizontalAdvance(title.removeprefix("- ")) > width - padding

    def _update_preview(self, *_):
        item = self.results.currentItem()
        if self.candidates.isHidden() or item is None:
            self.preview.hide()
            return
        block = item.data(Qt.UserRole)
        bounds_width = self.editor.viewport().width()
        if self._needs_preview(block, self._candidate_width(bounds_width)):
            text, leading, colors = presentation(block, self.settings)
            theme = THEMES[self.settings.theme]
            wrap = getattr(self.settings, "word_wrap_enabled", False)
            self.preview.setLineWrapMode(QTextBrowser.WidgetWidth if wrap else QTextBrowser.NoWrap)
            self.preview.setHtml(highlighted_html(text, colors, theme["text_color"], offset=leading, anchor=True))
            self.preview.show()
            self._position_candidates()
            if colors:
                self.preview.scrollToAnchor("match")
        else:
            self.preview.hide()
            self._position_candidates()

    def _resize_panel(self, name, width, height):
        self._panel_sizes[name] = (max(100, width), max(50, height))
        self._position_candidates()

    def _save_panel_sizes(self):
        previous = getattr(self.settings, "continuous_sizes", None)
        if previous is None or previous == self._panel_sizes:
            return
        self.settings.continuous_sizes = dict(self._panel_sizes)
        if self.settings.save() is False:
            self.settings.continuous_sizes = previous

    def _candidate_width(self, available):
        preferred, _ = self._panel_sizes.get("candidates", (0, 0))
        if self._reserve_preview and available >= 320:
            limit = available - 126
            default = min(360, available * 46 // 100)
        else:
            limit, default = available, min(360, available)
        return min(preferred or default, limit)

    def _position_candidates(self, *_):
        if self.candidates.isHidden() or self._replacement is None:
            return
        viewport = self.editor.viewport()
        bounds = viewport.geometry()
        has_preview = not self.preview.isHidden()
        side_by_side = self._reserve_preview and bounds.width() >= 320
        width = self._candidate_width(bounds.width())
        if width <= 0:
            return
        if self.results.count():
            row = self.results.sizeHintForRow(0)
            height = min(_VISIBLE_ROWS, self.results.count()) * row + 2
            reserve = self.lookup.sizeHint().height() if self._manual else 0
            if has_preview and not side_by_side:
                reserve += min(90, bounds.height() // 2)
            _, preferred_height = self._panel_sizes.get("candidates", (0, 0))
            if preferred_height:
                layout = self.candidates.layout()
                margins = layout.contentsMargins()
                chrome = margins.top() + margins.bottom()
                for label in (self.lookup, self.range_label):
                    if not label.isHidden():
                        chrome += label.sizeHint().height() + layout.spacing()
                height = max(row + 2, preferred_height - chrome)
            self.results.setFixedHeight(min(height, max(row + 2, bounds.height() - reserve - 32)))
        height = self.candidates.sizeHint().height()
        caret = self.editor.cursorRect().translated(bounds.topLeft())
        gap = 6
        preferred_width, preferred_height = self._panel_sizes.get("preview", (0, 0))
        preview_width = (min(preferred_width or 420, bounds.width() - width - gap)
                         if side_by_side else min(preferred_width or width, bounds.width()))
        total_width = width + gap + preview_width if side_by_side else max(width, preview_width) if has_preview else width
        remaining = max(1, bounds.height() - height - gap)
        preview_height = (min(preferred_height or 320, bounds.height()) if side_by_side
                          else min(preferred_height or 240, remaining))
        total_height = height + gap + preview_height if has_preview and not side_by_side else height
        x = max(bounds.left(), min(caret.left(), bounds.right() - total_width + 1))
        below = caret.bottom() + 3
        y = below if below + total_height <= bounds.bottom() + 1 else caret.top() - total_height - 3
        y = max(bounds.top(), min(y, bounds.bottom() + 1 - total_height))
        self.candidates.setGeometry(x, y, width, height)
        self.candidates.raise_()
        if has_preview:
            if side_by_side:
                preview_x = x + width + gap
                preview_y = min(y, bounds.bottom() - preview_height + 1)
            else:
                preview_x, preview_y = x, y + height + gap
            self.preview.setGeometry(preview_x, preview_y, preview_width, preview_height)
            self.preview.raise_()
        for handle in self._resize_handles.values():
            panel = handle.parentWidget()
            handle.move(panel.width() - handle.width(), panel.height() - handle.height())
            handle.raise_()

    def _accept(self, item):
        if self._ime_widget is not None or self._replacement is None or not self.expand_entry:
            return
        revision, start, end = self._replacement
        document = self.editor.document()
        if document.revision() != revision:
            self.dismiss_candidates()
            return
        block = item.data(Qt.UserRole)
        self.dismiss_candidates()
        self.focus_editor()
        expanded = self.expand_entry(block)
        if expanded is None or document.revision() != revision:
            return
        cursor = self.editor.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        cursor.beginEditBlock()
        cursor.insertText(expanded)
        cursor.endEditBlock()
        self.editor.setTextCursor(cursor)
        self.focus_editor()
        self.entry_inserted.emit(block)

    def eventFilter(self, watched, event):
        if watched not in (self.editor, self.lookup):
            return super().eventFilter(watched, event)
        kind = event.type()
        if kind == QEvent.InputMethod:
            self._ime_widget = watched if event.preeditString() else None
            if watched is self.editor:
                self.dismiss_candidates()
                if event.commitString() and self._ime_widget is None:
                    self._after_input.start()
            elif self._ime_widget is self.lookup:
                self._queue_lookup()
            else:
                self._after_input.start()
        elif kind == QEvent.FocusOut and self._ime_widget is watched:
            self._ime_widget = None
        elif kind == QEvent.KeyPress and self._ime_widget is None:
            return self._handle_key(watched, event)
        return super().eventFilter(watched, event)

    def _handle_key(self, watched, event):
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key_Escape and modifiers == Qt.NoModifier:
            if self.dismiss_candidates():
                self.focus_editor()
            else:
                self.escape_requested.emit()
            return True
        if watched is self.editor and modifiers == Qt.ControlModifier:
            if key == Qt.Key_J:
                self._open_lookup()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self._submit()
                return True
        if modifiers == Qt.NoModifier and not self.candidates.isHidden() and self.results.count():
            if key in (Qt.Key_Up, Qt.Key_Down):
                direction = -1 if key == Qt.Key_Up else 1
                self.results.setCurrentRow((self.results.currentRow() + direction) % self.results.count())
                return True
            if key == Qt.Key_Tab:
                self._accept(self.results.currentItem())
                return True
        if watched is self.editor and not event.matches(QKeySequence.Paste) and not modifiers & (
            Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        ):
            if event.text().isprintable() or key in (Qt.Key_Backspace, Qt.Key_Delete):
                # The editor updates its text and cursor synchronously after the filter.
                self._after_input.start()
        return False
