"""主窗口阅读导航，与既有编辑标签共用单个 WebEngine。"""
import json
from pathlib import Path

from PySide6.QtGui import QColor, QTextCursor, QTextFormat
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QTextBrowser, QTextEdit, QVBoxLayout)

from doc_tool.ui.content.editor_highlight import MarkdownHighlighter, _LineNumberedEdit
from doc_tool.ui.styles import theme_events, theme_tokens
from doc_tool.application.content.tree import build_tree


class _SourceView(_LineNumberedEdit):
    """独立的只读文档，选区与高亮不改变编辑器的光标、撤销或脏状态。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('sourceView')
        self.setAccessibleName('Markdown 源码（只读）')
        self.setReadOnly(True)
        self.setAcceptDrops(False)
        self.setUndoRedoEnabled(False)
        self.highlighter = MarkdownHighlighter(self.document())
        self.cursorPositionChanged.connect(self.highlight_current)
        theme_events(QApplication.instance()).changed.connect(self.refresh_theme)
        self.path = None

    def line_number_area_width(self):
        return 24 + self.fontMetrics().horizontalAdvance(str(max(99, self.blockCount())))

    def refresh_theme(self):
        self.highlighter.refresh_theme()
        self.highlight_current()

    def highlight_current(self):
        row = QTextEdit.ExtraSelection()
        row.format.setBackground(QColor(theme_tokens()['running_hl']))
        row.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        row.cursor = self.textCursor()
        row.cursor.clearSelection()
        self.setExtraSelections([row])

    def locate(self, line):
        block = self.document().findBlockByNumber(max(0, int(line) - 1))
        if block.isValid():
            self.setTextCursor(QTextCursor(block))
            self.highlight_current()
            self.centerCursor()


class ChangeReader:
    def __init__(self, window, workspace):
        self.window = window
        self.ws = workspace
        self.bar = window._project_bar
        self.host = workspace.tabs_host
        self.reading = True
        self.initial = True
        self.saved_scroll = {}
        self.navigated = False
        self.index = -1
        self.jump = False
        self.target = None
        self.transient = None
        self.restore_scroll = {}
        self.source_visible = False
        self.source_jump = False
        self.source = _SourceView(self.host)
        self.source.hide()
        self.host.layout().addWidget(self.source, 1)
        self._sync_source_controls(False)
        self._deleted_path = None
        self.deleted = QTextBrowser(self.host)
        self.deleted.setObjectName('deletedChapter')
        self.deleted.hide()
        self.host.layout().addWidget(self.deleted, 1)
        self.bar.set_position(-1, 0)
        self.bar.comment.setEnabled(False)
        self.bar.edit.setText('编辑源文')
        self.bar.edit.setEnabled(False)
        self.host._tabs.tabBar().hide()
        self.window._nav_bar.hide()
        self.window._mainflow_next_button.hide()
        self.window._history_btn.hide()
        self.window._comparison.setText('正在读取章节…')
        self.window._comparison.setToolTip('正在建立索引，完成后可编辑和批注')
        self.window._comparison.show()
        self._build_composer()
        workspace.reviewChanged.connect(self.apply)

    @property
    def can_write(self):
        return self.ws._writable and self.ws.is_index_ready()

    def open_initial(self, files):
        first = next((p for p in files if Path(p).name not in ('_revision_record.md', '_index.md')), files[0])
        self.ws.open_file(first, source='初始阅读')

    def start(self):
        files = self.ws._index.all_files() if self.ws._index else []
        ed = self.host.current_editor()
        if ed:
            # 先读后建完索引时，仅更新权限和目录，保留用户正在看的源码或正文位置。
            self.opened(ed.current_rel_path())
            self.ws._tree.set_current(ed.current_rel_path())
            self.ws._tree.select_file(ed.current_rel_path())
        elif files:
            self.open_initial(files)
        else:
            self.deleted.setPlainText('没有可阅读的章节。可从「文件」新建或导入项目。')
            self.deleted.show()
            self.host._tabs.hide()
        self.window._comparison.setText('正在检测改动…')
        self.window._comparison.setToolTip('正在与已有版本比较')
        self.ws.schedule_review()

    def _sync_source_controls(self, available=True):
        self.bar.views.setEnabled(available)
        self.bar.views.setVisible(self.reading)
        self.window._view_source_action.setEnabled(available)
        selected = self.bar.source if self.source_visible else self.bar.body
        selected.setChecked(True)
        self.bar.edit_source.setText('编辑' if self.reading else '返回正文')
        self.bar.edit_source.setToolTip('从当前行开始编辑 Markdown' if self.source_visible else self.bar.edit.text())
        self.bar.edit.setEnabled(available and (self.can_write or not self.reading))
        self.bar.refresh_action_overflow()

    def show_source(self):
        ed = self.host.current_editor()
        if self.source_visible or not ed or not self.deleted.isHidden():
            return
        self.navigated = True
        editing = not self.reading
        if editing:
            self.set_mode('read')
            self.window._sync_view_controls()
        self.source_visible = True
        self.source_jump = True
        self.opened(ed.current_rel_path())
        self.source.setFocus()
        if editing:
            self.source.locate(ed._editor.textCursor().blockNumber() + 1)
            return
        browser = ed._preview._fidelity_browser
        if (not browser or not browser._page_ready or browser._editor_panel is not ed
                or ed._preview._current_text != ed.plain_text() or ed._preview._awaiting_content):
            return
        # 跨进程结果可能晚于切章、关闭项目或用户手动选择源码。
        cursor = self.source.textCursor()
        review_index = self.index
        scroll = self.source.verticalScrollBar().value()

        def locate(line):
            if (line and not self.ws._closing and self.source_visible and self.index == review_index
                    and self.host.current_editor() is ed and not self.source.textCursor().hasSelection()
                    and self.source.textCursor() == cursor and self.source.verticalScrollBar().value() == scroll):
                self.source.locate(line)

        browser.page().runJavaScript(
            "Number(window.readingTarget?.(document.getElementById('preview-container'))?.dataset.lineStart || 0)",
            locate)

    def show_body(self):
        self.source_visible = False
        self.source.hide()
        ed = self.host.current_editor()
        if ed and self.deleted.isHidden():
            self.opened(ed.current_rel_path())

    def set_mode(self, mode):
        if not self.deleted.isHidden():
            return
        source_line = self.source.textCursor().blockNumber() + 1 if self.source_visible else None
        self.source_visible = False
        self.source.hide()
        if source_line:
            self.jump = False
        if self.reading and mode != 'read':
            self.saved_scroll.update(self.reading_position())
        self.reading = mode == 'read'
        self.host._tabs.tabBar().setVisible(not self.reading)
        self.window._nav_bar.setVisible(not self.reading)
        self.window._history_btn.setVisible(not self.reading)
        self.window._mainflow_next_button.setVisible(not self.reading)
        if not self.reading:
            self.window._refresh_mainflow_advice()
            self.transient = None
        self.bar.edit.setText('编辑源文' if self.reading else '返回正文')
        ed = self.host.current_editor()
        if ed:
            if self.reading and self.jump:
                self.saved_scroll.pop(ed.current_rel_path(), None)
            ed.set_view_mode(mode)
            if not self.reading:
                self.navigated = True
                self.ws.edit_mode = mode
                ed._editor.setFocus()
                if source_line:
                    ed.highlight_line(source_line)
            self.opened(ed.current_rel_path())
        self.bar.refresh_action_overflow()

    def reading_position(self):
        ed = self.host.current_editor()
        if not ed or not self.reading or not self.deleted.isHidden():
            return {}
        browser = ed._preview._fidelity_browser
        if browser and browser._page_ready and browser._editor_panel is ed:
            return {ed.current_rel_path(): int(browser.page().scrollPosition().y())}
        return {}

    def clear_chapter(self):
        self._deleted_path = None
        self.source_visible = False
        self.source_jump = self.jump = False
        self.source.hide()
        self.source.clear()
        self.source.path = None
        self.host._tabs.setVisible(self.deleted.isHidden())
        self._sync_source_controls(False)
        self.bar.comment.setEnabled(False)

    def opened(self, path):
        ed = self.host.current_editor()
        if not ed or ed.current_rel_path() != path:
            return
        self._deleted_path = None
        self.deleted.hide()
        self.host._tabs.setVisible(not self.source_visible)
        self.source.setVisible(self.source_visible)
        self._sync_source_controls()
        if not hasattr(ed, 'show_changes'):
            ed._editor.textChanged.connect(self.ws.schedule_review)
        self.bar.comment.setEnabled(self.can_write)
        ed.show_changes = self.paint
        ed.comment_at = self.comment_at
        if self.reading and ed.view_mode() != 'read':
            ed.set_view_mode('read')
        elif not self.reading and ed.view_mode() == 'read':
            ed.set_view_mode(getattr(self.ws, 'edit_mode', 'write'))
        self.paint(ed)

    def apply(self, review):
        if self.ws is not self.window._content_workspace or self.ws._closing:
            return
        self.window._comparison.setText(review.summary + (' · 重试' if review.error else ''))
        detail = '\n'.join(review.unavailable) or '点击重新检测改动'
        self.window._comparison.setToolTip(f'{review.summary}\n{detail}')
        marks = {c.path: 'modified' if c.line else 'deleted' for c in review.changes}
        marks.update({p: 'modified' for p in review.styles})
        paths = list(review.texts) + [c.path for c in review.changes if not c.line]
        if not review.error and set(paths) != {item.rel_path for item in self.ws._tree._items if item.is_file}:
            self.ws._tree.set_items(build_tree(paths))
            self.ws._tree.select_file(self.ws.current_file() or '')
        self.ws._tree.set_status(marks)
        ed = self.host.current_editor()
        auto = self.initial and self.reading and not self.navigated and not getattr(ed, 'reading_started', False)
        self.initial = False
        if not auto or review.changes:
            self.restore_scroll.clear()
        deleted_paths = {c.path for c in review.changes if not c.line}
        if not self.deleted.isHidden() and self._deleted_path not in deleted_paths and ed:
            self.opened(ed.current_rel_path())
        self.index = min(self.index, len(review.changes)-1)
        self.bar.set_position(self.index, len(review.changes))
        if auto and review.changes:
            self.go(0)
        elif ed:
            self.paint(ed)

    def go(self, index):
        review = self.ws.review
        if not review or not 0 <= index < len(review.changes):
            return
        item = review.changes[index]
        self.index = index
        self.bar.set_position(index, len(review.changes))
        self.jump = True
        self.source_jump = self.source_visible
        if not self.reading:
            self.set_mode('read')
            self.window._sync_view_controls()
        if not item.line:
            self.jump = self.source_jump = False
            self.ws._tree.set_current(item.path)
            self.ws._tree.select_file(item.path)
            self.host._tabs.hide()
            self.source_visible = False
            self.source.hide()
            self._sync_source_controls(False)
            self._deleted_path = item.path
            self.deleted.setPlainText('已删除章节 · ' + Path(item.path).stem + '\n\n' + item.old)
            self.deleted.show()
            self.bar.comment.setEnabled(False)
            self.bar.edit.setEnabled(False)
            return
        self.ws.open_file(item.path, source='改动定位')
        self.window._sync_view_controls()

    def paint(self, ed):
        if self.ws._closing or ed is not self.host.current_editor() or not self.reading or not self.deleted.isHidden():
            return
        review = self.ws.review
        path = ed.current_rel_path()
        text = ed.plain_text()
        items = []
        active = -1
        if review and review.texts.get(path) == text.lstrip('\ufeff'):
            for i, change in enumerate(review.changes):
                if change.path != path:
                    continue
                if i == self.index:
                    active = len(items)
                items.append(dict(change.public(), spans=change.spans, old=change.old,
                                  oldPart=change.old_part, after=change.after))
        if self.bar.edit.isEnabled() != self.can_write:
            self._sync_source_controls()
        if self.source_visible:
            self.bar.comment.setEnabled(self.can_write)
            if self.source.path != path or self.source.toPlainText() != text:
                self.source.path = path
                self.source.setPlainText(text)
                self.source.locate(items[active]['line'] if active >= 0 else 1)
            elif self.source_jump and active >= 0:
                self.source.locate(items[active]['line'])
            self.source_jump = False
            return
        preview = ed._preview
        browser = preview._fidelity_browser
        if not browser or not browser._page_ready:
            if active >= 0:
                preview.scroll_to_line(items[active]['line'])
            return
        self.bar.comment.setEnabled(self.can_write and preview._current_text == text)
        if preview._current_text != text:
            from doc_tool.application.content.module_refs import scan_directives
            slots = scan_directives(text).slots
            if slots:
                line = slots[0].startLine
                self.window._comparison.setText(f'模块已展开 · 请核对源文第 {line} 行引用')
                if self.jump and not preview._awaiting_content:
                    preview.scroll_to_line(line)
                    self.jump = False
            else:
                self.window._comparison.setText('正文映射已变化 · 请核对源文')
            items = []
            active = -1
        args = [items, active, self.jump and active >= 0, self.can_write and preview._current_text == text]
        if browser._editor_panel is not ed:
            return
        browser.page().runJavaScript('window.reviewChapter?.(...' + json.dumps(args) + ')')
        if (not self.initial and path in self.restore_scroll and not preview._awaiting_content
                and not self.navigated and not getattr(ed, 'reading_started', False)):
            offset = max(0, self.restore_scroll.pop(path))
            browser.page().runJavaScript(f'window.scrollTo(0, {offset})')
        if not preview._awaiting_content and path in self.saved_scroll:
            offset = self.saved_scroll.pop(path)
            if not self.jump:
                browser.page().runJavaScript(f'window.scrollTo(0, {offset})')
        if not preview._awaiting_content and (
                active >= 0 or (review is not None and review.texts.get(path) == text.lstrip('\ufeff'))):
            self.jump = False

    def _build_composer(self):
        frame = self.composer = QFrame(self.host)
        layout = QVBoxLayout(frame)
        self.quote = QLabel(frame)
        self.quote.setWordWrap(True)
        from PySide6.QtCore import Qt
        self.quote.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.quote)
        row = QHBoxLayout()
        self.author = QLineEdit(frame)
        self.author.setPlaceholderText('署名')
        self.author.setMaximumWidth(110)
        self.message = QLineEdit(frame)
        self.message.setPlaceholderText('哪里需要修改？')
        send = QPushButton('提交批注', frame)
        send.clicked.connect(self.submit)
        self.message.returnPressed.connect(self.submit)
        cancel = QPushButton('取消', frame)
        cancel.clicked.connect(self.cancel)
        for w in (self.author, self.message, send, cancel):
            row.addWidget(w)
        layout.addLayout(row)
        self.host.layout().addWidget(frame)
        frame.hide()

    def comment(self):
        ed = self.host.current_editor()
        if not ed or not self.can_write or not self.deleted.isHidden():
            return
        if self.source_visible:
            cursor = self.source.textCursor()
            self.comment_at(ed, cursor.blockNumber() + 1, cursor.block().text()[:240])
            return
        browser = ed._preview._fidelity_browser
        if self.reading and ed._preview._current_text != ed.plain_text():
            return
        if self.reading and browser and browser._page_ready:
            browser.page().runJavaScript('window.commentHere?.()')
        else:
            cursor = ed._editor.textCursor()
            self.comment_at(ed, cursor.blockNumber()+1, cursor.block().text())

    def comment_at(self, ed, line, quote):
        if ed is not self.host.current_editor() or not self.can_write or not self.deleted.isHidden():
            return
        if self.reading and not self.source_visible and ed._preview._current_text != ed.plain_text():
            return
        from doc_tool.application.review.comment_sync import compute_text_sha256
        target = (ed.current_rel_path(), line, quote, compute_text_sha256(ed.plain_text()))
        if self.target and self.target != target and self.message.text():
            self.quote.setText('请先提交或取消原批注 · ' + Path(self.target[0]).stem)
            return
        self.target = target
        self.quote.setText(f'{Path(target[0]).stem} · {quote[:100]}')
        self.author.setVisible(not self.author.text().strip())
        self.composer.show()
        self.message.setFocus()

    def cancel(self):
        self.message.clear()
        self.target = None
        self.composer.hide()

    def submit(self):
        if not self.target or not self.can_write or not self.deleted.isHidden():
            return
        path, line, quote, digest = self.target
        ed = self.host.current_editor()
        from doc_tool.application.review.comment_sync import compute_text_sha256
        if not ed or ed.current_rel_path() != path or compute_text_sha256(ed.plain_text()) != digest:
            self.quote.setText('正文已变化，请回到原位置核对后重新定位')
            return
        try:
            if not getattr(self.ws, '_review_store', None):
                self.quote.setText('批注存储未就绪，请重试')
                return
            self.ws._review_store.add_comment(self.message.text(), self.author.text(), path, line,
                                               content_hash=digest, quote=quote, source='desktop')
        except (ValueError, OSError) as exc:
            self.quote.setText(str(exc))
            return
        self.cancel()
        if hasattr(self.ws, '_review_panel'):
            self.ws._review_panel.reload()
        self.ws.refresh_review_indicators()
