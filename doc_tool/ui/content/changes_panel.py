# -*- coding: utf-8 -*-
"""改动汇总面板（底部工具面板第 5 个 Tab）。

以「会话改动」为单一入口：按状态分组列出新增/已修改/已删除文件 + 计数，
选中项显示「基线 vs 当前」diff，提供单文件恢复/撤销（经 ``ContentWriter``
restore_file）与「回滚全部会话改动」。已删除文件从快照 diff 列出，恢复走
改动清单 delete 条目的回收站路径。

``snapshot``：``ContentSnapshot``（基线内容副本，diff 原文来源）。
``writer``：``ContentWriter``（改动清单 + 单文件恢复）。
``on_restored()``：单文件恢复/回滚全部成功后回调（上层重建索引与树）。

顶部计数行同时展示检测来源（``set_source``）：Git / SVN / 本地快照。
非可恢复条目（如 Git/SVN 检测出的 ``project.yml`` 变更）仅展示，禁用恢复。
``rollback_all``：可选的「回滚全部」实现；VCS 模式下由上层用
git restore / svn revert 恢复，而不是本地 .bak 清单。
``on_commit`` / ``on_pull``：可选的「提交改动」/「拉取更新」实现；
仅在 Git/SVN 项目启用（git > svn），由上层执行 git add/commit、git pull
或 svn add/rm/commit、svn update。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCursor, QFont, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleOptionViewItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from doc_tool.application.content.changes import ChangeItem
from doc_tool.application.content.vcs_changes import GitSyncState, PullResult, PushResult


@dataclass(frozen=True)
class SidebarChangeEntry:
    """侧栏改动清单的单条可展示项（未保存草稿 / 当前文档待提交 / 同工作树其他改动）。"""

    key: str
    group: str  # "draft" | "current_doc" | "other_worktree"
    display_path: str
    rel_path: str
    repo_rel_path: str
    status: str  # "draft" | "added" | "modified" | "deleted" | "renamed"
    abs_path: str = ""
    old_path: Optional[str] = None
    staged: bool = False
    unstaged: bool = False
    untracked: bool = False
    checkable: bool = True
    item: Optional[ChangeItem] = None
from doc_tool.ui.operation_loading_overlay import run_async_operation

_ITEM_LABELS = {"draft": "草稿", "added": "新增", "modified": "已修改", "deleted": "已删除", "renamed": "重命名"}

# 检测来源 → 展示文本。
_SOURCE_LABELS = {
    "git": "Git",
    "svn": "SVN",
    "local": "本地快照",
}


class ChangesPanel(QWidget):
    """改动汇总面板。

    ``set_items(items)``：由上层（工作区）推送改动项并渲染；选中项由面板
    直接读 ``snapshot`` / ``content_root`` 计算 diff。只读时隐藏写操作。
    ``set_source(source)``：标注变更检测来源（git/svn/local）。
    """

    def __init__(
        self,
        *,
        snapshot,
        writer,
        content_root,
        on_restored: Optional[Callable[[], None]] = None,
        writable: bool = True,
        rollback_all: Optional[Callable[[], List[str]]] = None,
        rollback_single: Optional[Callable[[ChangeItem], Optional[str]]] = None,
        on_open_file: Optional[Callable[[str], None]] = None,
        on_commit: Optional[Callable[[str], List[str]]] = None,
        on_commit_files: Optional[Callable[[Sequence[str], str], List[str]]] = None,
        on_pull: Optional[Callable[[], PullResult]] = None,
        on_push: Optional[Callable[[], PushResult]] = None,
        on_stash: Optional[Callable[[str], Tuple[bool, Optional[str]]]] = None,
        on_pop_stash: Optional[Callable[[], Tuple[bool, Optional[str]]]] = None,
        on_export_review: Optional[Callable[[], None]] = None,
        on_detection_mode_changed: Optional[Callable[[str], None]] = None,
        initial_detection_mode: str = "vcs",
        on_set_baseline: Optional[Callable[[], None]] = None,
        on_refresh: Optional[Callable[[], None]] = None,
        sidebar_mode: bool = False,
        on_open_diff: Optional[Callable[[SidebarChangeEntry], None]] = None,
        on_save_draft: Optional[Callable[[str], None]] = None,
        on_save_all_drafts: Optional[Callable[[], None]] = None,
        on_inspect_sync: Optional[Callable[[], Optional[GitSyncState]]] = None,
        on_fetch_remote: Optional[Callable[[], Tuple[bool, Optional[str]]]] = None,
        on_open_trash: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._snapshot = snapshot
        self._writer = writer
        self._content_root = Path(content_root).resolve()
        self._on_restored = on_restored
        self._writable = writable
        # VCS 模式下由上层提供版本控制回滚实现（否则用本地 .bak 清单）。
        self._rollback_all = rollback_all
        self._rollback_single = rollback_single
        self._on_open_file = on_open_file
        # 提交/拉取/推送仅 Git/SVN 项目可用，由上层提供实现（git > svn）。
        self._on_commit = on_commit
        self._on_commit_files = on_commit_files
        self._on_pull = on_pull
        self._on_push = on_push
        self._on_stash = on_stash
        self._on_pop_stash = on_pop_stash
        self._on_export_review = on_export_review
        self._on_detection_mode_changed = on_detection_mode_changed
        self._on_set_baseline = on_set_baseline
        self._on_refresh = on_refresh
        self._sidebar_mode = bool(sidebar_mode)
        self._on_open_diff = on_open_diff
        self._on_save_draft = on_save_draft
        self._on_save_all_drafts = on_save_all_drafts
        self._on_inspect_sync = on_inspect_sync
        self._on_fetch_remote = on_fetch_remote
        self._on_open_trash = on_open_trash
        self._items: List[ChangeItem] = []
        self._draft_entries: List[SidebarChangeEntry] = []
        self._current_entries: List[SidebarChangeEntry] = []
        self._other_worktree_entries: List[SidebarChangeEntry] = []
        self._entries_by_key: Dict[str, SidebarChangeEntry] = {}
        self._unchecked_current_keys: Set[str] = set()
        self._checked_other_keys: Set[str] = set()
        self._scope = "current"  # "current" | "worktree"
        self._sync_state: Optional[GitSyncState] = None
        self._populating_tree = False
        self._source = "local"
        self._source_note = ""
        self._dark = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setSpacing(4)

        # 计数行 + 检测来源模式切换
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        self._counts_label = QLabel("无改动", self)
        self._counts_label.setObjectName("statusMuted")
        top.addWidget(self._counts_label)

        # 改动点检测模式切换（默认：本地记录改动点）
        self._mode_combo = QComboBox(self)
        self._mode_combo.addItem("按本地记录改动点", "local")
        self._mode_combo.addItem("按 Git/版本控制", "vcs")
        self._mode_combo.setCurrentIndex(0 if initial_detection_mode == "local" else 1)
        self._mode_combo.currentIndexChanged.connect(self._on_mode_combo_changed)
        top.addWidget(self._mode_combo)

        self._source_label = QLabel("", self)
        self._source_label.setObjectName("statusMuted")
        top.addWidget(self._source_label)

        self._refresh_btn = QPushButton("刷新", self)
        self._refresh_btn.setProperty("btnRole", "secondary")
        self._refresh_btn.setToolTip("重新检测并刷新改动列表与差异对比 (Ctrl+R)")
        self._refresh_btn.clicked.connect(self._on_refresh_clicked)
        top.addWidget(self._refresh_btn)

        refresh_act = QAction("刷新改动", self)
        refresh_act.setShortcut(QKeySequence("Ctrl+R"))
        refresh_act.triggered.connect(self._on_refresh_clicked)
        self.addAction(refresh_act)

        top.addStretch(1)
        self._commit_btn = QPushButton("提交改动", self)
        self._commit_btn.setProperty("btnRole", "secondary")
        self._commit_btn.clicked.connect(self._on_commit_clicked)
        top.addWidget(self._commit_btn)
        self._push_btn = QPushButton("推送代码", self)
        self._push_btn.setProperty("btnRole", "secondary")
        self._push_btn.clicked.connect(self._on_push_clicked)
        top.addWidget(self._push_btn)
        self._pull_btn = QPushButton("拉取更新", self)
        self._pull_btn.setProperty("btnRole", "secondary")
        self._pull_btn.clicked.connect(self._on_pull_clicked)
        top.addWidget(self._pull_btn)
        self._stash_btn = QPushButton("暂存改动", self)
        self._stash_btn.setProperty("btnRole", "secondary")
        self._stash_btn.clicked.connect(self._on_stash_clicked)
        top.addWidget(self._stash_btn)
        self._pop_stash_btn = QPushButton("恢复暂存", self)
        self._pop_stash_btn.setProperty("btnRole", "secondary")
        self._pop_stash_btn.clicked.connect(self._on_pop_stash_clicked)
        top.addWidget(self._pop_stash_btn)
        self._rollback_all_btn = QPushButton("回滚全部会话改动", self)
        self._rollback_all_btn.setProperty("btnRole", "secondary")
        self._rollback_all_btn.clicked.connect(self._on_rollback_all)
        top.addWidget(self._rollback_all_btn)

        self._set_baseline_btn = QPushButton("设为新基线", self)
        self._set_baseline_btn.setProperty("btnRole", "secondary")
        self._set_baseline_btn.setToolTip("将本阶段已确认修改归档为新基线，清空当前变动点")
        self._set_baseline_btn.clicked.connect(self._on_set_baseline_clicked)
        top.addWidget(self._set_baseline_btn)

        outer.addLayout(top)

        # 列表 + diff 分栏
        splitter = QSplitter(Qt.Orientation.Horizontal, self)

        left_box = QWidget(splitter)
        left_layout = QVBoxLayout(left_box)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(2)

        self._filter_input = QLineEdit(left_box)
        self._filter_input.setPlaceholderText("🔍 筛选改动文件 (路径/名称)...")
        self._filter_input.setClearButtonEnabled(True)
        self._filter_input.textChanged.connect(self._on_filter_text_changed)
        left_layout.addWidget(self._filter_input)

        self._list = QListWidget(left_box)
        self._list.setAlternatingRowColors(True)
        self._list.currentItemChanged.connect(self._on_item_selected)
        self._list.itemDoubleClicked.connect(self._on_item_double_clicked)
        self._list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._show_list_context_menu)
        left_layout.addWidget(self._list, 1)
        splitter.addWidget(left_box)

        # 右侧 Diff 区域（支持单栏统一与双栏对比切换）
        diff_host = QWidget(splitter)
        diff_layout = QVBoxLayout(diff_host)
        diff_layout.setContentsMargins(0, 0, 0, 0)
        diff_layout.setSpacing(2)

        diff_toolbar = QHBoxLayout()
        diff_toolbar.setContentsMargins(4, 0, 4, 0)
        diff_toolbar.addWidget(QLabel("差异对比：", diff_host))
        self._diff_view_mode_combo = QComboBox(diff_host)
        self._diff_view_mode_combo.addItem("单栏统一差异 (Unified)", "unified")
        self._diff_view_mode_combo.addItem("双栏分栏对比 (Side-by-Side)", "side_by_side")
        self._diff_view_mode_combo.currentIndexChanged.connect(self._on_diff_mode_changed)
        diff_toolbar.addWidget(self._diff_view_mode_combo)

        self._diff_stat_label = QLabel("", diff_host)
        self._diff_stat_label.setObjectName("statusMuted")
        diff_toolbar.addWidget(self._diff_stat_label)
        diff_toolbar.addStretch(1)
        diff_layout.addLayout(diff_toolbar)

        self._diff_stack = QStackedWidget(diff_host)

        # 页面 0：单栏统一差异
        self._diff_view = QPlainTextEdit(self._diff_stack)
        self._diff_view.setReadOnly(True)
        self._diff_view.setObjectName("logView")
        self._diff_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        from doc_tool.ui.content.editor_highlight import DiffHighlighter
        from doc_tool.ui.styles import is_dark_theme
        app = QApplication.instance()
        self._is_dark = is_dark_theme(app) if app is not None else False
        self._diff_highlighter = DiffHighlighter(self._diff_view.document(), dark=self._is_dark)
        self._diff_stack.addWidget(self._diff_view)

        # 页面 1：双栏分栏对比
        self._side_splitter = QSplitter(Qt.Orientation.Horizontal, self._diff_stack)

        old_box = QWidget(self._side_splitter)
        old_layout = QVBoxLayout(old_box)
        old_layout.setContentsMargins(0, 0, 0, 0)
        old_layout.setSpacing(2)
        old_label = QLabel("基线版本 (Baseline)", old_box)
        old_label.setObjectName("statusMuted")
        old_layout.addWidget(old_label)
        self._side_old_view = QPlainTextEdit(old_box)
        self._side_old_view.setReadOnly(True)
        self._side_old_view.setObjectName("logView")
        self._side_old_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        old_layout.addWidget(self._side_old_view, 1)
        self._side_splitter.addWidget(old_box)

        new_box = QWidget(self._side_splitter)
        new_layout = QVBoxLayout(new_box)
        new_layout.setContentsMargins(0, 0, 0, 0)
        new_layout.setSpacing(2)
        new_label = QLabel("当前版本 (Current)", new_box)
        new_label.setObjectName("statusMuted")
        new_layout.addWidget(new_label)
        self._side_new_view = QPlainTextEdit(new_box)
        self._side_new_view.setReadOnly(True)
        self._side_new_view.setObjectName("logView")
        self._side_new_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        new_layout.addWidget(self._side_new_view, 1)
        self._side_splitter.addWidget(new_box)

        self._side_splitter.setSizes([200, 200])

        self._syncing_scroll = False
        def _sync_old(val):
            if not self._syncing_scroll:
                self._syncing_scroll = True
                self._side_new_view.verticalScrollBar().setValue(val)
                self._syncing_scroll = False

        def _sync_new(val):
            if not self._syncing_scroll:
                self._syncing_scroll = True
                self._side_old_view.verticalScrollBar().setValue(val)
                self._syncing_scroll = False

        self._side_old_view.verticalScrollBar().valueChanged.connect(_sync_old)
        self._side_new_view.verticalScrollBar().valueChanged.connect(_sync_new)

        self._syncing_h_scroll = False
        def _sync_h_old(val):
            if not self._syncing_h_scroll:
                self._syncing_h_scroll = True
                self._side_new_view.horizontalScrollBar().setValue(val)
                self._syncing_h_scroll = False

        def _sync_h_new(val):
            if not self._syncing_h_scroll:
                self._syncing_h_scroll = True
                self._side_old_view.horizontalScrollBar().setValue(val)
                self._syncing_h_scroll = False

        self._side_old_view.horizontalScrollBar().valueChanged.connect(_sync_h_old)
        self._side_new_view.horizontalScrollBar().valueChanged.connect(_sync_h_new)

        self._diff_stack.addWidget(self._side_splitter)
        diff_layout.addWidget(self._diff_stack, 1)
        splitter.addWidget(diff_host)
        splitter.setSizes([280, 420])
        self._legacy_diff_host = diff_host
        self._legacy_splitter = splitter

        # 侧栏精简头部 + 同步提示条 + 三分组改动树（sidebar_mode=True 时为主视图）
        self._sidebar_header = QWidget(self)
        sh_layout = QVBoxLayout(self._sidebar_header)
        sh_layout.setContentsMargins(0, 0, 0, 2)
        sh_layout.setSpacing(4)

        scope_row = QHBoxLayout()
        scope_row.setContentsMargins(0, 0, 0, 0)
        scope_row.setSpacing(6)
        self._scope_combo = QComboBox(self._sidebar_header)
        self._scope_combo.setObjectName("changesScopeCombo")
        self._scope_combo.addItem("当前文档", "current")
        self._scope_combo.addItem("整个工作树", "worktree")
        self._scope_combo.currentIndexChanged.connect(self._on_scope_combo_changed)
        scope_row.addWidget(self._scope_combo)

        self._sync_status_label = QLabel("未检测", self._sidebar_header)
        self._sync_status_label.setObjectName("statusMuted")
        self._sync_status_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        scope_row.addWidget(self._sync_status_label, 1)
        sh_layout.addLayout(scope_row)

        sync_row = QHBoxLayout()
        sync_row.setContentsMargins(0, 0, 0, 0)
        sync_row.setSpacing(4)
        self._sidebar_commit_btn = QPushButton("提交勾选", self._sidebar_header)
        self._sidebar_commit_btn.setProperty("btnRole", "primary")
        self._sidebar_commit_btn.clicked.connect(self._on_commit_clicked)
        sync_row.addWidget(self._sidebar_commit_btn, 1)

        self._sidebar_pull_btn = QPushButton("拉取 ↓", self._sidebar_header)
        self._sidebar_pull_btn.setProperty("btnRole", "secondary")
        self._sidebar_pull_btn.clicked.connect(self._on_pull_clicked)
        sync_row.addWidget(self._sidebar_pull_btn)

        self._sidebar_push_btn = QPushButton("推送 ↑", self._sidebar_header)
        self._sidebar_push_btn.setProperty("btnRole", "secondary")
        self._sidebar_push_btn.clicked.connect(self._on_push_clicked)
        sync_row.addWidget(self._sidebar_push_btn)

        self._more_btn = QToolButton(self._sidebar_header)
        self._more_btn.setObjectName("changesMoreBtn")
        self._more_btn.setText("⋯")
        self._more_btn.setToolTip("更多改动与同步工具")
        self._more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._more_menu = QMenu(self._more_btn)
        self._more_menu.aboutToShow.connect(self._populate_more_menu)
        self._more_btn.setMenu(self._more_menu)
        sync_row.addWidget(self._more_btn)
        sh_layout.addLayout(sync_row)

        self._sync_banner = QFrame(self)
        self._sync_banner.setObjectName("changesSyncBanner")
        self._sync_banner.setFrameShape(QFrame.Shape.StyledPanel)
        banner_layout = QVBoxLayout(self._sync_banner)
        banner_layout.setContentsMargins(8, 6, 8, 6)
        banner_layout.setSpacing(4)
        self._sync_banner_label = QLabel("", self._sync_banner)
        self._sync_banner_label.setWordWrap(True)
        banner_layout.addWidget(self._sync_banner_label)
        banner_btns = QHBoxLayout()
        banner_btns.setContentsMargins(0, 0, 0, 0)
        banner_btns.setSpacing(6)
        self._banner_save_btn = QPushButton("保存全部草稿", self._sync_banner)
        self._banner_save_btn.setProperty("btnRole", "secondary")
        self._banner_save_btn.clicked.connect(self._on_banner_save_drafts)
        banner_btns.addWidget(self._banner_save_btn)
        self._banner_stash_btn = QPushButton("暂存并重试拉取", self._sync_banner)
        self._banner_stash_btn.setProperty("btnRole", "secondary")
        self._banner_stash_btn.clicked.connect(self._on_banner_stash_and_pull)
        banner_btns.addWidget(self._banner_stash_btn)
        self._banner_fetch_btn = QPushButton("刷新远端", self._sync_banner)
        self._banner_fetch_btn.setProperty("btnRole", "subtle")
        self._banner_fetch_btn.clicked.connect(self._on_fetch_remote_clicked)
        banner_btns.addWidget(self._banner_fetch_btn)
        banner_btns.addStretch(1)
        self._banner_dismiss_btn = QPushButton("收起", self._sync_banner)
        self._banner_dismiss_btn.setProperty("btnRole", "subtle")
        self._banner_dismiss_btn.clicked.connect(self._sync_banner.hide)
        banner_btns.addWidget(self._banner_dismiss_btn)
        banner_layout.addLayout(banner_btns)
        self._sync_banner.hide()

        self._tree = QTreeWidget(self)
        self._tree.setObjectName("changesSidebarTree")
        self._tree.setHeaderHidden(True)
        self._tree.setRootIsDecorated(True)
        self._tree.setIndentation(14)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._show_tree_context_menu)
        self._tree.itemClicked.connect(self._on_tree_item_clicked)
        self._tree.itemDoubleClicked.connect(self._on_tree_item_double_clicked)
        self._tree.itemChanged.connect(self._on_tree_item_changed)
        self._tree.currentItemChanged.connect(self._on_tree_current_changed)

        outer.insertWidget(0, self._sidebar_header)
        outer.insertWidget(1, self._sync_banner)
        outer.addWidget(self._tree, 1)
        outer.addWidget(splitter, 1)

        # 上下文操作行
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        self._restore_btn = QPushButton("恢复到基线", self)
        self._restore_btn.setProperty("btnRole", "primary")
        self._restore_btn.setToolTip("撤销当前选中文件的改动并恢复到基线/版本控制状态")
        self._restore_btn.clicked.connect(self._on_restore_clicked)
        actions.addWidget(self._restore_btn)
        self._status_label = QLabel("", self)
        self._status_label.setObjectName("statusMuted")
        self._status_label.setWordWrap(True)
        actions.addWidget(self._status_label, 1)
        self._export_review_btn = QPushButton("导出评审稿", self)
        self._export_review_btn.setProperty("btnRole", "secondary")
        self._export_review_btn.setToolTip("提取当前改动章节并导出会议评审稿 Word")
        self._export_review_btn.clicked.connect(self._on_export_review_clicked)
        actions.addWidget(self._export_review_btn)
        self._revision_btn = QPushButton("生成修订记录", self)
        self._revision_btn.setProperty("btnRole", "secondary")
        self._revision_btn.clicked.connect(self._on_generate_revision_record)
        actions.addWidget(self._revision_btn)
        outer.addLayout(actions)
        self._update_action_state()

    def _on_export_review_clicked(self) -> None:
        if self._on_export_review is not None:
            self._on_export_review()

    def _on_mode_combo_changed(self, index: int) -> None:
        mode = self._mode_combo.itemData(index)
        if self._on_detection_mode_changed is not None:
            self._on_detection_mode_changed(mode)

    def detection_mode(self) -> str:
        """获取当前改动检测模式（'local' 或 'vcs'）。"""
        return self._mode_combo.currentData() or "local"

    def set_detection_mode(self, mode: str) -> None:
        """从外部同步改动检测模式选择（'local' 或 'vcs'）。"""
        idx = self._mode_combo.findData(mode)
        if idx >= 0 and self._mode_combo.currentIndex() != idx:
            self._mode_combo.blockSignals(True)
            self._mode_combo.setCurrentIndex(idx)
            self._mode_combo.blockSignals(False)

    # --- 数据 ---

    def set_source(self, source: str, note: str = "") -> None:
        """标注变更检测来源（git/svn/local），显示在计数行。

        ``note``：可选说明（如「项目未纳入 Git，已回退本地快照」），让用户
        知道为什么不是用版本控制在判断新增/修改。
        """
        self._source = source or "local"
        self._source_note = note or ""
        self._render_source_label()
        self._update_vcs_buttons()
        self._update_sidebar_sync_buttons()

    def _render_source_label(self) -> None:
        label = _SOURCE_LABELS.get(self._source, self._source)
        text = "检测来源：{0}".format(label)
        if getattr(self, "_source_note", ""):
            text = "{0}（{1}）".format(text, self._source_note)
        self._source_label.setText(text)

    def _on_filter_text_changed(self, _text: str) -> None:
        self._refill_list()

    def _refill_list(self) -> None:
        selected_rel = self._selected_rel()
        self._list.clear()
        query = (
            self._filter_input.text().strip().lower()
            if hasattr(self, "_filter_input")
            else ""
        )
        for item in self._items:
            st_label = _ITEM_LABELS.get(item.status, item.status)
            if query and query not in item.rel_path.lower() and query not in st_label.lower():
                continue
            label = "{0}  {1}".format(st_label, item.rel_path)
            list_item = QListWidgetItem(label)
            list_item.setData(Qt.ItemDataRole.UserRole, item)
            self._list.addItem(list_item)
            if item.rel_path == selected_rel:
                self._list.setCurrentItem(list_item)

    def set_items(self, items: List[ChangeItem]) -> None:
        """推送改动项并渲染列表与计数（保留当前选中不动）。"""
        self._items = list(items)
        self._refill_list()
        counts = {"added": 0, "modified": 0, "deleted": 0}
        for item in self._items:
            counts[item.status] = counts.get(item.status, 0) + 1
        if not self._items:
            self._counts_label.setText("无改动")
        else:
            self._counts_label.setText(
                "新增 {0} · 已修改 {1} · 已删除 {2}".format(
                    counts["added"], counts["modified"], counts["deleted"]
                )
            )
        if self._sidebar_mode:
            for legacy_w in (
                self._counts_label,
                self._mode_combo,
                self._source_label,
                self._refresh_btn,
                self._commit_btn,
                self._push_btn,
                self._pull_btn,
                self._stash_btn,
                self._pop_stash_btn,
                self._rollback_all_btn,
                self._set_baseline_btn,
                self._export_review_btn,
                self._revision_btn,
                self._legacy_splitter,
            ):
                legacy_w.hide()
            self._sidebar_header.show()
            self._tree.show()
        else:
            self._sidebar_header.hide()
            self._sync_banner.hide()
            self._tree.hide()

        self._render_source_label()
        self._update_action_state()
        self._render_diff(self._selected_item())

    def set_writable(self, writable: bool) -> None:
        self._writable = writable
        self._update_action_state()

    def set_dark(self, dark: bool) -> None:
        """更新暗黑模式状态。"""
        self._dark = dark
        if hasattr(self, "_diff_highlighter") and self._diff_highlighter is not None:
            self._diff_highlighter.set_dark(dark)

    # --- 选中 → diff ---

    def _selected_entry(self) -> Optional[SidebarChangeEntry]:
        if not self._sidebar_mode:
            return None
        cur = self._tree.currentItem()
        if cur is None:
            return None
        key = cur.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return None
        return self._entries_by_key.get(key)

    def _selected_item(self) -> Optional[ChangeItem]:
        if self._sidebar_mode:
            entry = self._selected_entry()
            return entry.item if entry is not None else None
        current = self._list.currentItem()
        if current is None:
            return None
        return current.data(Qt.ItemDataRole.UserRole)

    def _selected_rel(self) -> Optional[str]:
        item = self._selected_item()
        return item.rel_path if item is not None else None

    def _on_refresh_clicked(self) -> None:
        """处理刷新请求：重新检测改动并渲染。"""
        if self._on_refresh is not None:
            self._on_refresh()
        else:
            self._refill_list()
            item = self._selected_item()
            self._render_diff(item)

    def refresh(self) -> None:
        """公有刷新方法，便于外部或测试调用。"""
        self._on_refresh_clicked()

    def _on_diff_mode_changed(self, index: int) -> None:
        self._diff_stack.setCurrentIndex(index)

    def _on_set_baseline_clicked(self) -> None:
        if self._on_set_baseline is None:
            return
        res = QMessageBox.question(
            self,
            "确认设为新基线",
            "确认要将当前所有修改设为新基线吗？\n\n本阶段修改将被确认并归档，改动面板变动点将清空，后续编辑将以当前状态为基准继续记录。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if res != QMessageBox.StandardButton.Yes:
            return

        def _do_baseline():
            if self._snapshot is not None and self._writer is not None:
                from doc_tool.application.content.index import ContentIndexService

                files = [
                    rel
                    for rel, _ in ContentIndexService(self._content_root).discover_files()
                ]
                self._snapshot.take(self._content_root, files)
                self._snapshot.save()
                if hasattr(self._writer, "manifest"):
                    self._writer.manifest.clear()
            return None

        def _on_baseline_done(_):
            if self._on_set_baseline is not None:
                self._on_set_baseline()
            self._status_label.setText("已将当前状态设定为新基线")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            _do_baseline,
            title="正在更新基线快照…",
            description="正在将当前工作区全部文档设定为基线，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_baseline_done,
        )

    def _on_item_selected(self, _current, _previous) -> None:
        item = self._selected_item()
        self._render_diff(item)
        self._update_action_state()

    def _read_current(self, rel_path: str) -> str:
        """读当前文件文本；非文本（图片/表格 XML 等）不参与 diff。"""
        if not rel_path.endswith((".md", ".markdown")):
            return ""
        try:
            return (self._content_root / rel_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""

    def _baseline_text(self, item: ChangeItem) -> str:
        """获取改动项的基线文本。VCS 模式下优先取版本控制 HEAD 内容，兜底或 local 模式取本地快照。"""
        if item.status == "added":
            return ""
        if self.detection_mode() == "vcs":
            try:
                import subprocess
                posix_path = "./" + item.baseline_rel_path.replace("\\", "/").lstrip("./")
                res = subprocess.run(
                    ["git", "show", f"HEAD:{posix_path}"],
                    cwd=str(self._content_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2.5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if res.returncode == 0:
                    return res.stdout
            except Exception:
                pass
        return self._snapshot.content_of(item.baseline_rel_path) or ""

    def _diff_text(self, item: ChangeItem) -> str:
        from doc_tool.application.content.changes import render_unified_diff

        if not item.rel_path.endswith((".md", ".markdown")):
            # 资源文件（图片/表格）没有可读的文本差异，只说明状态。
            return "（{0}：非文本文件，不显示差异）".format(
                _ITEM_LABELS.get(item.status, item.status)
            )
        old = self._baseline_text(item)
        new = self._read_current(item.rel_path)
        return render_unified_diff(old, new)

    def _render_diff(self, item: Optional[ChangeItem]) -> None:
        if not item:
            self._diff_view.setPlainText("")
            self._side_old_view.setPlainText("")
            self._side_new_view.setPlainText("")
            self._side_old_view.setExtraSelections([])
            self._side_new_view.setExtraSelections([])
            if hasattr(self, "_diff_stat_label"):
                self._diff_stat_label.setText("")
            return
        if not item.rel_path.endswith((".md", ".markdown")):
            msg = "（{0}：非文本文件，不显示差异）".format(
                _ITEM_LABELS.get(item.status, item.status)
            )
            self._diff_view.setPlainText(msg)
            self._side_old_view.setPlainText(msg)
            self._side_new_view.setPlainText(msg)
            self._side_old_view.setExtraSelections([])
            self._side_new_view.setExtraSelections([])
            if hasattr(self, "_diff_stat_label"):
                self._diff_stat_label.setText("")
            return

        old = self._baseline_text(item)
        new = self._read_current(item.rel_path)

        from doc_tool.application.content.changes import (
            render_unified_diff,
            render_side_by_side_diff,
        )

        self._diff_view.setPlainText(render_unified_diff(old, new))

        side_lines = render_side_by_side_diff(old, new)
        old_text_lines = []
        new_text_lines = []
        add_cnt = 0
        del_cnt = 0
        for line in side_lines:
            old_prefix = "{0:4d} | ".format(line.old_line_no) if line.old_line_no else "     | "
            new_prefix = "{0:4d} | ".format(line.new_line_no) if line.new_line_no else "     | "
            old_text_lines.append(old_prefix + line.old_text)
            new_text_lines.append(new_prefix + line.new_text)
            if line.change_type in ("insert", "replace"):
                add_cnt += 1
            if line.change_type in ("delete", "replace"):
                del_cnt += 1

        self._side_old_view.setPlainText("\n".join(old_text_lines))
        self._side_new_view.setPlainText("\n".join(new_text_lines))
        self._apply_side_by_side_highlights(side_lines)

        if hasattr(self, "_diff_stat_label"):
            if add_cnt or del_cnt:
                self._diff_stat_label.setText(f"（+{add_cnt}  -{del_cnt}）")
            else:
                self._diff_stat_label.setText("")

    def _apply_side_by_side_highlights(self, side_lines) -> None:
        from PySide6.QtGui import QColor, QTextCursor
        from PySide6.QtWidgets import QTextEdit

        old_selections = []
        new_selections = []
        doc_old = self._side_old_view.document()
        doc_new = self._side_new_view.document()
        is_dark = getattr(self, "_is_dark", False)

        for idx, line in enumerate(side_lines):
            prefix_len_old = len("{0:4d} | ".format(line.old_line_no)) if line.old_line_no else 7
            prefix_len_new = len("{0:4d} | ".format(line.new_line_no)) if line.new_line_no else 7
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

        self._side_old_view.setExtraSelections(old_selections)
        self._side_new_view.setExtraSelections(new_selections)

    # --- 操作 ---

    def _update_action_state(self) -> None:
        item = self._selected_item()
        can_restore_rename = bool(item and item.is_rename and self._rollback_single is not None)
        restorable = bool(
            self._writable
            and item is not None
            and (item.restorable or can_restore_rename)
        )
        self._restore_btn.setEnabled(restorable)
        self._rollback_all_btn.setEnabled(self._writable and bool(self._items))
        can_set_baseline = (
            self._writable
            and bool(self._items)
            and self.detection_mode() == "local"
            and self._on_set_baseline is not None
        )
        self._set_baseline_btn.setEnabled(can_set_baseline)
        self._revision_btn.setEnabled(self._has_revision_candidates())
        self._update_vcs_buttons()
        # 侧栏可见的「提交勾选/推送/拉取」不会经过 set_source：任何数据/勾选
        # 状态变化后立即重算，避免加载完成时仍停留在上一轮（甚至空集）状态。
        self._update_sidebar_sync_buttons()
        if item is None:
            self._restore_btn.setText("恢复到基线")
            self._status_label.setText("")
        elif not item.restorable and not can_restore_rename:
            self._restore_btn.setText("恢复到基线")
            self._status_label.setText("该条目仅展示，不提供单文件恢复")
        elif item.is_rename:
            if can_restore_rename:
                self._restore_btn.setText("撤销重命名")
                self._status_label.setText("")
            else:
                self._restore_btn.setText("恢复到基线")
                self._status_label.setText("重命名文件请使用「回滚全部会话改动」")
        else:
            self._restore_btn.setText(
                {
                    "added": "撤销新增",
                    "deleted": "恢复删除",
                    "modified": "恢复到基线",
                }.get(item.status, "恢复到基线")
            )
            self._status_label.setText("")

    def _update_vcs_buttons(self) -> None:
        """提交/拉取/推送仅 Git/SVN 项目可用；本地项目禁用并标注命令差异。"""
        vcs_managed = self._source in ("git", "svn")
        self._commit_btn.setEnabled(
            self._writable and vcs_managed and bool(self._items)
        )
        self._pull_btn.setEnabled(self._writable and vcs_managed)
        can_push = self._writable and (self._source == "git") and (self._on_push is not None)
        self._push_btn.setEnabled(can_push)
        can_stash = self._writable and (self._source == "git") and (self._on_stash is not None)
        self._stash_btn.setEnabled(can_stash)
        self._pop_stash_btn.setEnabled(can_stash and (self._on_pop_stash is not None))

        if self._source == "git":
            self._commit_btn.setToolTip(
                "git add -A + git commit -m（限定当前项目路径，支持复选文件）"
            )
            self._push_btn.setToolTip("git push：推送当前分支改动至远端仓库")
            self._pull_btn.setToolTip("git pull：拉取远端最新变更")
            self._stash_btn.setToolTip("git stash push：暂存当前工作区所有改动")
            self._pop_stash_btn.setToolTip("git stash pop：恢复最近一次暂存的改动")
        elif self._source == "svn":
            self._commit_btn.setToolTip(
                "svn add + svn rm + svn commit -m（限定当前项目路径）"
            )
            self._push_btn.setToolTip("仅在 Git 项目中可用")
            self._pull_btn.setToolTip("svn update：更新到远端最新版本")
        else:
            self._commit_btn.setToolTip("仅在版本控制项目（Git/SVN）中可用")
            self._push_btn.setToolTip("仅在 Git 项目中可用")
            self._pull_btn.setToolTip("仅在版本控制项目（Git/SVN）中可用")
            self._stash_btn.setToolTip("仅在 Git 项目中可用")
            self._pop_stash_btn.setToolTip("仅在 Git 项目中可用")

    def _on_item_double_clicked(self, list_item: QListWidgetItem) -> None:
        item: Optional[ChangeItem] = list_item.data(Qt.ItemDataRole.UserRole)
        if item and item.status != "deleted" and self._on_open_file is not None:
            self._on_open_file(item.rel_path)

    def _show_list_context_menu(self, pos) -> None:
        item_widget = self._list.itemAt(pos)
        item: Optional[ChangeItem] = (
            item_widget.data(Qt.ItemDataRole.UserRole)
            if item_widget is not None
            else None
        )

        menu = QMenu(self)

        if item is not None:
            # 撤销改动
            label_map = {
                "added": "撤销新增（删除文件）…",
                "deleted": "恢复已删除文件…",
                "modified": "撤销此修改（恢复基线）…",
            }
            revert_label = "撤销重命名…" if item.is_rename else label_map.get(item.status, "撤销此文件改动…")
            revert_act = QAction(revert_label, menu)
            can_restore = self._writable and (
                item.restorable or (item.is_rename and self._rollback_single is not None)
            )
            revert_act.setEnabled(can_restore)
            revert_act.triggered.connect(lambda: self._confirm_and_restore(item))
            menu.addAction(revert_act)

            menu.addSeparator()

            # 打开文件
            if item.status != "deleted":
                open_act = QAction("在编辑器中打开", menu)
                open_act.triggered.connect(
                    lambda: self._on_open_file and self._on_open_file(item.rel_path)
                )
                menu.addAction(open_act)

            # 复制相对路径
            copy_act = QAction("复制相对路径", menu)
            copy_act.triggered.connect(
                lambda: QApplication.clipboard().setText(item.rel_path)
            )
            menu.addAction(copy_act)
            menu.addSeparator()

        refresh_act = QAction("刷新改动列表", menu)
        refresh_act.triggered.connect(self._on_refresh_clicked)
        menu.addAction(refresh_act)

        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.exec(QCursor.pos())

    def _confirm_and_restore(self, item: ChangeItem) -> None:
        ans = QMessageBox.question(
            self,
            "撤销改动确认",
            f"确定要撤销「{item.rel_path}」的改动吗？\n\n此操作将放弃所有未提交修改并恢复到基线内容，此操作无法撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._async_restore_item(item)

    def _async_restore_item(self, item: ChangeItem) -> None:
        """异步撤销单个文件改动，带有全屏加载遮罩与动效。"""
        if not self._writable:
            return
        can_restore_rename = bool(item.is_rename and self._rollback_single is not None)
        if not item.restorable and not can_restore_rename:
            return

        def _do_restore():
            if self._rollback_single is not None:
                return self._rollback_single(item)
            if item.is_rename:
                return "重命名改动无法直接恢复"
            baseline = None
            if item.status == "modified":
                baseline = self._snapshot.content_of(item.baseline_rel_path)
                if baseline is None:
                    return "基线内容不可用，无法恢复到基线"
            result = self._writer.restore_file(
                item.rel_path,
                status=item.status,
                baseline_text=baseline,
                trash_path=item.trash_path,
            )
            if not result.written:
                return result.error or "未知原因"
            return None

        def _on_restore_done(err):
            if err:
                self._status_label.setText(f"撤销失败：{err}")
                QMessageBox.warning(self, "撤销失败", f"撤销文件改动失败：\n\n{err}")
                return
            if self._on_restored is not None:
                self._on_restored()
            self._status_label.setText(f"已撤销改动：{item.rel_path}")
            self._update_action_state()

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            _do_restore,
            title="正在撤销文件改动…",
            description=f"正在将「{item.rel_path}」恢复到基线状态并更新工作区，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_restore_done,
        )

    def _on_restore_clicked(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        if not self.isVisible():
            # 兼容无头单元测试（非离屏交互）
            self._do_restore_item(item)
            return
        self._confirm_and_restore(item)

    def _do_restore_item(self, item: ChangeItem) -> None:
        if not self._writable:
            return
        can_restore_rename = bool(item.is_rename and self._rollback_single is not None)
        if not item.restorable and not can_restore_rename:
            return

        if self._rollback_single is not None:
            err = self._rollback_single(item)
            if err:
                self._status_label.setText(f"撤销失败：{err}")
                return
            if self._on_restored is not None:
                self._on_restored()
            self._status_label.setText(f"已撤销改动：{item.rel_path}")
            self._update_action_state()
            return

        # 回退到原有 writer.restore_file 逻辑（用于未传 rollback_single 的场景/单测）
        if item.is_rename:
            return
        baseline = None
        if item.status == "modified":
            baseline = self._snapshot.content_of(item.baseline_rel_path)
            if baseline is None:
                self._status_label.setText("基线内容不可用，无法恢复到基线")
                return
        result = self._writer.restore_file(
            item.rel_path,
            status=item.status,
            baseline_text=baseline,
            trash_path=item.trash_path,
        )
        if not result.written:
            self._status_label.setText(
                "恢复失败：{0}".format(result.error or "未知原因")
            )
            return
        if self._on_restored is not None:
            self._on_restored()
        self._update_action_state()

    def _on_rollback_all(self) -> None:
        if not self._writable or not self._items:
            return
        if self._rollback_all is not None:
            scope = "将用版本控制恢复当前项目的全部未提交改动（{0} 项）。"
        else:
            scope = "将回滚本次会话的全部改动（{0} 项：编辑 / 重命名 / 新增 / 删除）。"
        answer = QMessageBox.question(
            self,
            "回滚全部改动",
            scope.format(len(self._items)) + "\n\n确认？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def _do_rollback() -> List[str]:
            if self._rollback_all is not None:
                return self._rollback_all()
            else:
                return self._writer.rollback()

        def _on_rollback_done(failures: List[str]) -> None:
            if failures:
                self._status_label.setText(
                    "回滚失败：{0}".format(", ".join(failures))
                )
                QMessageBox.warning(self, "回滚失败", "回滚全部改动失败：\n\n" + "\n".join(failures))
                return
            if self._on_restored is not None:
                self._on_restored()
            self._update_action_state()
            self._status_label.setText("已成功回滚全部未提交改动")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            _do_rollback,
            title="正在回滚全部改动…",
            description=f"正在恢复工作区中的 {len(self._items)} 项改动到基准版本，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_rollback_done,
        )

    # --- 侧栏分组清单、范围切换与同步预检 ---

    def scope(self) -> str:
        return self._scope

    def set_scope(self, scope: str) -> None:
        normalized = "worktree" if scope == "worktree" else "current"
        if normalized == "worktree" and self._source != "git":
            normalized = "current"
        if self._scope == normalized:
            return
        self._scope = normalized
        idx = self._scope_combo.findData(normalized)
        if idx >= 0 and self._scope_combo.currentIndex() != idx:
            self._scope_combo.blockSignals(True)
            self._scope_combo.setCurrentIndex(idx)
            self._scope_combo.blockSignals(False)
        self._refill_sidebar_tree()
        self._update_action_state()

    def _on_scope_combo_changed(self, index: int) -> None:
        data = self._scope_combo.itemData(index)
        self.set_scope("worktree" if data == "worktree" else "current")

    def sync_state(self) -> Optional[GitSyncState]:
        return self._sync_state

    def sync_banner_text(self) -> str:
        return self._sync_banner_label.text() if self._sync_banner.isVisible() else ""

    def set_sidebar_data(
        self,
        *,
        drafts: Sequence[SidebarChangeEntry],
        current_items: Sequence[SidebarChangeEntry],
        other_worktree_items: Sequence[SidebarChangeEntry] = (),
        sync_state: Optional[GitSyncState] = None,
    ) -> None:
        """推送侧栏三分组数据与同步状态快照。"""
        self._draft_entries = list(drafts)
        self._current_entries = list(current_items)
        self._other_worktree_entries = list(other_worktree_items)
        self._sync_state = sync_state

        live_current_keys = {e.key for e in self._current_entries}
        self._unchecked_current_keys &= live_current_keys
        live_other_keys = {e.key for e in self._other_worktree_entries}
        self._checked_other_keys &= live_other_keys

        self._render_sync_status()
        self._refill_sidebar_tree()
        self._update_action_state()

    def set_draft_entries(self, drafts: Sequence[SidebarChangeEntry]) -> None:
        """仅刷新「未保存草稿」分组，编辑输入时零子进程开销。"""
        self._draft_entries = list(drafts)
        self._refill_sidebar_tree()
        self._update_action_state()

    def _render_sync_status(self) -> None:
        if not self._sidebar_mode:
            return
        is_git = self._source == "git" and self.detection_mode() == "vcs"
        wt_idx = self._scope_combo.findData("worktree")
        if wt_idx >= 0:
            model = self._scope_combo.model()
            if hasattr(model, "item"):
                wt_item = model.item(wt_idx)
                if wt_item is not None:
                    wt_item.setEnabled(is_git)
        if not is_git and self._scope == "worktree":
            self._scope = "current"
            self._scope_combo.blockSignals(True)
            self._scope_combo.setCurrentIndex(0)
            self._scope_combo.blockSignals(False)

        if self._sync_state is not None and is_git:
            self._sync_status_label.setText(self._sync_state.sync_badge_text)
            self._sync_status_label.setToolTip(self._sync_state.pull_guidance)
        else:
            src_label = _SOURCE_LABELS.get(self._source, self._source)
            self._sync_status_label.setText(src_label)
            self._sync_status_label.setToolTip(self._source_note or src_label)

    def _is_entry_checked(self, entry: SidebarChangeEntry) -> bool:
        if not entry.checkable:
            return False
        if entry.group == "current_doc":
            return entry.key not in self._unchecked_current_keys
        if entry.group == "other_worktree":
            return entry.key in self._checked_other_keys
        return False

    def set_entry_checked(self, key: str, checked: bool) -> bool:
        entry = self._entries_by_key.get(key)
        if entry is None or not entry.checkable:
            return False
        if entry.group == "current_doc":
            if checked:
                self._unchecked_current_keys.discard(key)
            else:
                self._unchecked_current_keys.add(key)
        elif entry.group == "other_worktree":
            if checked:
                self._checked_other_keys.add(key)
            else:
                self._checked_other_keys.discard(key)
        self._refill_sidebar_tree()
        self._update_action_state()
        return True

    def checked_entries(self) -> List[SidebarChangeEntry]:
        result: List[SidebarChangeEntry] = []
        for entry in self._current_entries:
            if self._is_entry_checked(entry):
                result.append(entry)
        if self._scope == "worktree":
            for entry in self._other_worktree_entries:
                if self._is_entry_checked(entry):
                    result.append(entry)
        return result

    def checked_commit_paths(self) -> List[str]:
        paths: List[str] = []
        for entry in self.checked_entries():
            target = (
                entry.repo_rel_path
                if (self._scope == "worktree" or entry.group == "other_worktree")
                else entry.rel_path
            )
            if target and target not in paths:
                paths.append(target)
        return paths

    def select_and_open_diff(self, key: str) -> bool:
        """选中指定条目并在中央打开差异对比标签页。"""
        entry = self._entries_by_key.get(key)
        if entry is None:
            return False
        for i in range(self._tree.topLevelItemCount()):
            group_item = self._tree.topLevelItem(i)
            for j in range(group_item.childCount()):
                child = group_item.child(j)
                if child.data(0, Qt.ItemDataRole.UserRole) == key:
                    self._tree.setCurrentItem(child)
                    break
        if self._on_open_diff is not None:
            self._on_open_diff(entry)
        return True

    def _refill_sidebar_tree(self) -> None:
        if not self._sidebar_mode:
            return
        prev_key = None
        cur_item = self._tree.currentItem()
        if cur_item is not None:
            val = cur_item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(val, str):
                prev_key = val

        # 重建整棵树会丢失滚动与分组展开状态；先按分组标题快照，重建后恢复。
        scroll_bar = self._tree.verticalScrollBar()
        prev_scroll = scroll_bar.value()
        prev_expanded: Dict[str, bool] = {}
        for i in range(self._tree.topLevelItemCount()):
            group_item = self._tree.topLevelItem(i)
            has_entry = any(
                isinstance(
                    group_item.child(j).data(0, Qt.ItemDataRole.UserRole), str
                )
                for j in range(group_item.childCount())
            )
            if not has_entry:
                # 空分组的占位提示不代表用户的展开/折叠意图，沿用默认展开规则。
                continue
            base_title = group_item.text(0).split(" (", 1)[0]
            prev_expanded[base_title] = group_item.isExpanded()

        self._populating_tree = True
        try:
            self._tree.clear()
            self._entries_by_key.clear()

            bold_font = QFont(self._tree.font())
            bold_font.setBold(True)

            def _add_group(
                title: str,
                entries: Sequence[SidebarChangeEntry],
                *,
                expanded: bool = True,
                empty_hint: str = "",
            ) -> QTreeWidgetItem:
                g = QTreeWidgetItem([f"{title} ({len(entries)})"])
                g.setFont(0, bold_font)
                g.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self._tree.addTopLevelItem(g)
                if not entries and empty_hint:
                    hint_item = QTreeWidgetItem([empty_hint])
                    hint_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    g.addChild(hint_item)
                for entry in entries:
                    self._entries_by_key[entry.key] = entry
                    tag = _ITEM_LABELS.get(entry.status, entry.status)
                    suffix = ""
                    if entry.staged and not entry.unstaged:
                        suffix = " · 已暂存"
                    elif entry.staged and entry.unstaged:
                        suffix = " · 暂存+改动"
                    label = f"[{tag}] {entry.display_path}{suffix}"
                    child = QTreeWidgetItem([label])
                    child.setData(0, Qt.ItemDataRole.UserRole, entry.key)
                    child.setToolTip(
                        0,
                        f"{entry.repo_rel_path or entry.display_path}（单击查看差异对比）",
                    )
                    flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    if entry.checkable:
                        flags |= Qt.ItemFlag.ItemIsUserCheckable
                        child.setFlags(flags)
                        child.setCheckState(
                            0,
                            Qt.CheckState.Checked
                            if self._is_entry_checked(entry)
                            else Qt.CheckState.Unchecked,
                        )
                    else:
                        child.setFlags(flags)
                    g.addChild(child)
                    if prev_key and entry.key == prev_key:
                        self._tree.setCurrentItem(child)
                if entries and title in prev_expanded:
                    g.setExpanded(prev_expanded[title])
                else:
                    g.setExpanded(expanded)
                return g

            _add_group(
                "未保存草稿",
                self._draft_entries,
                expanded=bool(self._draft_entries),
                empty_hint="（无未保存草稿）",
            )
            _add_group(
                "当前文档待提交",
                self._current_entries,
                expanded=True,
                empty_hint="（当前文档无待提交改动）",
            )
            if self._source == "git" and self.detection_mode() == "vcs":
                if self._scope == "worktree":
                    _add_group(
                        "同工作树其他改动",
                        self._other_worktree_entries,
                        expanded=True,
                        empty_hint="（工作树内无其他文档改动）",
                    )
                elif self._other_worktree_entries:
                    g_hint = QTreeWidgetItem(
                        [f"同工作树其他改动 ({len(self._other_worktree_entries)} · 切至「整个工作树」勾选)"]
                    )
                    g_hint.setFont(0, bold_font)
                    g_hint.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    self._tree.addTopLevelItem(g_hint)
                    for entry in self._other_worktree_entries:
                        self._entries_by_key[entry.key] = entry
                        tag = _ITEM_LABELS.get(entry.status, entry.status)
                        child = QTreeWidgetItem([f"[{tag}] {entry.display_path}"])
                        child.setData(0, Qt.ItemDataRole.UserRole, entry.key)
                        child.setToolTip(
                            0,
                            f"{entry.repo_rel_path}（单击查看差异；切换到「整个工作树」可勾选提交）",
                        )
                        child.setFlags(
                            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                        )
                        g_hint.addChild(child)
                    g_hint.setExpanded(
                        prev_expanded.get("同工作树其他改动", False)
                    )
        finally:
            self._populating_tree = False

        scroll_bar.setValue(prev_scroll)
        if prev_scroll:
            # 重建后首次布局前滚动范围可能仍是旧值，下个事件循环再校正一次。
            QTimer.singleShot(
                0, lambda v=prev_scroll, bar=scroll_bar: bar.setValue(v)
            )

    def _on_tree_item_changed(self, tree_item: QTreeWidgetItem, column: int) -> None:
        if self._populating_tree or column != 0:
            return
        key = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return
        entry = self._entries_by_key.get(key)
        if entry is None or not entry.checkable:
            return
        checked = tree_item.checkState(0) == Qt.CheckState.Checked
        if entry.group == "current_doc":
            if checked:
                self._unchecked_current_keys.discard(key)
            else:
                self._unchecked_current_keys.add(key)
        elif entry.group == "other_worktree":
            if checked:
                self._checked_other_keys.add(key)
            else:
                self._checked_other_keys.discard(key)
        self._update_sidebar_sync_buttons()

    def _is_check_indicator_click(
        self, tree_item: QTreeWidgetItem, column: int
    ) -> bool:
        """本次鼠标点击是否落在该行的勾选指示器上。"""
        if column != 0 or not (
            tree_item.flags() & Qt.ItemFlag.ItemIsUserCheckable
        ):
            return False
        pos = self._tree.viewport().mapFromGlobal(QCursor.pos())
        item_rect = self._tree.visualItemRect(tree_item)
        if not item_rect.isValid() or not item_rect.contains(pos):
            return False
        option = QStyleOptionViewItem()
        option.initFrom(self._tree)
        option.rect = item_rect
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        option.widget = self._tree
        check_rect = self._tree.style().subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator,
            option,
            self._tree,
        )
        # 指示器边缘留 1px 容差，避免高 DPI 下点到边框被当成行点击。
        return check_rect.adjusted(-1, -1, 1, 1).contains(pos)

    def _on_tree_item_clicked(self, tree_item: QTreeWidgetItem, column: int) -> None:
        if column != 0:
            return
        if self._is_check_indicator_click(tree_item, column):
            # 点击勾选指示器同样会触发 itemClicked；勾选状态由 itemChanged
            # 同步按钮，此时不要打开/聚焦中央差异页。
            return
        key = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return
        entry = self._entries_by_key.get(key)
        if entry is None:
            return
        if self._on_open_diff is not None:
            self._on_open_diff(entry)
        self._update_action_state()

    def _on_tree_item_double_clicked(self, tree_item: QTreeWidgetItem, column: int) -> None:
        if column != 0:
            return
        key = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return
        entry = self._entries_by_key.get(key)
        if entry is None:
            return
        if (
            entry.group in ("draft", "current_doc")
            and entry.status != "deleted"
            and self._on_open_file is not None
            and entry.rel_path.endswith((".md", ".markdown"))
        ):
            self._on_open_file(entry.rel_path)

    def _on_tree_current_changed(self, _current, _previous) -> None:
        self._update_action_state()

    def _show_tree_context_menu(self, pos) -> None:
        tree_item = self._tree.itemAt(pos)
        entry = None
        if tree_item is not None:
            key = tree_item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(key, str):
                entry = self._entries_by_key.get(key)

        menu = QMenu(self)
        if entry is not None:
            diff_act = QAction("在中央打开差异对比", menu)
            diff_act.triggered.connect(lambda: self._on_open_diff and self._on_open_diff(entry))
            menu.addAction(diff_act)

            if entry.group == "draft" and self._on_save_draft is not None:
                save_act = QAction("保存当前草稿", menu)
                save_act.triggered.connect(lambda: self._on_save_draft(entry.rel_path))
                menu.addAction(save_act)

            if (
                entry.group in ("draft", "current_doc")
                and entry.status != "deleted"
                and self._on_open_file is not None
            ):
                open_act = QAction("在编辑器中打开", menu)
                open_act.triggered.connect(lambda: self._on_open_file(entry.rel_path))
                menu.addAction(open_act)

            if (
                entry.item is not None
                and self._writable
                and (entry.item.restorable or (entry.item.is_rename and self._rollback_single is not None))
            ):
                menu.addSeparator()
                rev_act = QAction("撤销此文件改动 (还原到基线)", menu)
                rev_act.triggered.connect(lambda: self._confirm_and_restore(entry.item))
                menu.addAction(rev_act)

            copy_act = QAction("复制路径", menu)
            copy_act.triggered.connect(
                lambda: QApplication.clipboard().setText(entry.repo_rel_path or entry.display_path)
            )
            menu.addAction(copy_act)
            menu.addSeparator()

        refresh_act = QAction("刷新改动列表", menu)
        refresh_act.triggered.connect(self._on_refresh_clicked)
        menu.addAction(refresh_act)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.exec(QCursor.pos())

    def _populate_more_menu(self) -> None:
        self._more_menu.clear()
        refresh_act = self._more_menu.addAction("刷新改动 (Ctrl+R)")
        refresh_act.triggered.connect(self._on_refresh_clicked)

        if self._source == "git" and self._on_fetch_remote is not None:
            fetch_act = self._more_menu.addAction("刷新远端状态 (git fetch)")
            fetch_act.triggered.connect(self._on_fetch_remote_clicked)

        self._more_menu.addSeparator()
        vcs_mode_act = self._more_menu.addAction("检测模式：Git / 版本控制")
        vcs_mode_act.setCheckable(True)
        vcs_mode_act.setChecked(self.detection_mode() == "vcs")
        vcs_mode_act.triggered.connect(lambda: self._switch_detection_mode("vcs"))

        local_mode_act = self._more_menu.addAction("检测模式：本地快照记录")
        local_mode_act.setCheckable(True)
        local_mode_act.setChecked(self.detection_mode() == "local")
        local_mode_act.triggered.connect(lambda: self._switch_detection_mode("local"))

        if self.detection_mode() == "local" and self._on_set_baseline is not None:
            base_act = self._more_menu.addAction("设为新基线")
            base_act.setEnabled(self._writable and bool(self._items))
            base_act.triggered.connect(self._on_set_baseline_clicked)

        if self._source == "git" and self.detection_mode() == "vcs":
            self._more_menu.addSeparator()
            if self._on_stash is not None:
                stash_act = self._more_menu.addAction("暂存工作区改动 (Stash)")
                stash_act.setEnabled(
                    self._writable and (bool(self._current_entries) or bool(self._other_worktree_entries))
                )
                stash_act.triggered.connect(self._on_stash_clicked)
            if self._on_pop_stash is not None:
                pop_act = self._more_menu.addAction("恢复暂存改动 (Stash Pop)")
                pop_act.setEnabled(self._writable)
                pop_act.triggered.connect(self._on_pop_stash_clicked)

        self._more_menu.addSeparator()
        rb_act = self._more_menu.addAction("回滚全部会话改动…")
        rb_act.setEnabled(self._writable and bool(self._items))
        rb_act.triggered.connect(self._on_rollback_all)

        if self._on_export_review is not None:
            rev_exp = self._more_menu.addAction("导出评审稿…")
            rev_exp.triggered.connect(self._on_export_review)

        rev_rec = self._more_menu.addAction("生成修订记录…")
        rev_rec.setEnabled(self._has_revision_candidates())
        rev_rec.triggered.connect(self._on_generate_revision_record)

        if self._on_open_trash is not None:
            self._more_menu.addSeparator()
            trash_act = self._more_menu.addAction("浏览回收站…")
            trash_act.triggered.connect(self._on_open_trash)

    def _switch_detection_mode(self, mode: str) -> None:
        idx = self._mode_combo.findData(mode)
        if idx >= 0 and self._mode_combo.currentIndex() != idx:
            self._mode_combo.setCurrentIndex(idx)

    def _update_sidebar_sync_buttons(self) -> None:
        if not self._sidebar_mode:
            return
        is_vcs = self._source in ("git", "svn") and self.detection_mode() == "vcs"
        is_git = self._source == "git" and self.detection_mode() == "vcs"
        checked = self.checked_entries()
        count = len(checked)
        self._sidebar_commit_btn.setText(f"提交勾选 ({count})" if count else "提交勾选")
        self._sidebar_commit_btn.setEnabled(
            bool(
                self._writable
                and is_vcs
                and count > 0
                and (self._on_commit_files is not None or self._on_commit is not None)
            )
        )
        self._sidebar_pull_btn.setEnabled(bool(self._writable and is_vcs and self._on_pull is not None))
        self._sidebar_push_btn.setEnabled(bool(self._writable and is_git and self._on_push is not None))
        if self._sync_state is not None and is_git:
            pull_tip = f"拉取更新（{self._sync_state.sync_badge_text}）"
            push_tip = f"推送到 {self._sync_state.push_target_label}"
            self._sidebar_push_btn.setText(f"推送 ↑{self._sync_state.ahead}" if self._sync_state.ahead else "推送 ↑")
            self._sidebar_pull_btn.setText(f"拉取 ↓{self._sync_state.behind}" if self._sync_state.behind else "拉取 ↓")
            self._sidebar_pull_btn.setToolTip(pull_tip)
            self._sidebar_push_btn.setToolTip(push_tip)
        else:
            self._sidebar_pull_btn.setText("拉取 ↓")
            self._sidebar_push_btn.setText("推送 ↑")

    def _show_sync_banner(
        self,
        message: str,
        *,
        can_save_drafts: bool = False,
        can_stash_retry: bool = False,
        can_fetch: bool = True,
    ) -> None:
        self._sync_banner_label.setText(message)
        self._banner_save_btn.setVisible(bool(can_save_drafts and self._on_save_all_drafts is not None))
        self._banner_stash_btn.setVisible(bool(can_stash_retry and self._on_stash is not None))
        self._banner_fetch_btn.setVisible(bool(can_fetch and self._on_fetch_remote is not None))
        self._sync_banner.show()

    def _on_banner_save_drafts(self) -> None:
        if self._on_save_all_drafts is not None:
            self._on_save_all_drafts()
        self._sync_banner.hide()
        self._on_refresh_clicked()

    def _has_untracked_worktree_changes(self) -> bool:
        """侧栏条目中是否存在未跟踪的新增文件（stash 需 -u 才能清空工作树）。"""
        entries = (
            *self._draft_entries,
            *self._current_entries,
            *self._other_worktree_entries,
        )
        return any(entry.untracked for entry in entries)

    def _on_banner_stash_and_pull(self) -> None:
        if self._on_stash is None:
            return
        include_untracked = self._has_untracked_worktree_changes()
        message = "拉取更新前暂存改动" + (
            "（含未跟踪文件）" if include_untracked else ""
        )

        def _do_stash() -> Tuple[bool, Optional[str]]:
            try:
                return self._on_stash(message, include_untracked=include_untracked)
            except TypeError:
                # 兼容旧实现：不支持 include_untracked 时退回仅暂存已跟踪改动。
                return self._on_stash(message)

        def _on_stash_done(result: Tuple[bool, Optional[str]]) -> None:
            st_ok, st_err = result
            if not st_ok:
                QMessageBox.warning(
                    self, "暂存失败", f"暂存本地改动失败：\n\n{st_err}"
                )
                return
            self._sync_banner.hide()
            self._on_refresh_clicked()
            QTimer.singleShot(50, self._on_pull_clicked)

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            _do_stash,
            title="正在暂存工作区改动…",
            description="正在执行 git stash 暂存本地改动，随后重试拉取，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_stash_done,
        )

    def _on_fetch_remote_clicked(self) -> None:
        if self._on_fetch_remote is None:
            return

        def _on_done(result):
            ok, err = result
            if ok:
                self._status_label.setText("已刷新远端引用与同步状态")
                self._on_refresh_clicked()
            else:
                self._status_label.setText(f"刷新远端失败：{err}")
                QMessageBox.warning(self, "刷新远端失败", f"获取远端状态失败：\n\n{err}")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            self._on_fetch_remote,
            title="正在刷新远端状态…",
            description="正在执行 git fetch --prune 获取最新远端引用，不会修改本地工作区…",
            dark=getattr(self, "_dark", False),
            on_success=_on_done,
        )

    def preflight_pull(self) -> Tuple[bool, str, Optional[GitSyncState]]:
        """执行拉取前的同步状态检查：识别无上游、分歧、草稿与非空工作树。"""
        if self._source != "git" or self._on_inspect_sync is None:
            return True, "", None
        state = self._on_inspect_sync()
        self._sync_state = state
        self._render_sync_status()
        self._update_sidebar_sync_buttons()
        if state is None:
            return True, "", None
        if not state.can_fast_forward_pull:
            return False, state.pull_guidance, state
        return True, state.pull_guidance, state

    def trigger_push(self) -> None:
        self._on_push_clicked()

    def trigger_pull(self) -> None:
        self._on_pull_clicked()

    def _on_commit_clicked(self) -> None:
        """「提交改动 / 提交勾选」：仅作用于确认时勾选且可提交的文件（绝不包含草稿与 .state）。"""
        if not self._writable or self._source not in ("git", "svn"):
            return
        if self._on_commit is None and self._on_commit_files is None:
            self._status_label.setText("提交功能不可用（未配置版本控制提交）")
            return

        if self._sidebar_mode:
            checked_entries = self.checked_entries()
            if not checked_entries:
                self._status_label.setText("请先勾选至少一个待提交文件")
                return
            dialog_items: List[ChangeItem] = []
            for entry in checked_entries:
                path_label = (
                    entry.repo_rel_path
                    if (self._scope == "worktree" or entry.group == "other_worktree")
                    else entry.rel_path
                )
                dialog_items.append(
                    ChangeItem(
                        rel_path=path_label,
                        status=entry.status,
                        baseline_rel_path=entry.old_path or path_label,
                        restorable=bool(entry.item.restorable) if entry.item is not None else False,
                        old_path=entry.old_path,
                    )
                )
        else:
            if not self._items:
                return
            dialog_items = list(self._items)

        from doc_tool.ui.content.git_commit_dialog import GitCommitDialog

        dark = getattr(self, "_dark", False)
        can_push = bool(self._on_push is not None and self._source == "git")
        dlg = GitCommitDialog(dialog_items, dark=dark, can_push=can_push, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        message = dlg.commit_message.strip()
        selected_paths = list(dlg.selected_paths)
        should_push = dlg.should_push
        active_scope = self._scope if self._sidebar_mode else "current"

        def _do_commit() -> Tuple[List[str], Optional[PushResult]]:
            if self._on_commit_files is not None and selected_paths:
                try:
                    failures = self._on_commit_files(selected_paths, message, active_scope)
                except TypeError:
                    failures = self._on_commit_files(selected_paths, message)
            elif self._on_commit is not None:
                failures = self._on_commit(message)
            else:
                return ["未配置提交处理函数"], None

            push_res = None
            if not failures and should_push and self._on_push is not None:
                push_res = self._on_push()
            return failures, push_res

        def _on_commit_done(result: Tuple[List[str], Optional[PushResult]]) -> None:
            failures, push_res = result
            if failures:
                self._status_label.setText(
                    "提交失败：{0}".format(", ".join(failures))
                )
                QMessageBox.warning(self, "提交失败", "提交改动失败：\n\n" + "\n".join(failures))
                return

            if self._on_restored is not None:
                self._on_restored()
            self._update_action_state()

            if should_push and push_res is not None:
                if push_res.ok:
                    self._status_label.setText(
                        f"已提交并推送（{len(selected_paths)} 项）：{push_res.summary}"
                    )
                    QMessageBox.information(
                        self,
                        "提交并推送成功",
                        f"改动已提交并成功推送至远端。\n\n{push_res.summary}",
                    )
                else:
                    self._status_label.setText(f"提交成功，但推送失败：{push_res.error}")
                    QMessageBox.warning(
                        self,
                        "推送失败",
                        f"改动已成功提交到本地仓库，但推送到远端失败：\n\n{push_res.error}",
                    )
            else:
                self._status_label.setText(f"已提交 {len(selected_paths)} 项改动：{message}")

        top = self.window() if hasattr(self, "window") and self.window() else self
        title = "正在提交并推送改动…" if should_push else "正在提交改动…"
        desc = (
            f"正在提交 {len(selected_paths)} 个文件并推送到远端，请稍候…"
            if should_push
            else f"正在提交选中的 {len(selected_paths)} 个文件到版本控制，请稍候…"
        )
        run_async_operation(
            top,
            _do_commit,
            title=title,
            description=desc,
            dark=dark,
            on_success=_on_commit_done,
        )

    def _on_push_clicked(self) -> None:
        """「推送」：展示实际跟踪目标与待推送提交数，确认后异步推送并刷新状态。"""
        if not self._writable or self._on_push is None or self._source != "git":
            return
        state = self._on_inspect_sync() if self._on_inspect_sync is not None else self._sync_state
        self._sync_state = state
        self._render_sync_status()
        self._update_sidebar_sync_buttons()

        if state is not None and state.detached:
            QMessageBox.warning(
                self,
                "无法推送",
                "当前处于游离头指针 (Detached HEAD)，请先切到具体分支后再推送。",
            )
            return

        if state is not None:
            ahead_desc = f"待推送提交数：{state.ahead} 个" if state.upstream else "首次推送并建立远端跟踪分支"
            behind_warn = (
                f"\n注意：远端领先本地 {state.behind} 个提交，直接推送可能被远端拒绝。"
                if state.behind > 0
                else ""
            )
            prompt = (
                f"当前分支：{state.branch}\n"
                f"推送目标：{state.push_target_label}\n"
                f"{ahead_desc}{behind_warn}\n\n确认推送？"
            )
        else:
            prompt = "确定要将当前分支的本地提交推送至远端仓库吗？"

        ans = QMessageBox.question(
            self,
            "推送当前分支",
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        def _on_push_done(res: PushResult) -> None:
            if res.ok:
                self._status_label.setText(res.summary or "推送成功")
                if self._on_restored is not None:
                    self._on_restored()
                self._on_refresh_clicked()
                QMessageBox.information(self, "推送成功", res.summary or "已成功推送到远端仓库。")
            else:
                self._status_label.setText(f"推送失败：{res.error}")
                QMessageBox.warning(self, "推送失败", f"推送代码到远端失败：\n\n{res.error}")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            self._on_push,
            title="正在推送分支…",
            description="正在将当前分支的本地提交推送到远端仓库，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_push_done,
        )

    def _on_stash_clicked(self) -> None:
        """「暂存改动」：将工作区未提交修改暂存到 git stash。"""
        if not self._writable or self._on_stash is None or self._source != "git":
            return
        msg, ok = QInputDialog.getText(
            self,
            "暂存改动 (Git Stash)",
            "可选：输入暂存备注说明（留空则使用默认说明）：",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if not ok:
            return

        def _on_stash_done(result: Tuple[bool, Optional[str]]) -> None:
            st_ok, st_err = result
            if st_ok:
                self._status_label.setText("已将未提交改动暂存 (git stash)")
                if self._on_restored is not None:
                    self._on_restored()
                self._update_action_state()
            elif st_err and "没有需要暂存" in st_err:
                ans = QMessageBox.question(
                    self,
                    "暂存改动",
                    "当前已跟踪文件没有改动。是否包含未跟踪的新增文件一起暂存？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if ans == QMessageBox.StandardButton.Yes:
                    try:
                        u_ok, u_err = self._on_stash(msg.strip(), include_untracked=True)
                    except TypeError:
                        u_ok, u_err = self._on_stash(msg.strip())
                    if u_ok:
                        self._status_label.setText("已将未提交改动（含未跟踪文件）暂存")
                        if self._on_restored is not None:
                            self._on_restored()
                        self._update_action_state()
                    else:
                        self._status_label.setText(f"暂存失败：{u_err}")
                        QMessageBox.warning(self, "暂存失败", f"暂存改动失败：\n\n{u_err}")
            else:
                self._status_label.setText(f"暂存失败：{st_err}")
                QMessageBox.warning(self, "暂存失败", f"暂存改动失败：\n\n{st_err}")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            lambda: self._on_stash(msg.strip()),
            title="正在暂存工作区改动…",
            description="正在执行 git stash 将未提交修改暂存到栈区，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_stash_done,
        )

    def _on_pop_stash_clicked(self) -> None:
        """「恢复暂存」：从 git stash 恢复最近一次暂存的改动。"""
        if not self._writable or self._on_pop_stash is None or self._source != "git":
            return

        def _on_pop_done(result: Tuple[bool, Optional[str]]) -> None:
            p_ok, p_err = result
            if p_ok:
                self._status_label.setText("已恢复最近一次暂存的改动 (git stash pop)")
                if self._on_restored is not None:
                    self._on_restored()
                self._update_action_state()
            else:
                self._status_label.setText(f"恢复暂存失败：{p_err}")
                QMessageBox.warning(self, "恢复暂存失败", f"恢复暂存改动失败：\n\n{p_err}")
                if self._on_restored is not None:
                    self._on_restored()

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            self._on_pop_stash,
            title="正在恢复暂存改动…",
            description="正在执行 git stash pop 恢复工作区改动，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_pop_done,
        )

    def _on_pull_clicked(self) -> None:
        """「拉取」：先检查上游、分歧与工作树草稿/未提交改动，安全条件下快进拉取。"""
        if not self._writable or self._on_pull is None:
            return
        if self._source not in ("git", "svn"):
            return

        can_pull, guidance, state = self.preflight_pull()
        if not can_pull and state is not None:
            self._status_label.setText(guidance.splitlines()[0])
            if self._sidebar_mode:
                self._show_sync_banner(
                    guidance,
                    can_save_drafts=state.drafts_count > 0,
                    can_stash_retry=(
                        state.drafts_count == 0
                        and bool(state.worktree_changed_files)
                        and not state.is_diverged
                    ),
                    can_fetch=True,
                )
            QMessageBox.warning(self, "拉取前需处理当前状态", guidance)
            return

        if self._sidebar_mode:
            self._sync_banner.hide()

        verb = "git pull --ff-only" if self._source == "git" else "svn update"
        if state is not None and state.upstream:
            prompt = (
                f"当前分支：{state.branch}\n"
                f"跟踪上游：{state.upstream}\n"
                f"{guidance}\n\n确认拉取？"
            )
        else:
            prompt = f"将执行 {verb}，把远端最新变更同步到当前工作副本。\n\n请先保存所有打开的编辑内容。确认？"

        answer = QMessageBox.question(self, "拉取更新", prompt)
        if answer != QMessageBox.StandardButton.Yes:
            return

        def _on_pull_done(result: PullResult) -> None:
            message = ""
            if result.conflicts:
                QMessageBox.warning(
                    self,
                    "拉取存在冲突",
                    "以下 {0} 个文件有合并冲突，需要手工解决：\n\n{1}\n\n"
                    "请编辑冲突文件（或使用「回滚全部会话改动」放弃改动）后重新提交。".format(
                        len(result.conflicts), "\n".join(result.conflicts)
                    ),
                )
                message = "拉取：{0}，{1} 个文件冲突，需手工解决".format(
                    result.summary or "完成", len(result.conflicts)
                )
            elif not result.ok:
                err_text = result.error or "未知原因"
                self._status_label.setText("拉取失败：{0}".format(err_text.splitlines()[0]))
                if self._sidebar_mode:
                    self._show_sync_banner(
                        err_text,
                        can_save_drafts=False,
                        can_stash_retry=False,
                        can_fetch=True,
                    )
                QMessageBox.warning(self, "拉取失败", f"拉取更新失败：\n\n{err_text}")
                return
            else:
                message = "拉取完成：{0}".format(result.summary or "已更新")
            if self._on_restored is not None:
                self._on_restored()
            self._on_refresh_clicked()
            self._update_action_state()
            if message:
                self._status_label.setText(message)

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            self._on_pull,
            title="正在拉取远端更新…",
            description=f"正在执行 {verb} 获取最新改动，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_pull_done,
        )

    def _has_revision_candidates(self) -> bool:
        """是否存在可生成修订记录的 Markdown 改动条目（资源/project.yml 不计）。"""
        return any(
            item.rel_path.endswith((".md", ".markdown")) for item in self._items
        )

    def _on_generate_revision_record(self) -> None:
        """生成修订记录定位清单（章节->小节），弹窗展示可编辑并复制。"""
        if not self._items:
            return
        from doc_tool.application.content.revision_record import build_revision_record
        from doc_tool.ui.content.revision_record_dialog import RevisionRecordDialog

        RevisionRecordDialog(build_revision_record(self._items), parent=self).exec()
