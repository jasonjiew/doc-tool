# -*- coding: utf-8 -*-
"""中央主编辑区只读差异对比标签页 (DiffTabWidget)。

特性：
- 位于 TabsHost 中央编辑区，提供完整宽度阅读差异；
- 支持「单栏 (Unified)」与「双栏 (Side-by-Side)」即时切换，双栏滚轮联动；
- 复用 DiffHighlighter 与 render_side_by_side_diff 字级差异高亮，响应浅/深主题切换；
- 只读不触发未保存提示，按 Esc 或点击关闭返回原写作标签页。
"""

from __future__ import annotations

from typing import Callable, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from doc_tool.application.content.changes import (
    render_side_by_side_diff,
    render_unified_diff,
)
from doc_tool.ui.content.editor_highlight import DiffHighlighter
from doc_tool.ui.styles import is_dark_theme

_STATUS_LABELS = {
    "draft": "未保存草稿",
    "added": "新增",
    "modified": "已修改",
    "deleted": "已删除",
    "renamed": "重命名",
}

# 中央差异渲染上限：difflib 对超大文本呈超线性开销（万行级约数秒），
# 超过上限时只展示提示而不生成 unified / side-by-side 差异，避免冻结 UI。
MAX_DIFF_LINES = 8000
MAX_DIFF_CHARS = 2 * 1024 * 1024
_DIFF_TOO_LARGE_TEMPLATE = "文件过大，未生成差异（> {lines} 行 / > {mb} MB）"


