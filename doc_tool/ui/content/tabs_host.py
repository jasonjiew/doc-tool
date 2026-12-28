# -*- coding: utf-8 -*-
"""中心多标签编辑器：每个打开的章节一个标签页。

标签页为 ``EditorPanel``（QPlainTextEdit 编辑 + Qt Markdown 预览），可同时
打开多个文件并切换编辑。保存经 ``ContentWriter``（备份 + 原子写），写回后
经 ``on_saved`` 回调由上层失效重建索引并刷新预览。标签切换时检测外部修改。
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QTabWidget, QWidget

from doc_tool.ui.content.editor_panel import EditorPanel
from doc_tool.ui.content.preview_adapter import WorkspacePreview


class TabsHost(QWidget):
    """多标签编辑器宿主。

    ``text_resolver``：预览展开器（V3.0 3.4），由工作区注入，保证预览与出稿同源。
    """

    def __init__(
        self,
        writer,
        *,
        on_saved: Optional[Callable[[str], None]] = None,
        on_current_changed: Optional[Callable[[Optional[str]], None]] = None,
        on_dirty_changed: Optional[Callable[[str, bool], None]] = None,
        assets_root=None,
        writable: bool = True,
        autosave=None,
        parent: Optional[QWidget] = None,
        text_resolver: Optional[Callable[[str, str], str]] = None,
    ) -> None:
        super().__init__(parent)
        self._text_resolver = text_resolver
        self._writer = writer
        self._on_saved = on_saved
        self._on_current_changed = on_current_changed
        self._on_dirty_changed = on_dirty_changed
        self._assets_root = assets_root
        self._writable = writable
        self._autosave = autosave
        self._dark = False
        self._workspace_preview = WorkspacePreview(self)

        self._tabs = QTabWidget(self)
        self._tabs.setTabsClosable(True)
        self._tabs.setDocumentMode(True)
        self._tabs.tabCloseRequested.connect(self._close_tab)
        self._tabs.currentChanged.connect(self._on_tab_changed)

        tab_bar = self._tabs.tabBar()
        tab_bar.setMovable(True)
        tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tab_bar.customContextMenuRequested.connect(self._show_tab_context_menu)
        tab_bar.installEventFilter(self)

        # 快捷键：保存/关闭/替换/切换
        self._save_shortcut = QShortcut(QKeySequence("Ctrl+S"), self)
        self._save_shortcut.activated.connect(self.save_current)
        self._close_shortcut = QShortcut(QKeySequence("Ctrl+W"), self)
        self._close_shortcut.activated.connect(self.close_current)
        self._replace_shortcut = QShortcut(QKeySequence("Ctrl+H"), self)
        self._replace_shortcut.activated.connect(self.focus_replace_current)
        self._next_tab_shortcut = QShortcut(QKeySequence("Ctrl+Tab"), self)
        self._next_tab_shortcut.activated.connect(self.next_tab)
        self._prev_tab_shortcut = QShortcut(QKeySequence("Ctrl+Shift+Tab"), self)
        self._prev_tab_shortcut.activated.connect(self.prev_tab)

        # 顶部非模态新批注到达提醒条（默认隐藏，不打断写作）
        self._review_banner = QFrame(self)
        self._review_banner.setObjectName("incomingReviewBanner")
        rb_lay = QHBoxLayout(self._review_banner)
        rb_lay.setContentsMargins(12, 6, 10, 6)
        rb_lay.setSpacing(8)
        self._review_banner_label = QLabel("", self._review_banner)
        self._apply_review_banner_theme()
        rb_lay.addWidget(self._review_banner_label, 1)
        self._review_banner_view_btn = QPushButton("立即查看", self._review_banner)
        self._review_banner_view_btn.setProperty("btnRole", "primary")
        self._review_banner_view_btn.setFixedHeight(24)
        self._review_banner_view_btn.clicked.connect(self._on_review_banner_view)
        rb_lay.addWidget(self._review_banner_view_btn)
        self._review_banner_close_btn = QPushButton("忽略", self._review_banner)
        self._review_banner_close_btn.setProperty("btnRole", "compact")
        self._review_banner_close_btn.setFixedHeight(24)
        self._review_banner_close_btn.clicked.connect(self.hide_review_notification)
        rb_lay.addWidget(self._review_banner_close_btn)
        self._review_banner.setVisible(False)
        self._review_banner_callback: Optional[Callable[[], None]] = None

        layout = self._make_layout()
        layout.addWidget(self._review_banner)
        layout.addWidget(self._tabs)

        # rel_path -> EditorPanel
        self._editors: Dict[str, EditorPanel] = {}
        # diff_key -> DiffTabWidget（只读差异对比标签）
        self._diff_tabs: Dict[str, QWidget] = {}
        # 记录最近一次活跃的写作标签路径，关闭差异标签后自动回到原编辑位置
        self._last_editor_rel_path: Optional[str] = None
        # rel_path -> 缓存文本（未打开编辑器的文件，如只读预览不适用，暂不缓存）
        self._tab_order: List[str] = []

    def focus_replace_current(self) -> None:
        """聚焦当前编辑器的文件内替换条（Ctrl+H）。"""
        editor = self.current_editor()
        if editor is not None:
            editor.focus_replace()

    def _make_layout(self):
        from PySide6.QtWidgets import QVBoxLayout

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        return layout

    # --- 打开 / 切换 ---

    def open_file(
        self,
        rel_path: str,
        text: str,
        line_no: Optional[int] = None,
        *,
        activate: bool = True,
        lazy_preview: bool = False,
    ) -> bool:
        """在标签页打开文件；已打开则切换到该标签。返回是否新开。"""
        existing = self._editors.get(rel_path)
        if existing is not None:
            if activate:
                index = self._tabs.indexOf(existing)
                if index >= 0:
                    self._tabs.setCurrentIndex(index)
            if line_no is not None:
                existing.highlight_line(line_no)
            return False
        editor = EditorPanel(
            self._writer,
            on_saved=self._on_saved,
            assets_root=self._assets_root,
            writable=self._writable,
            on_dirty_changed=lambda dirty: self._on_editor_dirty(editor, dirty),
            autosave=self._autosave,
            text_resolver=self._text_resolver,
            workspace_preview=self._workspace_preview,
        )
        editor.set_view_mode(EditorPanel.VIEW_WRITE)
        editor.set_dark(self._dark)
        editor.load(rel_path, text, lazy_preview=lazy_preview)
        self._tabs.addTab(editor, rel_path.rsplit("/", 1)[-1])
        if activate:
            self._tabs.setCurrentWidget(editor)
        self._editors[rel_path] = editor
        if line_no is not None:
            editor.highlight_line(line_no)
        return True

    def current_editor(self) -> Optional[EditorPanel]:
        widget = self._tabs.currentWidget()
        return widget if isinstance(widget, EditorPanel) else None

    def current_rel_path(self) -> Optional[str]:
        editor = self.current_editor()
        return editor.current_rel_path() if editor is not None else None

    def editor_for(self, rel_path: str) -> Optional[EditorPanel]:
        return self._editors.get(rel_path)

    def activate(self, rel_path: str) -> bool:
        """激活指定文件的已开标签（不打开新标签）。返回是否已打开。"""
        editor = self._editors.get(rel_path)
        if editor is None:
            return False
        index = self._tabs.indexOf(editor)
        if index >= 0:
            self._tabs.setCurrentIndex(index)
        return True

    def reload_file(self, rel_path: str, text: Optional[str] = None) -> None:
        """重新加载指定已打开标签页的文件内容（如撤销改动后）。"""
        editor = self._editors.get(rel_path)
        if editor is None:
            return
        if text is not None:
            editor.load(rel_path, text)
        else:
            try:
                target = self._writer.resolve(rel_path)
                if target.exists():
                    editor.load(rel_path, target.read_text(encoding="utf-8"))
                else:
                    idx = self._tabs.indexOf(editor)
                    if idx >= 0:
                        self._tabs.removeTab(idx)
                    self._editors.pop(rel_path, None)
            except (OSError, UnicodeDecodeError):
                pass

    def remap_path(self, old_rel_path: str, new_rel_path: str) -> bool:
        """把已打开标签从旧路径改到新路径，**保留未保存正文**（MAIN2-C 3.2）。

        章节改名/移动后必须沿用同一个编辑器实例：否则未保存内容要么被丢弃，
        要么在旧路径保存时重建已改名的文件。缓冲键、标签标题与当前标签都随
        新路径走，光标与撤销栈保持不变（同一 QPlainTextEdit 实例）。
        """
        old_rel_path = str(old_rel_path or "")
        new_rel_path = str(new_rel_path or "")
        if not old_rel_path or not new_rel_path or old_rel_path == new_rel_path:
            return False
        editor = self._editors.pop(old_rel_path, None)
        if editor is None:
            return False
        self._editors[new_rel_path] = editor
        # 编辑器内部记录的路径与 mtime 必须跟上，否则保存会写回旧路径。
        try:
            editor.set_rel_path(new_rel_path)
        except Exception:  # noqa: BLE001 - 老版本编辑器没有该方法时退化为重载
            try:
                target = self._writer.resolve(new_rel_path)
                editor.load(new_rel_path, target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, AttributeError):
                pass
        idx = self._tabs.indexOf(editor)
        if idx >= 0:
            self._tabs.setTabText(idx, new_rel_path.rsplit("/", 1)[-1])
        return True

    def editors(self) -> List[EditorPanel]:
        """返回全部已打开编辑器（保持打开顺序，供未保存收集）。"""
        return list(self._editors.values())

    def open_rel_paths(self) -> List[str]:
        return list(self._editors.keys())

    def set_writable(self, writable: bool) -> None:
        self._writable = writable
        for editor in self._editors.values():
            editor.set_writable(writable)

    def _apply_review_banner_theme(self) -> None:
        if self._dark:
            self._review_banner.setStyleSheet(
                "#incomingReviewBanner { background: #172554; border-bottom: 1px solid #1d4ed8; }"
            )
            self._review_banner_label.setStyleSheet("color: #dbeafe; font-size: 12px;")
        else:
            self._review_banner.setStyleSheet(
                "#incomingReviewBanner { background: #eff6ff; border-bottom: 1px solid #bfdbfe; }"
            )
            self._review_banner_label.setStyleSheet("color: #1e3a8a; font-size: 12px;")

    def set_dark(self, dark: bool) -> None:
        """广播暗黑模式状态至全部已打开的编辑器。"""
        self._dark = dark
        self._apply_review_banner_theme()
        for editor in self._editors.values():
            editor.set_dark(dark)
        for diff_tab in self._diff_tabs.values():
            if hasattr(diff_tab, "set_dark"):
                diff_tab.set_dark(dark)

    def save_current(self) -> bool:
        """保存当前标签页。"""
        editor = self.current_editor()
        return editor.save() if editor is not None else False

    def save_all(self) -> List[str]:
        """保存全部脏标签；返回保存失败的 rel_path 列表（不中断其余标签）。

        只读（不可写）编辑器无法保存，跳过不计入失败——否则只读项目恢复出的
        脏草稿标签会让「退出/切换时保存」恒失败并中止。
        """
        failed: List[str] = []
        for rel_path, editor in self._editors.items():
            if editor.is_dirty() and editor.is_writable():
                if not editor.save():
                    failed.append(rel_path)
        return failed

    def open_draft(
        self,
        rel_path: str,
        text: str,
        *,
        activate: bool = True,
        lazy_preview: bool = False,
        disk_baseline_hash: Optional[str] = None,
    ) -> bool:
        """以草稿内容打开标签（脏状态、不写正式文件）。

        已打开时切到该标签并重载为草稿；返回是否新开。正式 Markdown 不被
        写入，用户显式保存才落盘。
        """
        existing = self._editors.get(rel_path)
        if existing is not None:
            existing.load_draft(rel_path, text, lazy_preview=lazy_preview)
            if disk_baseline_hash is not None:
                existing._disk_baseline_hash = disk_baseline_hash
            if activate:
                index = self._tabs.indexOf(existing)
                if index >= 0:
                    self._tabs.setCurrentIndex(index)
            return False
        editor = EditorPanel(
            self._writer,
            on_saved=self._on_saved,
            assets_root=self._assets_root,
            writable=self._writable,
            on_dirty_changed=lambda dirty: self._on_editor_dirty(editor, dirty),
            autosave=self._autosave,
            text_resolver=self._text_resolver,
            workspace_preview=self._workspace_preview,
        )
        editor.set_view_mode(EditorPanel.VIEW_WRITE)
        editor.set_dark(self._dark)
        editor.load_draft(rel_path, text, lazy_preview=lazy_preview)
        if disk_baseline_hash is not None:
            editor._disk_baseline_hash = disk_baseline_hash
        self._tabs.addTab(editor, self._tab_label(editor))
        if activate:
            self._tabs.setCurrentWidget(editor)
        self._editors[rel_path] = editor
        return True

    def check_external_change_current(self) -> None:
        """标签切换/激活时检测外部修改。"""
        editor = self.current_editor()
        if editor is not None:
            editor.check_external_change()

    def shutdown(self) -> None:
        for editor in self.editors():
            editor.stop_pending_work()
        self._workspace_preview.shutdown()

    def close_all(self) -> None:
        """关闭全部标签（项目切换时清理）。"""
        for rel_path in list(self._editors.keys()):
            self._close_tab_by_path(rel_path)

    def close_file(self, rel_path: str) -> None:
        """关闭指定文件的标签（删除文件时清理已打开标签）。"""
        self._close_tab_by_path(rel_path)

    def eventFilter(self, watched, event) -> bool:
        if watched == self._tabs.tabBar() and event.type() == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.MiddleButton:
                index = self._tabs.tabBar().tabAt(event.pos())
                if index >= 0:
                    self._close_tab(index)
                    return True
        return super().eventFilter(watched, event)

    def close_current(self) -> bool:
        """关闭当前活动的标签页（Ctrl+W）。"""
        index = self._tabs.currentIndex()
        if index >= 0:
            self._close_tab(index)
            return True
        return False

    def next_tab(self) -> None:
        """切换到下一个标签页（Ctrl+Tab）。"""
        count = self._tabs.count()
        if count > 1:
            self._tabs.setCurrentIndex((self._tabs.currentIndex() + 1) % count)

    def prev_tab(self) -> None:
        """切换到上一个标签页（Ctrl+Shift+Tab）。"""
        count = self._tabs.count()
        if count > 1:
            self._tabs.setCurrentIndex((self._tabs.currentIndex() - 1) % count)

    def close_other_tabs(self, target_index: int) -> None:
        """关闭除目标标签页之外的所有标签页。"""
        for i in range(self._tabs.count() - 1, -1, -1):
            if i != target_index:
                self._close_tab(i)

    def close_right_tabs(self, target_index: int) -> None:
        """关闭目标标签页右侧的所有标签页。"""
        for i in range(self._tabs.count() - 1, target_index, -1):
            self._close_tab(i)

    def close_all_user_tabs(self) -> None:
        """用户显式触发关闭全部标签页。"""
        for i in range(self._tabs.count() - 1, -1, -1):
            self._close_tab(i)

    def _show_tab_context_menu(self, pos: QPoint) -> None:
        """右键点击标签页时弹出上下文菜单。"""
        tab_bar = self._tabs.tabBar()
        index = tab_bar.tabAt(pos)
        if index < 0:
            return
        widget = self._tabs.widget(index)
        if not isinstance(widget, EditorPanel):
            return

        menu = QMenu(self)
        close_act = menu.addAction("关闭标签页 (Ctrl+W)")
        close_others_act = menu.addAction("关闭其他标签页")
        close_right_act = menu.addAction("关闭右侧标签页")
        close_all_act = menu.addAction("关闭全部标签页")
        menu.addSeparator()

        copy_rel_act = menu.addAction("复制相对路径")
        copy_abs_act = menu.addAction("复制绝对路径")
        reveal_act = menu.addAction("在文件资源管理器中定位")

        total = self._tabs.count()
        close_others_act.setEnabled(total > 1)
        close_right_act.setEnabled(index < total - 1)

        action = menu.exec(tab_bar.mapToGlobal(pos))
        if action == close_act:
            self._close_tab(index)
        elif action == close_others_act:
            self.close_other_tabs(index)
        elif action == close_right_act:
            self.close_right_tabs(index)
        elif action == close_all_act:
            self.close_all_user_tabs()
        elif action == copy_rel_act:
            rel = widget.current_rel_path() or ""
            QApplication.clipboard().setText(rel)
        elif action == copy_abs_act:
            rel = widget.current_rel_path() or ""
            abs_p = str(self._writer.resolve(rel))
            QApplication.clipboard().setText(abs_p)
        elif action == reveal_act:
            rel = widget.current_rel_path() or ""
            abs_p = self._writer.resolve(rel)
            from doc_tool.ui.content.review_panel import reveal_in_file_manager
            reveal_in_file_manager(abs_p)

    # --- 内部 ---

    def _on_editor_dirty(self, editor: EditorPanel, dirty: bool) -> None:
        """脏状态变化 → 更新对应标签标题（● 前缀）。"""
        index = self._tabs.indexOf(editor)
        if index >= 0:
            self._tabs.setTabText(index, self._tab_label(editor))
        if self._on_dirty_changed is not None:
            rel = editor.current_rel_path()
            if rel:
                self._on_dirty_changed(rel, dirty)

    @staticmethod
    def _tab_label(editor: EditorPanel) -> str:
        name = (editor.current_rel_path() or "").rsplit("/", 1)[-1]
        return "● " + name if editor.is_dirty() else name

    # --- 只读差异对比标签页 ---

    def open_diff_tab(
        self,
        diff_key: str,
        title: str,
        *,
        old_text: str = "",
        new_text: str = "",
        display_path: str = "",
        status: str = "",
        old_label: str = "基线版本 (Baseline / HEAD)",
        new_label: str = "当前版本 (Current)",
        non_text_message: Optional[str] = None,
        mode: Optional[str] = None,
        edit_rel_path: Optional[str] = None,
        on_open_editor: Optional[Callable[[], None]] = None,
    ):
        """在中央编辑区打开或刷新只读差异对比标签页。"""
        from doc_tool.ui.content.diff_tab import DiffTabWidget

        cur_editor = self.current_editor()
        if cur_editor is not None and cur_editor.current_rel_path():
            self._last_editor_rel_path = cur_editor.current_rel_path()

        existing = self._diff_tabs.get(diff_key)
        if existing is not None and isinstance(existing, DiffTabWidget):
            existing.set_content(
                old_text,
                new_text,
                display_path=display_path or diff_key,
                status=status,
                old_label=old_label,
                new_label=new_label,
                non_text_message=non_text_message,
                edit_rel_path=edit_rel_path,
                on_open_editor=on_open_editor,
            )
            if mode is not None:
                existing.set_mode(mode)
            idx = self._tabs.indexOf(existing)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
            existing.focus_diff_view()
            return existing

        tab = DiffTabWidget(
            diff_key,
            dark=self._dark,
            on_open_editor=on_open_editor,
            parent=self._tabs,
        )
        tab.set_content(
            old_text,
            new_text,
            display_path=display_path or diff_key,
            status=status,
            old_label=old_label,
            new_label=new_label,
            non_text_message=non_text_message,
            edit_rel_path=edit_rel_path,
            on_open_editor=on_open_editor,
        )
        if mode is not None:
            tab.set_mode(mode)
        tab.close_requested.connect(lambda k=diff_key: self.close_diff_tab(k))
        self._diff_tabs[diff_key] = tab
        short_title = title.rsplit("/", 1)[-1] if title else diff_key.rsplit("/", 1)[-1]
        idx = self._tabs.addTab(tab, f"差异 · {short_title}")
        self._tabs.setTabToolTip(idx, display_path or diff_key)
        self._tabs.setCurrentIndex(idx)
        tab.focus_diff_view()
        return tab

    def close_diff_tab(self, diff_key: str) -> None:
        widget = self._diff_tabs.get(diff_key)
        if widget is None:
            return
        idx = self._tabs.indexOf(widget)
        if idx >= 0:
            self._close_tab(idx)

    def current_diff_tab(self):
        from doc_tool.ui.content.diff_tab import DiffTabWidget

        w = self._tabs.currentWidget()
        return w if isinstance(w, DiffTabWidget) else None

    def open_diff_keys(self) -> List[str]:
        return list(self._diff_tabs.keys())

    def _restore_last_editor_tab(self) -> None:
        rel = self._last_editor_rel_path
        if rel and rel in self._editors:
            editor = self._editors[rel]
            idx = self._tabs.indexOf(editor)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
                editor.setFocus()
                return
        cur = self.current_editor()
        if cur is not None:
            cur.setFocus()

    def _close_tab(self, index: int) -> None:
        from doc_tool.ui.content.diff_tab import DiffTabWidget

        widget = self._tabs.widget(index)
        if isinstance(widget, DiffTabWidget):
            was_current = index == self._tabs.currentIndex()
            for key, tab in list(self._diff_tabs.items()):
                if tab is widget:
                    self._diff_tabs.pop(key, None)
                    break
            self._tabs.removeTab(index)
            widget.deleteLater()
            if was_current:
                self._restore_last_editor_tab()
            return
        if not isinstance(widget, EditorPanel):
            return
        was_dirty = widget.is_dirty()
        if was_dirty and not self._confirm_close_dirty(widget):
            return
        rel_path = widget.current_rel_path()
        if rel_path is not None:
            self._editors.pop(rel_path, None)
            if was_dirty and self._autosave is not None:
                # 关闭脏标签 = 显式放弃未保存编辑：清除其草稿，避免下次打开
                # 在崩溃恢复提示中复活已丢弃的内容。
                self._autosave.clear(rel_path)
        else:
            # 边界兜底：编辑器尚未加载路径（正常流程不可达）时按 widget
            # 身份清理，避免失效条目残留在 _editors 造成标签重建/泄漏。
            for key, editor in list(self._editors.items()):
                if editor is widget:
                    self._editors.pop(key, None)
                    break
        self._tabs.removeTab(index)
        widget.stop_autosave()
        widget.deleteLater()

    @staticmethod
    def _confirm_close_dirty(editor: EditorPanel) -> bool:
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            editor,
            "未保存的更改",
            "该文件有未保存的更改：\n{0}\n\n关闭将丢失这些更改，确认关闭？".format(
                editor.current_rel_path() or ""
            ),
        )
        return answer == QMessageBox.StandardButton.Yes

    def _close_tab_by_path(self, rel_path: str) -> None:
        editor = self._editors.pop(rel_path, None)
        if editor is None:
            return
        index = self._tabs.indexOf(editor)
        if index >= 0:
            self._tabs.removeTab(index)
        editor.stop_autosave()
        editor.deleteLater()

    def _on_tab_changed(self, _index: int) -> None:
        editor = self.current_editor()
        if editor is not None:
            if editor.current_rel_path():
                self._last_editor_rel_path = editor.current_rel_path()
            if hasattr(editor, "ensure_preview_rendered"):
                editor.ensure_preview_rendered()
        self.check_external_change_current()
        if self._on_current_changed is not None:
            self._on_current_changed(self.current_rel_path())


    def show_review_notification(
        self,
        message: str,
        on_view: Optional[Callable[[], None]] = None,
    ) -> None:
        """在编辑区顶部显示非模态新批注提醒条。"""
        self._review_banner_label.setText(message)
        self._review_banner_callback = on_view
        self._review_banner_view_btn.setVisible(on_view is not None)
        self._review_banner.setVisible(True)

    def hide_review_notification(self) -> None:
        self._review_banner.setVisible(False)
        self._review_banner_callback = None

    def _on_review_banner_view(self) -> None:
        cb = self._review_banner_callback
        self.hide_review_notification()
        if cb is not None:
            cb()
