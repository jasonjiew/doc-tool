# -*- coding: utf-8 -*-
"""Git branch picker and branch management dialogs."""

from __future__ import annotations

import html
from typing import List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

from doc_tool.application.content.vcs_changes import GitBranch
from doc_tool.ui.content.searchable_picker import PickerEntry, SearchablePickerPopup


class BranchPopover(SearchablePickerPopup):
    """Search and act on branches in the current worktree."""

    branch_selected = Signal(str)
    create_branch_requested = Signal(str)
    create_from_branch_requested = Signal(str)
    refresh_requested = Signal()
    fetch_requested = Signal()
    delete_branch_requested = Signal(str)
    rename_branch_requested = Signal(str, str)

    def __init__(
        self,
        branches: List[GitBranch],
        *,
        dark: bool = False,
        parent: Optional[QWidget] = None,
        recent: tuple[str, ...] = (),
        worktree: str = "",
    ) -> None:
        super().__init__(parent, placeholder="搜索分支或输入新分支名…", empty_text="暂无可用分支")
        self._branches = []
        self._recent = recent
        self._dark = dark
        self._active_tab = "all"
        self._refresh_btn = QPushButton("刷新本地", self)
        self._refresh_btn.clicked.connect(self.refresh_requested)
        self.top_bar.addWidget(self._refresh_btn)
        self._fetch_btn = QPushButton("刷新远端", self)
        self._fetch_btn.clicked.connect(self.fetch_requested)
        self.top_bar.addWidget(self._fetch_btn)

        categories = QHBoxLayout()
        self._tab_btns = {}
        for key in ("all", "local", "remote"):
            button = QPushButton(self)
            button.setCheckable(True)
            button.setProperty("btnRole", "compact")
            button.clicked.connect(lambda _, name=key: self._on_tab_changed(name))
            categories.addWidget(button)
            self._tab_btns[key] = button
        categories.addStretch(1)
        self.layout().insertLayout(2, categories)
        if worktree:
            worktree_label = QLabel(worktree, self)
            worktree_label.setTextFormat(Qt.TextFormat.PlainText)
            worktree_label.setWordWrap(True)
            self.layout().insertWidget(1, worktree_label)

        self._new_branch_btn = QPushButton(self)
        self._new_branch_btn.clicked.connect(self._on_create_clicked)
        self.footer.addWidget(self._new_branch_btn)
        self.entry_selected.connect(lambda entry: self._finish(self.branch_selected, entry.key))
        self.entry_action.connect(lambda entry, position: self._show_branch_menu(entry.payload, position))
        self.empty_activated.connect(self._on_create_clicked)
        self._search_input.textChanged.connect(self._update_creation_prompt)
        self.set_branches(branches)

    def set_branches(self, branches: List[GitBranch]) -> None:
        self._branches = list(branches)
        local_count = sum(not branch.is_remote for branch in self._branches)
        for key, title, count in (
            ("all", "全部", len(self._branches)),
            ("local", "本地", local_count),
            ("remote", "远端", len(self._branches) - local_count),
        ):
            button = self._tab_btns[key]
            button.setText(f"{title} ({count})")
            button.setChecked(key == self._active_tab)
        self._refresh_entries()
        self._update_creation_prompt()

    def set_loading(self, busy: bool, message: str = "") -> None:
        super().set_loading(busy, message)
        self._refresh_btn.setEnabled(not busy)
        self._fetch_btn.setEnabled(not busy)

    def _on_tab_changed(self, tab_key: str) -> None:
        self._active_tab = tab_key
        self.set_branches(self._branches)

    def _refresh_entries(self) -> None:
        recent = {name: index for index, name in enumerate(self._recent)}
        entries = []
        groups = ("当前", "最近", "本地", "远端")
        for branch in self._branches:
            if self._active_tab == ("local" if branch.is_remote else "remote"):
                continue
            full_ref = ("refs/remotes/" if branch.is_remote else "refs/heads/") + branch.name
            group = 0 if branch.is_current else (
                1 if full_ref in recent else (3 if branch.is_remote else 2)
            )
            subtitle = " · ".join(filter(None, (
                f"跟踪 {branch.upstream}" if branch.upstream else "",
                f"{branch.uncommitted_count} 个改动" if branch.uncommitted_count else "",
            )))
            badge = " ".join(filter(None, (
                f"↑{branch.ahead_count}" if branch.ahead_count else "",
                f"↓{branch.behind_count}" if branch.behind_count else "",
            )))
            entry = PickerEntry(full_ref, branch.name, subtitle, groups[group], badge, "⋯", payload=branch)
            entries.append((group, recent.get(full_ref, 0), branch.name.casefold(), entry))
        self.set_entries([entry for _, _, _, entry in sorted(entries, key=lambda row: row[:3])])

    def _update_creation_prompt(self) -> None:
        keyword = self._search_input.text().strip()
        if keyword and not any(b.name.casefold() == keyword.casefold() for b in self._branches):
            self._new_branch_btn.setText(f"创建并切换至「{keyword}」…")
            self._empty_label.setText(f"未找到分支。按回车可创建「{keyword}」。")
        else:
            self._new_branch_btn.setText("新建并切换分支…")
            self._empty_label.setText("暂无可用分支")

    def _finish(self, signal, *args) -> None:
        self.hide()
        signal.emit(*args)
        self.accept()

    def _on_create_clicked(self) -> None:
        keyword = self._search_input.text().strip()
        if keyword or self._list_widget.currentIndex().isValid() or self.sender() is self._new_branch_btn:
            self._finish(self.create_branch_requested, keyword)

    def _show_branch_menu(self, branch: GitBranch, position) -> None:
        menu = QMenu(self)
        if not branch.is_current:
            title = "检出为本地跟踪分支" if branch.is_remote else "切换至此分支"
            ref = ("refs/remotes/" if branch.is_remote else "refs/heads/") + branch.name
            menu.addAction(title, lambda: self._finish(self.branch_selected, ref))
        menu.addAction(
            "基于此分支新建分支…",
            lambda: self._finish(self.create_from_branch_requested, branch.name),
        )
        if not branch.is_remote:
            menu.addAction("重命名分支…", lambda: self._trigger_rename(branch.name))
            if not branch.is_current:
                menu.addAction("删除此分支…", lambda: self._trigger_delete(branch.name))
        menu.addSeparator()
        menu.addAction("复制分支名称", lambda: QGuiApplication.clipboard().setText(branch.name))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(position)

    def _trigger_rename(self, old_name: str) -> None:
        self.hide()
        dialog = RenameBranchDialog(
            old_name, [b.name for b in self._branches if not b.is_remote],
            dark=self._dark, parent=self.parentWidget(),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.new_name:
            self._finish(self.rename_branch_requested, old_name, dialog.new_name)
        else:
            self.reject()

    def _trigger_delete(self, branch_name: str) -> None:
        self.hide()
        box = QMessageBox(self.parentWidget())
        box.setWindowTitle("删除分支确认")
        box.setText(f"确定要删除本地分支「<b>{html.escape(branch_name)}</b>」吗？")
        box.setIcon(QMessageBox.Icon.Warning)
        delete = box.addButton("删除", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == delete:
            self._finish(self.delete_branch_requested, branch_name)
        else:
            self.reject()


class NewBranchDialog(QDialog):
    """新建并切换分支对话框。"""

    def __init__(
        self,
        current_branch: str,
        existing_branches: List[str],
        *,
        initial_name: str = "",
        dark: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建并切换分支")
        self.setMinimumWidth(430)
        self._existing_branches = set(existing_branches)
        self._current_branch = current_branch
        self.branch_name = ""
        self.base_branch = current_branch

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(12)

        # 1. 基准分支选择
        base_layout = QHBoxLayout()
        base_layout.setSpacing(8)
        base_title = QLabel("基准分支:", self)
        base_layout.addWidget(base_title)

        self._base_combo = QComboBox(self)
        unique_branches = []
        if current_branch and current_branch != "HEAD":
            unique_branches.append(current_branch)
        for b in existing_branches:
            if b and b not in unique_branches:
                unique_branches.append(b)
        if not unique_branches:
            unique_branches.append(current_branch or "HEAD")
        self._base_combo.addItems(unique_branches)
        if current_branch in unique_branches:
            self._base_combo.setCurrentText(current_branch)
        base_layout.addWidget(self._base_combo, 1)
        layout.addLayout(base_layout)

        # 2. 分支名称输入
        name_title = QLabel("新分支名称:", self)
        layout.addWidget(name_title)

        self._input = QLineEdit(self)
        self._input.setPlaceholderText("例如: feature/new-module 或 fix/issue-123")
        self._input.textChanged.connect(self._validate_input)
        layout.addWidget(self._input)

        # 3. 快捷前缀胶囊
        prefix_layout = QHBoxLayout()
        prefix_layout.setSpacing(6)
        prefix_tip = QLabel("常用前缀:", self)
        prefix_tip.setProperty("textRole", "muted")
        prefix_layout.addWidget(prefix_tip)

        prefixes = ["feature/", "fix/", "docs/", "refactor/", "release/"]
        self._prefix_btns = []
        for pfx in prefixes:
            btn = QPushButton(pfx, self)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("btnRole", "compact")
            btn.clicked.connect(lambda _, p=pfx: self._apply_prefix(p))
            prefix_layout.addWidget(btn)
            self._prefix_btns.append(btn)
        prefix_layout.addStretch(1)
        layout.addLayout(prefix_layout)

        # 4. 校验提示标签
        self._tip_label = QLabel("", self)
        self._tip_label.setProperty("statusTone", "failure")
        layout.addWidget(self._tip_label)

        # 5. 底部按钮区
        btn_box = QHBoxLayout()
        btn_box.addStretch(1)

        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(self._cancel_btn)

        self._create_btn = QPushButton("创建并切换", self)
        self._create_btn.setProperty("btnRole", "primary")
        self._create_btn.setDefault(True)
        self._create_btn.setEnabled(False)
        self._create_btn.clicked.connect(self._on_confirm)
        self._input.returnPressed.connect(lambda: self._create_btn.click() if self._create_btn.isEnabled() else None)
        btn_box.addWidget(self._create_btn)

        layout.addLayout(btn_box)

        if initial_name:
            self._input.setText(initial_name)
            self._input.selectAll()

    def _apply_prefix(self, prefix: str) -> None:
        cur = self._input.text().strip()
        common_prefixes = ["feature/", "fix/", "docs/", "refactor/", "release/", "hotfix/", "test/"]
        replaced = False
        for p in common_prefixes:
            if cur.startswith(p):
                cur = prefix + cur[len(p):]
                replaced = True
                break
        if not replaced:
            cur = prefix + cur.lstrip("/")
        self._input.setText(cur)
        self._input.setFocus()
        self._input.setCursorPosition(len(cur))

    def _validate_input(self, text: str) -> None:
        name = text.strip()
        if not name:
            self._tip_label.setText("")
            self._create_btn.setEnabled(False)
            return
        if any(ch in name for ch in " ~^:?*[\\]"):
            self._tip_label.setText("分支名包含空格或非法特殊字符 (~^:?*[\\])")
            self._create_btn.setEnabled(False)
            return
        if ".." in name or name.startswith("/") or name.endswith("/") or name.endswith(".lock"):
            self._tip_label.setText("分支名格式不符合 Git 命名规则")
            self._create_btn.setEnabled(False)
            return
        if name in self._existing_branches:
            self._tip_label.setText("该分支名已存在")
            self._create_btn.setEnabled(False)
            return
        self._tip_label.setText("")
        self._create_btn.setEnabled(True)

    def _on_confirm(self) -> None:
        self.branch_name = self._input.text().strip()
        self.base_branch = self._base_combo.currentText().strip() or self._current_branch
        self.accept()


class RenameBranchDialog(QDialog):
    """重命名分支对话框。"""

    def __init__(
        self,
        old_name: str,
        existing_branches: List[str],
        *,
        dark: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("重命名分支")
        self.setMinimumWidth(380)
        self._old_name = old_name
        self._existing_branches = set(existing_branches)
        self.new_name = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        safe_name = html.escape(old_name)
        info_label = QLabel(f"为分支 <b>{safe_name}</b> 输入新名称：", self)
        layout.addWidget(info_label)

        self._input = QLineEdit(self)
        self._input.setText(old_name)
        self._input.selectAll()
        self._input.textChanged.connect(self._validate_input)
        layout.addWidget(self._input)

        self._tip_label = QLabel("", self)
        self._tip_label.setProperty("statusTone", "failure")
        layout.addWidget(self._tip_label)

        btn_box = QHBoxLayout()
        btn_box.addStretch(1)

        cancel_btn = QPushButton("取消", self)
        cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(cancel_btn)

        self._confirm_btn = QPushButton("重命名", self)
        self._confirm_btn.setProperty("btnRole", "primary")
        self._confirm_btn.setDefault(True)
        self._confirm_btn.setEnabled(False)
        self._confirm_btn.clicked.connect(self._on_confirm)
        self._input.returnPressed.connect(lambda: self._confirm_btn.click() if self._confirm_btn.isEnabled() else None)
        btn_box.addWidget(self._confirm_btn)

        layout.addLayout(btn_box)

    def _validate_input(self, text: str) -> None:
        name = text.strip()
        if not name or name == self._old_name:
            self._tip_label.setText("")
            self._confirm_btn.setEnabled(False)
            return
        if any(ch in name for ch in " ~^:?*[\\]"):
            self._tip_label.setText("分支名包含空格或非法特殊字符")
            self._confirm_btn.setEnabled(False)
            return
        if ".." in name or name.startswith("/") or name.endswith("/") or name.endswith(".lock"):
            self._tip_label.setText("分支名格式不符合 Git 规则")
            self._confirm_btn.setEnabled(False)
            return
        if name in self._existing_branches:
            self._tip_label.setText("该分支名已存在")
            self._confirm_btn.setEnabled(False)
            return
        self._tip_label.setText("")
        self._confirm_btn.setEnabled(True)

    def _on_confirm(self) -> None:
        self.new_name = self._input.text().strip()
        self.accept()