class DiffTabWidget(QWidget):
    """中央只读差异对比标签页。"""

    close_requested = Signal()
    open_editor_requested = Signal(str)

    def __init__(
        self,
        diff_key: str,
        *,
        dark: Optional[bool] = None,
        on_open_editor: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("diffTabWidget")
        self._diff_key = diff_key
        self._on_open_editor = on_open_editor
        app = QApplication.instance()
        self._dark = bool(dark) if dark is not None else (is_dark_theme(app) if app is not None else False)
        self._mode = "unified"
        self._old_text = ""
        self._new_text = ""
        self._display_path = diff_key
        self._status = ""
        self._non_text_message: Optional[str] = None
        self._side_lines = []
        self._edit_rel_path: Optional[str] = None
        self._render_signature: Optional[Tuple] = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        # 顶栏：路径 + 状态 + 行统计 + 模式切换 + 打开编辑/关闭
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(8)

        self._status_badge = QLabel("", self)
        self._status_badge.setObjectName("badgeLabel")
        header.addWidget(self._status_badge)

        self._path_label = QLabel(diff_key, self)
        self._path_label.setObjectName("diffTabPathLabel")
        self._path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self._path_label, 1)

        self._stat_label = QLabel("", self)
        self._stat_label.setObjectName("statusMuted")
        header.addWidget(self._stat_label)

        self._unified_btn = QPushButton("单栏 (Unified)", self)
        self._unified_btn.setCheckable(True)
        self._unified_btn.setChecked(True)
        self._unified_btn.setProperty("btnRole", "subtle")
        self._unified_btn.clicked.connect(lambda: self.set_mode("unified"))
        header.addWidget(self._unified_btn)

        self._side_btn = QPushButton("双栏 (Side-by-Side)", self)
        self._side_btn.setCheckable(True)
        self._side_btn.setChecked(False)
        self._side_btn.setProperty("btnRole", "subtle")
        self._side_btn.clicked.connect(lambda: self.set_mode("side_by_side"))
        header.addWidget(self._side_btn)

        self._edit_btn = QPushButton("打开编辑", self)
        self._edit_btn.setProperty("btnRole", "secondary")
        self._edit_btn.clicked.connect(self._handle_open_editor)
        self._edit_btn.setVisible(False)
        header.addWidget(self._edit_btn)

        self._close_btn = QPushButton("关闭 (Esc)", self)
        self._close_btn.setProperty("btnRole", "subtle")
        self._close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self._close_btn)

        outer.addLayout(header)

        # 主对比堆栈
        self._stack = QStackedWidget(self)

        # 0: Unified 单栏视图
        self._unified_view = QPlainTextEdit(self._stack)
        self._unified_view.setReadOnly(True)
        self._unified_view.setObjectName("logView")
        self._unified_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._highlighter = DiffHighlighter(self._unified_view.document(), dark=self._dark)
        self._stack.addWidget(self._unified_view)

        # 1: Side-by-Side 双栏视图
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self._stack)

        old_box = QWidget(self._splitter)
        old_layout = QVBoxLayout(old_box)
        old_layout.setContentsMargins(0, 0, 0, 0)
        old_layout.setSpacing(2)
        self._old_header = QLabel("基线版本 (Baseline / HEAD)", old_box)
        self._old_header.setObjectName("statusMuted")
        old_layout.addWidget(self._old_header)
        self._old_view = QPlainTextEdit(old_box)
        self._old_view.setReadOnly(True)
        self._old_view.setObjectName("logView")
        self._old_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        old_layout.addWidget(self._old_view, 1)
        self._splitter.addWidget(old_box)

        new_box = QWidget(self._splitter)
        new_layout = QVBoxLayout(new_box)
        new_layout.setContentsMargins(0, 0, 0, 0)
        new_layout.setSpacing(2)
        self._new_header = QLabel("当前版本 (Current)", new_box)
        self._new_header.setObjectName("statusMuted")
        new_layout.addWidget(self._new_header)
        self._new_view = QPlainTextEdit(new_box)
        self._new_view.setReadOnly(True)
        self._new_view.setObjectName("logView")
        self._new_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        new_layout.addWidget(self._new_view, 1)
        self._splitter.addWidget(new_box)
        self._splitter.setSizes([320, 320])

        self._syncing_v = False
        self._syncing_h = False

        def _sync_v_old(val: int) -> None:
            if not self._syncing_v:
                self._syncing_v = True
                self._new_view.verticalScrollBar().setValue(val)
                self._syncing_v = False

        def _sync_v_new(val: int) -> None:
            if not self._syncing_v:
                self._syncing_v = True
                self._old_view.verticalScrollBar().setValue(val)
                self._syncing_v = False

        def _sync_h_old(val: int) -> None:
            if not self._syncing_h:
                self._syncing_h = True
                self._new_view.horizontalScrollBar().setValue(val)
                self._syncing_h = False

        def _sync_h_new(val: int) -> None:
            if not self._syncing_h:
                self._syncing_h = True
                self._old_view.horizontalScrollBar().setValue(val)
                self._syncing_h = False

        self._old_view.verticalScrollBar().valueChanged.connect(_sync_v_old)
        self._new_view.verticalScrollBar().valueChanged.connect(_sync_v_new)
        self._old_view.horizontalScrollBar().valueChanged.connect(_sync_h_old)
        self._new_view.horizontalScrollBar().valueChanged.connect(_sync_h_new)

        self._stack.addWidget(self._splitter)
        outer.addWidget(self._stack, 1)

        # Esc 关闭差异标签并返回原写作位置
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self.close_requested.emit)

    @property
    def diff_key(self) -> str:
        return self._diff_key

    @property
    def display_path(self) -> str:
        return self._display_path

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        normalized = "side_by_side" if mode == "side_by_side" else "unified"
        self._mode = normalized
        is_side = normalized == "side_by_side"
        self._unified_btn.setChecked(not is_side)
        self._side_btn.setChecked(is_side)
        self._stack.setCurrentIndex(1 if is_side else 0)

    def set_dark(self, dark: bool) -> None:
        self._dark = bool(dark)
        self._highlighter.set_dark(self._dark)
        if self._side_lines:
            self._apply_side_highlights(self._side_lines)

    def unified_text(self) -> str:
        return self._unified_view.toPlainText()

    def side_texts(self) -> tuple[str, str]:
        return self._old_view.toPlainText(), self._new_view.toPlainText()

    def focus_diff_view(self) -> None:
        target = self._new_view if self._mode == "side_by_side" else self._unified_view
        target.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_content(
        self,
        old_text: str,
        new_text: str,
        *,
        display_path: str = "",
        status: str = "",
        old_label: str = "基线版本 (Baseline / HEAD)",
        new_label: str = "当前版本 (Current)",
        non_text_message: Optional[str] = None,
        edit_rel_path: Optional[str] = None,
        on_open_editor: Optional[Callable[[], None]] = None,
    ) -> None:
        self._old_text = old_text or ""
        self._new_text = new_text or ""
        self._display_path = display_path or self._diff_key
        self._status = status or ""
        self._non_text_message = non_text_message
        self._edit_rel_path = edit_rel_path
        if on_open_editor is not None:
            self._on_open_editor = on_open_editor
        signature = (
            self._old_text,
            self._new_text,
            self._display_path,
            self._status,
            old_label,
            new_label,
            non_text_message,
            edit_rel_path,
        )
        if signature == self._render_signature:
            # 同一文件、同一内容再次打开：复用已有渲染结果，跳过 difflib 重算。
            self._edit_btn.setVisible(
                bool(self._on_open_editor or self._edit_rel_path)
            )
            return
        self._render_signature = signature

        label = _STATUS_LABELS.get(self._status, self._status)
        self._status_badge.setText(label)
        self._status_badge.setVisible(bool(label))
        self._path_label.setText(self._display_path)
        self._path_label.setToolTip(self._display_path)
        self._old_header.setText(old_label)
        self._new_header.setText(new_label)
        self._edit_btn.setVisible(bool(self._on_open_editor or self._edit_rel_path))

        if non_text_message is not None:
            self._side_lines = []
            self._unified_view.setPlainText(non_text_message)
            self._old_view.setPlainText(non_text_message)
            self._new_view.setPlainText(non_text_message)
            self._old_view.setExtraSelections([])
            self._new_view.setExtraSelections([])
            self._stat_label.setText("")
            return

        too_large = self._diff_size_limit_message()
        if too_large:
            self._side_lines = []
            self._unified_view.setPlainText(too_large)
            self._old_view.setPlainText(too_large)
            self._new_view.setPlainText(too_large)
            self._old_view.setExtraSelections([])
            self._new_view.setExtraSelections([])
            self._stat_label.setText("未生成差异")
            return

        unified = render_unified_diff(self._old_text, self._new_text)
        self._unified_view.setPlainText(unified or "（无文本差异）")

        side_lines = render_side_by_side_diff(self._old_text, self._new_text)
        self._side_lines = side_lines
        old_lines = []
        new_lines = []
        add_cnt = 0
        del_cnt = 0
        for line in side_lines:
            old_prefix = f"{line.old_line_no:4d} | " if line.old_line_no else "     | "
            new_prefix = f"{line.new_line_no:4d} | " if line.new_line_no else "     | "
            old_lines.append(old_prefix + line.old_text)
            new_lines.append(new_prefix + line.new_text)
            if line.change_type in ("insert", "replace"):
                add_cnt += 1
            if line.change_type in ("delete", "replace"):
                del_cnt += 1

        self._old_view.setPlainText("\n".join(old_lines))
        self._new_view.setPlainText("\n".join(new_lines))
        self._apply_side_highlights(side_lines)

        if add_cnt or del_cnt:
            self._stat_label.setText(f"+{add_cnt}  -{del_cnt}")
        else:
            self._stat_label.setText("无行级改动")

    def _diff_size_limit_message(self) -> str:
        """超大文本返回占位提示，未超限返回空串（不进入 difflib）。"""
        old_text = self._old_text
        new_text = self._new_text
        if not old_text and not new_text:
            return ""
        if len(old_text) + len(new_text) > MAX_DIFF_CHARS:
            return _DIFF_TOO_LARGE_TEMPLATE.format(
                lines=MAX_DIFF_LINES, mb=MAX_DIFF_CHARS // (1024 * 1024)
            )
        line_count = old_text.count("\n") + new_text.count("\n")
        if old_text and not old_text.endswith("\n"):
            line_count += 1
        if new_text and not new_text.endswith("\n"):
            line_count += 1
        if line_count > MAX_DIFF_LINES:
            return _DIFF_TOO_LARGE_TEMPLATE.format(
                lines=MAX_DIFF_LINES, mb=MAX_DIFF_CHARS // (1024 * 1024)
            )
        return ""

    def _handle_open_editor(self) -> None:
        if self._on_open_editor is not None:
            self._on_open_editor()
        elif self._edit_rel_path:
            self.open_editor_requested.emit(self._edit_rel_path)

    def _apply_side_highlights(self, side_lines) -> None:
        old_selections = []
        new_selections = []
        doc_old = self._old_view.document()
        doc_new = self._new_view.document()
        is_dark = self._dark

        for idx, line in enumerate(side_lines):
            prefix_len_old = len(f"{line.old_line_no:4d} | ") if line.old_line_no else 7
            prefix_len_new = len(f"{line.new_line_no:4d} | ") if line.new_line_no else 7
            if line.change_type in ("delete", "replace"):
                block = doc_old.findBlockByNumber(idx)
                if block.isValid():
                    cur = QTextCursor(block)
                    cur.select(QTextCursor.SelectionType.LineUnderCursor)
                    sel = QTextEdit.ExtraSelection()
                    sel.cursor = cur
                    sel.format.setBackground(QColor("#450a0a" if is_dark else "#fee2e2"))
                    old_selections.append(sel)
                    max_pos = block.position() + max(0, block.length() - 1)
                    for span in line.old_spans:
                        s_pos = min(max_pos, block.position() + prefix_len_old + span.start)
                        e_pos = min(max_pos, block.position() + prefix_len_old + span.end)
                        if e_pos <= s_pos:
                            continue
                        cur_w = QTextCursor(doc_old)
                        cur_w.setPosition(s_pos)
                        cur_w.setPosition(e_pos, QTextCursor.MoveMode.KeepAnchor)
                        sel_w = QTextEdit.ExtraSelection()
                        sel_w.cursor = cur_w
                        sel_w.format.setBackground(QColor("#991b1b" if is_dark else "#fca5a5"))
                        sel_w.format.setForeground(QColor("#fef2f2" if is_dark else "#7f1d1d"))
                        old_selections.append(sel_w)

            if line.change_type in ("insert", "replace"):
                block = doc_new.findBlockByNumber(idx)
                if block.isValid():
                    cur = QTextCursor(block)
                    cur.select(QTextCursor.SelectionType.LineUnderCursor)
                    sel = QTextEdit.ExtraSelection()
                    sel.cursor = cur
                    sel.format.setBackground(QColor("#14532d" if is_dark else "#dcfce7"))
                    new_selections.append(sel)
                    max_pos = block.position() + max(0, block.length() - 1)
                    for span in line.new_spans:
                        s_pos = min(max_pos, block.position() + prefix_len_new + span.start)
                        e_pos = min(max_pos, block.position() + prefix_len_new + span.end)
                        if e_pos <= s_pos:
                            continue
                        cur_w = QTextCursor(doc_new)
                        cur_w.setPosition(s_pos)
                        cur_w.setPosition(e_pos, QTextCursor.MoveMode.KeepAnchor)
                        sel_w = QTextEdit.ExtraSelection()
                        sel_w.cursor = cur_w
                        sel_w.format.setBackground(QColor("#15803d" if is_dark else "#86efac"))
                        sel_w.format.setForeground(QColor("#f0fdf4" if is_dark else "#14532d"))
                        new_selections.append(sel_w)

        self._old_view.setExtraSelections(old_selections)
        self._new_view.setExtraSelections(new_selections)
