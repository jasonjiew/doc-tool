# -*- coding: utf-8 -*-
"""内容工作区协调器：把章节树、编辑器、底部面板交给主窗口摆放。

不把树与面板打包进同一父容器，而是暴露命名子容器（``tree_host`` /
``tabs_host`` / ``panels_host``），由主窗口放入左侧 Dock / 中央区 / 底部
面板。索引在后台线程构建（可取消），完成后填充章节树并接线各面板。
写操作（保存/替换/重命名）后经回调刷新索引并请求校验管线。
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QTimer, Signal, QFileSystemWatcher
from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from doc_tool.application.content.index import ContentIndexService
from doc_tool.application.issues import (
    IssueRecord,
    issues_from_lint,
    issues_from_pipeline,
    issues_from_validation_report,
)
from doc_tool.application.content.lint import ContentLinter, TermStore
from doc_tool.application.content.quality_rules import QualityRulesConfig
from doc_tool.application.content.references import ReferenceScanner
from doc_tool.application.content.autosave import AutoSaveStore
from doc_tool.application.content.changes import ChangeItem, build_change_items
from doc_tool.application.content.snapshot import (
    ContentSnapshot,
    overlay_rename_status,
)
from doc_tool.application.content.tree import build_tree
from doc_tool.application.content.vcs_changes import (
    ChangeDetectionService,
    GitBranch,
    GitSyncState,
    PullResult,
    PushResult,
    commit_all,
    commit_files,
    pull_changes,
    rollback_all,
    rollback_single_file,
)
from doc_tool.application.content.unsaved import (
    UnsavedChoice,
    UnsavedResolver,
)
from doc_tool.application.content.workspace_state import (
    SessionState,
    WorkspaceStateStore,
)
from doc_tool.application.content.writer import (
    OP_CREATE,
    OP_DELETE,
    OP_EDIT,
    OP_RENAME,
    ContentWriter,
)
from doc_tool.domain.content_index import ContentIndex

from doc_tool.domain.paths import ProjectPaths
from doc_tool.application.review.review_store import ReviewStore
from doc_tool.ui.content.changes_panel import ChangesPanel
from doc_tool.ui.content.lint_panel import LintPanel
from doc_tool.ui.content.issues_panel import IssuesPanel
from doc_tool.ui.content.tabs_host import TabsHost
from doc_tool.ui.content.tree_panel import ChapterTree
from doc_tool.ui.operation_loading_overlay import run_async_operation
from doc_tool.ui.content.unsaved_prompt import confirm_unsaved_dialog


def _index_service_for(content_root, *, state_dir: Optional[Path] = None,
                       override_texts: Optional[Dict[str, str]] = None) -> ContentIndexService:
    """构造内容索引服务（V3.6 36-B）：默认启用项目级派生缓存。

    缓存只加速“读盘后解析”，任何失败（不可写、损坏、关闭）都会回退到直接读取
    源码；调用方无需处理异常，因此这里吞掉构造期异常并返回无缓存服务。
    """
    try:
        from doc_tool.application.content import incremental_index as _incremental

        project_root = Path(state_dir).parent if state_dir is not None else None
        cache_path = None
        if project_root is not None:
            cache_path = Path(project_root) / ".state" / "cache" / _incremental.CACHE_NAME
        cache = _incremental.ChapterCache(cache_path, enabled=cache_path is not None)
        fingerprint = _incremental.config_fingerprint(project_root) if project_root is not None else ""
        return ContentIndexService(content_root, cache=cache, config_fingerprint=fingerprint,
                                   override_texts=override_texts)
    except Exception:  # noqa: BLE001 - 缓存不可用时退回无缓存索引，功能不受影响
        return ContentIndexService(content_root, override_texts=override_texts)


# 侧栏同步状态缓存 TTL（秒）：inspect_sync_state 每次会起多个 git 子进程，
# 保存正文 / 切换改动页的高频刷新用短 TTL 去抖；拉取预检仍走实时读取。
_SYNC_STATE_CACHE_TTL = 2.5


def build_content_context(
    content_root: Path,
    assets_root: Optional[Path] = None,
    cancel_token=None,
    state_dir: Optional[Path] = None,
    vcs_service: Optional[Any] = None,
    on_event=None,
    discovered_files=None,
    first_screen_limit: int = 0,
) -> ContentIndex:
    """后台任务：构建索引 + 引用扫描 + 快照基线维护（供 TaskRunner 执行）。

    主窗口可请求首屏相对路径，后续解析进度仅上报计数。
    """
    service = _index_service_for(content_root, state_dir=state_dir)

    def _report(scanned: int, total: int) -> None:
        if on_event is None:
            return
        on_event(SimpleNamespace(
            stage="content-index", status="running",
            detail="已解析 {0}/{1} 个章节".format(scanned, total),
            metrics={"scanned": scanned, "totalFiles": total},
        ))

    if discovered_files is None and first_screen_limit:
        discovered_files = service.discover_files()
        if discovered_files and on_event is not None:
            first = [rel for rel, _ in discovered_files[:first_screen_limit]]
            on_event(SimpleNamespace(
                stage="content-index", status="running", detail="正在读取章节…",
                metrics={"firstChapters": first, "totalFiles": len(discovered_files)},
            ))
    index = service.build(cancel_token=cancel_token, on_progress=_report, discovered_files=discovered_files)
    if cancel_token and cancel_token.is_cancelled:
        return index
    ReferenceScanner(index, assets_root=assets_root).scan_all()
    if state_dir is not None:
        try:
            snapshot = ContentSnapshot(state_dir)
            snapshot.load()
            rel_files = index.all_files()
            if not snapshot.has_baseline:
                snapshot.take(content_root, rel_files)
                snapshot.save()
            else:
                snapshot.ensure_baseline_content(content_root, rel_files)
        except Exception:
            pass
    if cancel_token and cancel_token.is_cancelled:
        return index
    if vcs_service is not None:
        try:
            # 在后台线程中预热 VCS 变更与分支缓存，彻底消除主线程在加载完成时的卡顿
            vcs_service.detect()
            if cancel_token and cancel_token.is_cancelled:
                return index
            vcs_service.branches()
        except Exception:
            pass
    return index



class _DualModePanel(QWidget):
    """V3.0.6：将两个关联子面板收敛进单一底部 Tab，通过顶部胶囊切换。"""

    def __init__(self, first_label: str, first_widget: QWidget, second_label: str, second_widget: QWidget, parent=None) -> None:
        super().__init__(parent)
        from PySide6.QtWidgets import QHBoxLayout, QPushButton, QStackedWidget
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(4)
        bar_host = QWidget(self)
        bar_host.setObjectName("dualModeBar")
        bar = QHBoxLayout(bar_host)
        bar.setContentsMargins(6, 2, 6, 2)
        bar.setSpacing(6)
        self._btn_first = QPushButton(first_label, bar_host)
        self._btn_second = QPushButton(second_label, bar_host)
        self._btn_first.setCheckable(True)
        self._btn_second.setCheckable(True)
        bar.addWidget(self._btn_first)
        bar.addWidget(self._btn_second)
        bar.addStretch(1)
        layout.addWidget(bar_host)
        self._stack = QStackedWidget(self)
        self._stack.addWidget(first_widget)
        self._stack.addWidget(second_widget)
        layout.addWidget(self._stack, 1)
        self._btn_first.clicked.connect(lambda: self.show_mode(0))
        self._btn_second.clicked.connect(lambda: self.show_mode(1))
        self.show_mode(0)

    def show_mode(self, index: int) -> None:
        idx = 1 if index else 0
        self._stack.setCurrentIndex(idx)
        self._btn_first.setChecked(idx == 0)
        self._btn_second.setChecked(idx == 1)


class ContentWorkspace(QWidget):
    """内容工作区协调器。

    暴露子容器：``tree_host`` / ``tabs_host`` / ``panels_host``。

    ``on_status(message)``：向主窗口状态栏推送构建进度。
    ``on_open_file(rel_path)``：从树/结果打开文件时（主窗口可据此同步）。
    ``on_request_validate()``：替换/重命名写回后请求跑校验管线。
    ``on_index_ready()``：索引构建完成后回调（主窗口可启用菜单）。
    ``unsaved_resolver``：未保存确认决策函数（默认弹对话框；测试注入桩）。
    ``restore_drafts_choice``：崩溃草稿恢复决策（``list[str] -> bool``；
      默认弹「恢复/忽略」，测试注入桩）。
    """

    def __init__(
        self,
        content_root: Path,
        *,
        project_root: Optional[Path] = None,
        state_dir: Path,
        assets_root: Optional[Path] = None,
        writable: bool = True,
        on_status: Optional[Callable[[str], None]] = None,
        on_open_file: Optional[Callable[[str], None]] = None,
        on_navigate: Optional[Callable[[str, Optional[int], str], None]] = None,
        on_request_validate: Optional[Callable[[], None]] = None,
        on_index_ready: Optional[Callable[[], None]] = None,
        on_branch_changed: Optional[Callable[[str], None]] = None,
        on_stage: Optional[Callable[[str], None]] = None,
        unsaved_resolver: Optional[UnsavedResolver] = None,
        text_resolver: Optional[Callable[[str, str], str]] = None,
        restore_drafts_choice=None,
        change_detection_mode: Optional[str] = None,
        archived_session=None,
        on_worktree_drafts_count: Optional[Callable[[], int]] = None,
        on_lan_review: Optional[Callable[[], None]] = None,
        async_discovery: bool = False,
        pending_session: Optional[SessionState] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._async_discovery = async_discovery
        self._archived_session = archived_session
        self._on_worktree_drafts_count = on_worktree_drafts_count
        self._on_lan_review = on_lan_review
        self._content_root = Path(content_root).resolve()
        self._state_dir = Path(state_dir).resolve()
        if project_root is None:
            project_root = self._content_root.parent
        self._project_root = Path(project_root).resolve()
        # 窗口级变更检测器：Git > SVN > 本地快照（Project Context 隔离）。
        self._vcs = ChangeDetectionService(
            self._project_root, self._content_root
        )
        self._change_source = "local"
        self._change_source_note = ""
        if change_detection_mode is not None:
            self._change_detection_mode = change_detection_mode
        else:
            mode_file = self._state_dir / "change_mode.txt"
            if mode_file.exists():
                try:
                    self._change_detection_mode = mode_file.read_text(encoding="utf-8").strip() or "vcs"
                except Exception:
                    self._change_detection_mode = "vcs"
            else:
                self._change_detection_mode = "vcs"
        self._assets_root = Path(assets_root) if assets_root else None
        self._writable = writable
        self._on_status = on_status
        self._on_open_file = on_open_file
        self._on_navigate = on_navigate
        self._on_request_validate = on_request_validate
        self._on_index_ready = on_index_ready
        self._on_branch_changed = on_branch_changed
        self._on_stage = on_stage
        # 侧栏同步状态 TTL 缓存：(monotonic, worktree key, state)。
        self._sync_state_cache: Optional[
            Tuple[float, str, Optional[GitSyncState]]
        ] = None
        self._closing = False
        self._unsaved_resolver = unsaved_resolver or confirm_unsaved_dialog
        self._restore_drafts_choice = (
            restore_drafts_choice or self._default_restore_drafts_choice
        )
        self._pending_session = pending_session
        self._pipeline_issues: List[IssueRecord] = []
        self._validation_issues: List[IssueRecord] = []
        self._lint_issues: List[IssueRecord] = []

        self._index: Optional[ContentIndex] = None
        #: 本轮索引捕获标识（V3.6 36-D）：搜索结果带上它，旧轮结果可被识别。
        self._index_capture_id = ""
        self._index_capture_seq = 0
        #: MAIN2-C 3.4：章节操作代次——每轮写盘后自增，晚到请求据此作废。
        self._chapter_op_gen = 0
        self._index_service = _index_service_for(self._content_root, state_dir=self._state_dir)
        self._writer = ContentWriter(
            self._content_root, self._state_dir, assets_root=self._assets_root, writable=self._writable
        )
        # VCS 管理下的项目不生成 .md.bak（版本控制已提供恢复能力），
        # 避免 .bak 污染 git/svn 工作树；本地项目保持原备份/回滚行为。
        # 采用轻量化目录检查，杜绝在主线程构造函数中运行外部 git 子进程造成挂起。
        self._vcs_managed = False
        self.git_worktree_root = None
        try:
            from doc_tool.application.content.vcs_changes import find_git_repo_root, find_svn_wc_root
            self.git_worktree_root = find_git_repo_root(self._project_root)
            self._vcs_managed = self.git_worktree_root is not None or find_svn_wc_root(self._project_root) is not None
        except Exception:  # noqa: BLE001  # 检测失败不阻断打开
            self._vcs_managed = False
        self._writer.set_backup_enabled(not self._vcs_managed)
        self._term_store = TermStore(self._state_dir)
        self._autosave = AutoSaveStore(self._state_dir)
        self._session_store = WorkspaceStateStore(self._state_dir)

        # 当前会话新建的基线不能作为历史版本参与评审。
        self._snapshot = ContentSnapshot(self._state_dir)
        try:
            self._snapshot.load()
        except (OSError, ValueError, TypeError):
            pass
        self._trusted_baseline = self._snapshot.has_baseline

        from doc_tool.ui.task_bridge import TaskRunner

        self._runner = TaskRunner()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(80)
        self._poll_timer.timeout.connect(self._poll_index)

        # 命名子容器
        self.tree_host = QWidget(self)
        self._tree = ChapterTree(
            on_open=self._on_tree_open,
            on_refresh=self._rebuild_index,
            on_create_file=self._on_create_file,
            on_delete_file=self._on_delete_file,
            on_rename_file=self._on_rename_file,
            on_copy_file=self._on_copy_file,
            on_batch_copy=self._on_batch_copy,
            on_batch_move=self._on_batch_move,
            on_renumber_dir=self._on_renumber_dir,
            on_move_node=self._on_move_node,
            on_clear_markers=self._on_clear_markers,
            on_open_external=self._on_open_external,
            on_open_directory=self._on_open_directory,
            on_rollback_file=self._on_tree_rollback_file,
            content_root=self._content_root,
            writable=self._writable,
        )
        tree_layout = QVBoxLayout(self.tree_host)
        tree_layout.setContentsMargins(0, 0, 0, 0)
        tree_layout.addWidget(self._tree)
        self._tree.operations_menu.addAction("回收站", self.open_trash)

        self.tabs_host = TabsHost(
            self._writer,
            on_saved=self._on_file_saved,
            on_current_changed=self._on_current_file_changed,
            on_dirty_changed=self._on_editor_dirty_changed,
            assets_root=self._assets_root,
            writable=self._writable,
            autosave=self._autosave,
            text_resolver=text_resolver,
        )

        # 左侧「改动」侧栏容器（与章节树共用左侧 Dock，单击文件在中央 TabsHost 打开只读差异标签页）
        self.changes_host = QWidget(self)
        self._changes_loaded = False
        self.changes_host.installEventFilter(self)
        self._changes_host_layout = QVBoxLayout(self.changes_host)
        self._changes_host_layout.setContentsMargins(0, 0, 0, 0)
        self._changes_host_layout.setSpacing(0)

        self.panels_host = QWidget(self)
        self._panels = QTabWidget(self.panels_host)
        panels_layout = QVBoxLayout(self.panels_host)
        panels_layout.setContentsMargins(0, 0, 0, 0)
        panels_layout.addWidget(self._panels)
        # 索引就绪前的占位（「改动」已迁至独立左侧栏，不再占据底部工具面板）
        self._panel_factories = {
            "搜索与替换": self._create_search_panel,
            "问题与检查": self._create_quality_panel,
            "图片": self._create_image_panel,
            "评审": self._create_review_panel,
        }
        self._placeholder_tabs: Dict[str, QWidget] = {}
        for name in self._panel_factories:
            placeholder = QWidget(self.panels_host)
            placeholder.installEventFilter(self)
            self._panels.addTab(placeholder, name)
            self._placeholder_tabs[name] = placeholder

        self._review_timer = QTimer(self, singleShot=True)
        self._review_timer.timeout.connect(self._start_review)
        self._review_poll = QTimer(self, interval=60)
        self._review_poll.timeout.connect(self._finish_review)
        self._watch = QFileSystemWatcher(self)
        self._watch.fileChanged.connect(self.schedule_review)
        self._watch.directoryChanged.connect(self.schedule_review)
        self._watch_pending = []
        self._watch_timer = QTimer(self, interval=12)
        self._watch_timer.timeout.connect(self._add_watch_batch)
        self._review_generation = 0
        self._review_worker = None
        self.review = None
        self._start_index_build()

    firstChapterReady = Signal()
    reviewChanged = Signal(object)

    def _review_inputs(self):
        buffers = {ed.current_rel_path(): ed.plain_text() for ed in self.tabs_host.editors()
                   if ed.is_dirty() and ed.current_rel_path()}
        return (self._project_root, self._content_root, self._state_dir, buffers,
                self._change_detection_mode, self._trusted_baseline)

    def schedule_review(self, *_):
        if not self._closing and self._index is not None:
            self._review_generation += 1
            self._review_timer.start(240)

    def freeze_review(self):
        from doc_tool.application.content.document_review import capture_review
        self._vcs.invalidate_cache()
        result = capture_review(*self._review_inputs())
        self._update_review_comments(result)
        return result

    def _update_review_comments(self, result):
        store = getattr(self, "_review_store", None)
        if not self._writable or not store:
            return
        try:
            paths = {item.rel_path for item in store.comments() if item.rel_path}
            if not paths:
                return
            from doc_tool.application.review.comment_sync import compute_text_sha256
            from doc_tool.application.review.versioned_review import apply_content_change
            moves = {c.old: c.path for c in result.changes if c.kind == "章节移动"}
            hashes = {p: compute_text_sha256(result.texts[p])
                      for p in (paths | set(moves.values())) if p in result.texts}
            updated = apply_content_change(
                store, hashes, renamed=moves, texts=result.texts,
                deleted=[c.path for c in result.changes if not c.line])
            if any(updated.values()):
                if hasattr(self, "_review_panel"):
                    self._review_panel.reload()
                self.refresh_review_indicators()
        except (OSError, ValueError) as exc:
            if self._on_status:
                self._on_status(f"批注版本更新失败，请重试：{exc}")

    def _sync_watches(self, rel_paths):
        # 复用索引或评审已发现的章节。Windows 注册大量文件监听时会同步访问磁盘。
        paths = {self._content_root / rel for rel in rel_paths}
        watched = set(self._watch.files() + self._watch.directories())
        directories = {str(self._content_root)} | {str(p.parent) for p in paths}
        files = {str(p) for p in paths}
        stale = watched - directories - files
        if stale:
            self._watch.removePaths(list(stale))
        self._watch_pending = list(directories - watched) + list(files - watched)
        if self._watch_pending:
            self._watch_timer.start()
        else:
            self._watch_timer.stop()

    def _add_watch_batch(self):
        if self._watch_pending:
            self._watch.addPaths(self._watch_pending[:24])
            del self._watch_pending[:24]
        if not self._watch_pending:
            self._watch_timer.stop()

    @staticmethod
    def _capture_review(args, invalidate):
        from doc_tool.application.content.document_review import capture_review
        if invalidate is not None:
            invalidate()
        return capture_review(*args)

    def _start_review(self):
        from concurrent.futures import ThreadPoolExecutor
        if self._closing:
            return
        if self._review_poll.isActive():
            self._review_timer.start(160)
            return
        if self._review_worker is None:
            self._review_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='document-review')
        for editor in self.tabs_host.editors():
            editor.check_external_change()
        self._review_args = self._review_inputs()
        self._running_generation = self._review_generation
        # 首次比较可复用分支查询的状态，后续外部改动才需要重新检测。
        invalidate = self._vcs.invalidate_cache if self.review is not None else None
        self._future = self._review_worker.submit(self._capture_review, self._review_args, invalidate)
        self._review_poll.start()

    def _finish_review(self):
        if self._closing or not self._future.done():
            return
        self._review_poll.stop()
        if self._running_generation != self._review_generation or self._review_args != self._review_inputs():
            self.schedule_review()
            return
        try:
            self.review = self._future.result()
        except Exception:
            import logging
            logging.getLogger(__name__).exception('文档比较失败')
            from doc_tool.application.content.document_review import Review
            self.review = Review({}, '', error='检测失败')
        if self.review.texts or not self.review.error:
            self._sync_watches(self.review.texts)
        self._update_review_comments(self.review)
        self.reviewChanged.emit(self.review)

    # --- 索引构建 ---

    def _start_index_build(self) -> None:
        from doc_tool.ui.task_bridge import TaskSpec

        if self._runner.is_running:
            return
        if self._on_status is not None:
            self._on_status("正在构建内容索引…")
        if getattr(self, "_on_stage", None) is not None:
            self._on_stage("正在构建内容全文索引…")
        files = None
        if self._async_discovery:
            # 首轮基线完成前仅允许浏览，避免把刚保存的章节误作原文。
            self.set_writable(self._writable)
        else:
            try:
                files = self._index_service.discover_files()
            except OSError:
                pass  # 索引线程会重试并上报失败。
            if files:
                self._render_first_screen([rel for rel, _ in files[:self.FIRST_SCREEN_CHAPTERS]], len(files))
        # 空项目必须在用户添加首章前记录空基线。非空项目由索引线程完成逐章复制。
        if files == [] and not self._snapshot.has_baseline:
            self._snapshot.take(self._content_root, [])
            try:
                self._snapshot.save()
            except OSError:
                pass
        needs_branch = getattr(self._archived_session, "needs_branch_sync", False)
        self._runner.start(
            TaskSpec(
                name="content-index",
                target=build_content_context,
                kwargs={
                    "content_root": self._content_root,
                    "assets_root": self._assets_root,
                    "state_dir": self._state_dir,
                    "discovered_files": files,
                    "first_screen_limit": self.FIRST_SCREEN_CHAPTERS if self._async_discovery else 0,
                    "vcs_service": self._vcs if needs_branch or self._on_branch_changed is None else None,
                },
                timeout_seconds=120.0,
            ),
            on_event=self._on_index_event,
            on_done=self._on_index_done,
        )
        self._poll_timer.start()

    #: 首屏章节数：目录扫描阶段先渲染这么多，解析完成后替换为完整树。
    FIRST_SCREEN_CHAPTERS = 200

    def _render_first_screen(self, first: List[str], total: int) -> None:
        """章节首屏：目录扫描即可展示，用户不必等全文解析完成。"""
        self._tree.set_items(build_tree(first))
        self._first_screen_count = len(first)
        if self._on_status is not None:
            self._on_status(
                "已显示前 {0} 个章节（共 {1} 个），正在解析全文索引…".format(len(first), total)
            )

    def _on_index_event(self, event) -> None:
        """扫描中只显示已解析数量，解析完成后由索引结果给出完整统计。"""
        metrics = getattr(event, "metrics", None) or {}
        scanned = metrics.get("scanned")
        total = metrics.get("totalFiles")
        if metrics.get("firstChapters"):
            first = metrics["firstChapters"]
            self._render_first_screen(first, total)
            # 同一轮 poll 可能已收到索引终态，小项目直接走正常会话恢复。
            if hasattr(self, "reader") and self._archived_session is None:
                QTimer.singleShot(0, self, lambda: self._preview_first_chapter(first))
            return
        if scanned is None or total is None or self._on_status is None:
            return
        self._on_status("正在解析章节：{0}/{1}…".format(scanned, total))

    def _preview_first_chapter(self, first: List[str]) -> None:
        if self._closing or self._index is not None or not self._runner.is_running:
            return
        session = self._pending_session
        if self.tabs_host.current_editor() or session is None:
            return
        if session.open_tabs:
            # 多标签按原有顺序整体恢复，单标签可先展示上次阅读的章节。
            if len(session.open_tabs) != 1 or session.current_file not in first:
                return
            first = [session.current_file]
        self.reader.open_initial(first)
        if session.open_tabs:
            self.reader.transient = None
        if self.tabs_host.current_editor() is not None:
            self.firstChapterReady.emit()

    def shutdown(self) -> None:
        """项目切换/关闭时停止后台索引任务与轮询。

        旧工作区被 deleteLater 时若索引任务仍在运行，其迟到回调会重建
        控件并误把新项目标记为索引就绪；此方法停表、取消任务并置关闭
        标志，保证旧回调在新工作区就绪前不会生效。
        """
        self._closing = True
        self._watch_timer.stop()
        self._watch_pending.clear()
        paths = self._watch.files() + self._watch.directories()
        if paths:
            self._watch.removePaths(paths)
        self.tabs_host.shutdown()
        self._review_timer.stop()
        self._review_poll.stop()
        if self._review_worker:
            self._review_worker.shutdown(wait=False, cancel_futures=True)
        self._poll_timer.stop()
        if self._runner.is_running:
            self._runner.cancel()

    def _poll_index(self) -> None:
        if self._closing:
            return
        self._runner.poll()
        if not self._runner.is_running:
            self._poll_timer.stop()

    def _on_index_done(self, result) -> None:
        if self._closing:
            # 项目切换/关闭后迟到的旧索引回调：不得重建控件或标记新项目就绪。
            return
        if result is None:
            if self._on_status is not None:
                self._on_status("内容索引构建失败或已取消")
            # 索引构建失败或取消时，必须唤醒回调以结束加载遮罩，避免永久卡死在遮罩状态
            if self._on_index_ready is not None:
                self._on_index_ready()
            return
        self._index = result
        if self._async_discovery:
            self.set_writable(self._writable)
        self._sync_watches(result.files)
        self._index_capture_seq += 1
        self._index_capture_id = "index-{0}".format(self._index_capture_seq)
        try:
            self._snapshot.load()
        except Exception:
            pass
        if getattr(self, "_on_stage", None) is not None:
            self._on_stage("正在准备工作区视图…")

        if self._on_status is not None:
            self._on_status("已加载 {0} 章".format(len(self._index.files)))
        try:
            self._populate_panels()
        except Exception as exc:  # noqa: BLE001
            if self._on_status is not None:
                self._on_status("面板初始化失败：{0}".format(str(exc)[:120]))
        restored_archived = False
        archived = getattr(self, "_archived_session", None)
        try:
            self._archived_session = None
            if archived is not None and self._archived_session_has_content(archived):
                self._restore_archived_session(archived)
                restored_archived = True
            else:
                session = self._pending_session or self._session_store.load()
                if not session.empty:
                    self._restore_session_tabs(session)
            self._pending_session = None
        except Exception as exc:  # noqa: BLE001
            if self._on_status is not None:
                self._on_status("会话恢复失败：{0}".format(str(exc)[:120]))

        # 核心：索引就绪立即通知主窗口关闭加载遮罩并进入可交互状态
        if self._on_index_ready is not None:
            self._on_index_ready()

        # 草稿恢复提示（若有弹窗）通过 singleShot 异步唤起，绝不阻塞加载遮罩淡出；
        # 同窗热切换已原位恢复内存草稿时不再重复弹崩溃恢复确认。
        if not restored_archived:
            drafts = self._autosave.list_drafts()
            if drafts:
                QTimer.singleShot(0, self, lambda: self._prompt_restore_drafts(drafts) if not self._closing else None)

    def _populate_panels(self) -> None:
        assert self._index is not None
        self._tree.set_items(build_tree(self._index.all_files()))
        self._review_store = ReviewStore(self._state_dir)
        self.refresh_review_indicators()
        # 下一步建议依赖检查状态。阅读模式的目录徽标由后台评审提供，打开侧栏再取工作树明细。
        self._ensure_panel("问题与检查")
        self._create_changes_panel()
        if not hasattr(self, "reader"):
            self._apply_status_map()
            self._ensure_panel("图片")
        elif self.changes_host.isVisible():
            self._refresh_changes_panel()
        for name, page in self._placeholder_tabs.items():
            if page.isVisible():
                self._ensure_panel(name)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show and not self._closing:
            if obj is self.changes_host and not self._changes_loaded:
                # 视图菜单直接拉起侧栏时也需初始化，顶栏已触发的刷新不重复执行。
                QTimer.singleShot(0, self, self._load_visible_changes)
            for name, page in self._placeholder_tabs.items():
                if obj is page:
                    self._ensure_panel(name)
                    break
        return super().eventFilter(obj, event)

    def _load_visible_changes(self) -> None:
        if not self._closing and not self._changes_loaded and self.changes_host.isVisible():
            self._refresh_changes_panel()

    def _ensure_panel(self, name: str) -> None:
        page = self._placeholder_tabs.get(name)
        if self._index is None or page is None or page.layout() is not None:
            return
        try:
            panel = self._panel_factories[name]()
        except Exception as exc:  # noqa: BLE001 - 其他面板仍然可用，再次打开可重试
            if self._on_status:
                self._on_status(f"{name}加载失败，重新打开可重试：{str(exc)[:120]}")
            return
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(panel)

    def _create_search_panel(self):
        from doc_tool.application.content.search import SearchService
        from doc_tool.application.content.replace import ReplaceService
        from doc_tool.ui.content.search_panel import SearchPanel
        from doc_tool.ui.content.replace_panel import ReplacePanel

        search = SearchPanel(
            SearchService(self._index),
            on_open=self._open_and_locate,
            # 通用单项目不展示类型筛选；仅旧版多类型布局保留兼容过滤（任务 6.2）。
            show_type_filter=len(self._index.document_types) > 1,
            # V3.6 36-D：后台搜索结果标注当前项目与本轮索引捕获身份。
            context_provider=self._search_context,
        )
        self._search_panel = search
        replace = ReplacePanel(
            ReplaceService(self._index),
            self._writer,
            on_applied=self._after_write,
            writable=self._writable,
            # 通用单项目不展示类型筛选；仅旧版多类型布局保留兼容过滤（任务 6.3）。
            show_type_filter=len(self._index.document_types) > 1,
            # MAIN-B 2.1：当前章/所选章范围 + 未保存缓冲。
            scope_provider=self._replace_scope,
            live_text_provider=self._live_buffer_text,
            buffer_applier=self._apply_buffer_text,
        )
        self._replace_panel = replace
        self._search_replace_panel = _DualModePanel("全文搜索", search, "批量替换", replace, self)
        return self._search_replace_panel

    def _create_refactor_panel(self):
        from doc_tool.application.content.refactor import RefactorService
        from doc_tool.ui.content.refactor_panel import RefactorPanel

        refactor = RefactorPanel(
            RefactorService(self._index),
            self._writer,
            on_applied=self._after_write,
            on_renamed=self._on_file_renamed,
            on_confirm_dirty=self._confirm_rename_dirty,
            writable=self._writable,
        )
        refactor.set_files(self._index.all_files())
        # V3.0.6：低频重构面板移出底部常驻 Tab，改为按需对话框打开
        self._refactor_panel = refactor
        refactor.hide()

    def _create_quality_panel(self):
        lint = LintPanel(
            ContentLinter(
                self._index,
                QualityRulesConfig(
                    self._state_dir,
                    next(iter(self._index.document_types), "general"),
                ),
            ),
            self._term_store,
            on_open=self._open_and_locate,
            on_issues=self._on_lint_issues,
            writable=self._writable,
            writer=self._writer,
            on_applied=self._after_write,
            # MAIN-D 4.1/4.2：检查范围 + 未保存缓冲 + 差异确认 + 撤销。
            scope_provider=self._replace_scope,
            live_text_provider=self._live_buffer_text,
            scoped_linter_provider=self._scoped_linter,
            buffer_applier=self._apply_buffer_text,
        )
        self._lint_panel = lint
        issues = IssuesPanel(
            on_open=self.open_file,
            on_status=self._on_status,
            # 通用单项目 documentType 固定为 general，不作为主要筛选维度（任务 6.3）。
            show_document_type=len(self._index.document_types) > 1,
        )
        self._issues_panel = issues
        self._quality_panel = _DualModePanel("格式检查", lint, "问题列表", issues, self)
        self._render_issues()
        return self._quality_panel

    def _create_image_panel(self):
        from doc_tool.ui.content.image_assets_panel import ImageAssetsPanel

        images = ImageAssetsPanel(
            self._index,
            assets_root=self._assets_root,
            writer=self._writer,
            on_changed=self._after_write,
            on_open=self._open_and_locate,
            writable=self._writable,
            is_dirty=self._editor_is_dirty,
            # MAIN2-D 4.1/4.2：清单/缺失/未用扫描叠加活缓冲的当前引用；单项
            # 修复在已打开章节写编辑缓冲（可一次撤销），未打开章节走原写入服务。
            buffer_texts=self._asset_buffer_texts,
            live_text_provider=self._live_buffer_text,
            buffer_applier=self._apply_buffer_text,
        )
        self._image_assets_panel = images
        return images

    def _create_changes_panel(self):
        changes = ChangesPanel(
            snapshot=self._snapshot,
            writer=self._writer,
            content_root=self._content_root,
            on_restored=self._after_restore,
            writable=self._writable,
            rollback_all=self._rollback_all_changes,
            rollback_single=self._rollback_single_change,
            on_open_file=self.open_file,
            on_commit=self._commit_all_changes,
            on_commit_files=self._commit_selected_changes,
            on_pull=self._pull_changes_safe,
            on_push=self._push_changes,
            on_stash=self.stash_changes,
            on_pop_stash=self.pop_stash,
            on_export_review=self._on_export_review_clicked,
            on_detection_mode_changed=self.set_change_detection_mode,
            initial_detection_mode=self._change_detection_mode,
            on_set_baseline=self.set_current_as_baseline,
            on_refresh=self.refresh_changes,
            sidebar_mode=True,
            on_open_diff=self._open_diff_for_entry,
            on_save_draft=self._save_draft_rel,
            on_save_all_drafts=self._save_all_drafts,
            on_inspect_sync=self._inspect_sync_state,
            on_fetch_remote=self.fetch_branches,
            on_open_trash=self.open_trash,
            parent=self.changes_host,
        )
        while self._changes_host_layout.count():
            old_it = self._changes_host_layout.takeAt(0)
            if old_it.widget() is not None:
                old_it.widget().deleteLater()
        self._changes_host_layout.addWidget(changes)
        self._changes_panel = changes
        changes.set_dark(self.tabs_host._dark)

    def _create_review_panel(self):
        from doc_tool.ui.content.review_panel import ReviewPanel

        project_paths = (
            ProjectPaths(self._project_root)
            if hasattr(self, "_project_root") and self._project_root
            else None
        )
        review = ReviewPanel(
            store=self._review_store,
            content_root=self._content_root,
            snapshot=self._snapshot,
            index=self._index,
            project_paths=project_paths,
            on_open_file=self.open_file,
            on_lan_review=self._on_lan_review,
            on_comments_changed=self.refresh_review_indicators,
            writable=self._writable,
            parent=self,
        )
        self._review_panel = review
        return review

    # --- 打开文件 ---

    def open_file(self, rel_path: str, line_no: Optional[int] = None, *, source: str = "") -> None:
        """打开文件到编辑器并定位到行；文件不在索引中则尝试直接读取。

        ``source`` 说明导航来源（章节树/搜索/问题/资料…），供位置历史展示；
        打开失败不产生历史记录。
        """
        if hasattr(self, 'reader') and source not in ('初始阅读', '改动定位'):
            self.reader.navigated = True
        path = self._writer.resolve(rel_path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            if self._on_status is not None:
                self._on_status("无法读取文件：{0}".format(rel_path))
            return
        reader = getattr(self, "reader", None)
        reading = reader and reader.reading and source in ("初始阅读", "改动定位", "章节树")
        if reader and not reading and reader.transient == rel_path:
            reader.transient = None
        transient = reader.transient if reading else None
        was_current = self.tabs_host.current_rel_path() == rel_path
        opened = self.tabs_host.open_file(rel_path, text, line_no=line_no)
        if reading and transient != rel_path:
            reader.transient = rel_path if opened else None
            # 阅读只复用一个临时位置，保留编辑过的标签、撤销历史和草稿。
            previous = self.tabs_host.editor_for(transient) if transient else None
            if previous and not previous.is_dirty() and not previous._editor.document().isUndoAvailable():
                self.tabs_host.close_file(transient)
        # 先记录当前文件再定位树节点，避免树选中的延迟事件递归打开同一文件
        self._tree.set_current(rel_path)
        # MAIN2-C 3.3：导航打开是单章动作，清掉残留多选，避免批量操作误带上一章。
        self._tree.clear_selection()
        self._tree.select_file(rel_path)
        if self._on_navigate is not None:
            self._on_navigate(rel_path, line_no, source or "导航")
        # 新标签或切换标签已由 currentChanged 通知主窗口。
        if was_current and self._on_open_file is not None:
            self._on_open_file(rel_path)

    def _on_tree_open(self, rel_path: str) -> None:
        if hasattr(self, 'reader') and self.review and self.reader.reading:
            for i, change in enumerate(self.review.changes):
                if change.path == rel_path:
                    self.reader.go(i)
                    return
        self.open_file(rel_path, source="章节树")

    def _open_and_locate(self, rel_path: str, line_no: int) -> None:
        self.open_file(rel_path, line_no, source="搜索结果")

    def locate_from_issue(self, rel_path: str, line_no: Optional[int] = None) -> bool:
        """问题/检查定位到章节（走同一导航历史）。"""
        if not rel_path:
            return False
        self.open_file(rel_path, line_no, source="问题定位")
        return True

    def locate_from_evidence(self, rel_path: str, line_no: Optional[int] = None) -> bool:
        """资料/来源定位到章节（走同一导航历史）。"""
        if not rel_path:
            return False
        self.open_file(rel_path, line_no, source="资料定位")
        return True

    def set_dark(self, dark: bool) -> None:
        """暗黑模式状态变更通知：广播给各子面板。"""
        if hasattr(self, "tabs_host") and self.tabs_host is not None:
            self.tabs_host.set_dark(dark)
        changes = getattr(self, "_changes_panel", None)
        if changes is not None and hasattr(changes, "set_dark"):
            changes.set_dark(dark)

    # --- 菜单联动（面板选择） ---

    def focus_search(self) -> None:
        self._select_panel("搜索")
        panel = getattr(self, "_search_panel", None)
        if panel is not None:
            panel.focus_query()

    def current_location(self):
        """当前编辑器位置（相对路径/光标/滚动 + 来源页面状态）；无编辑器返回 None。"""
        editor = self.tabs_host.current_editor()
        rel_path = self.tabs_host.current_rel_path()
        if editor is None or not rel_path:
            return None
        from doc_tool.ui.navigation_history import NavLocation

        cursor = editor.cursor_position() if hasattr(editor, "cursor_position") else 0
        return NavLocation(
            rel_path=rel_path,
            cursor=int(cursor),
            scroll=int(editor.scroll_position()),
            panel=self.active_panel_name(),
            view=self.view_state(),
        )

    def active_panel_name(self) -> str:
        """当前前台工具面板名（问题/搜索/替换…）；无面板时返回空串。"""
        try:
            return str(self._panels.tabText(self._panels.currentIndex()))
        except Exception:  # noqa: BLE001 - 面板未就绪时按无面板
            return ""

    def view_state(self) -> dict:
        """采集当前前台面板的可还原状态（37-B 2.1）。

        问题面板给筛选与选中行；编辑器面板给章节树选中文件。采集失败一律
        返回空状态，绝不让「返回」因为状态采集出错而失败。
        """
        state: dict = {}
        try:
            if self.active_panel_name() == "问题":
                panel = getattr(self, "_issues_panel", None)
                if panel is not None and hasattr(panel, "view_state"):
                    state = dict(panel.view_state())
        except Exception:  # noqa: BLE001 - 采集失败按无状态
            state = {}
        return state

    def restore_location(self, location) -> bool:
        """还原一个历史位置：复用已打开的 EditorPanel，不加载旧正文。"""
        if location is None or not getattr(location, "rel_path", ""):
            return False
        editor = self.tabs_host.editor_for(location.rel_path)
        if editor is None:
            return False
        self.tabs_host.activate(location.rel_path)
        if hasattr(editor, "set_cursor_position"):
            editor.set_cursor_position(location.cursor)
        editor.set_scroll_position(location.scroll)
        self._tree.set_current(location.rel_path)
        self._tree.select_file(location.rel_path)
        if self._on_open_file is not None:
            self._on_open_file(location.rel_path)
        # 37-B 2.1：回到原来的工具面板并恢复其筛选/选中行（坏值退回默认）。
        panel = str(getattr(location, "panel", "") or "")
        if panel:
            self._select_panel(panel)
            if panel == "问题":
                issues = getattr(self, "_issues_panel", None)
                if issues is not None and hasattr(issues, "restore_view_state"):
                    try:
                        issues.restore_view_state(dict(getattr(location, "view", {}) or {}))
                    except Exception:  # noqa: BLE001 - 恢复失败不阻断返回正文位置
                        pass
        return True

    def focus_in_editor_find(self) -> None:
        """编辑器聚焦时的 Ctrl+F：聚焦当前文件的文件内查找条。"""
        editor = self.tabs_host.current_editor()
        if editor is not None:
            editor.focus_find()

    def show_replace(self) -> None:
        self._select_panel("替换")

    def show_refactor(self, target: Optional[str] = None) -> None:
        self._select_panel("重命名/重编号")
        panel = getattr(self, "_refactor_panel", None)
        if panel is not None and target:
            panel.set_target(target)

    def show_issues(self) -> None:
        """把「问题」面板推到前台（任务失败后由主窗口调用）。"""
        self._select_panel("问题")

    def show_review(self) -> None:
        """把「评审」面板推到前台。"""
        self._select_panel("评审")

    def _on_export_review_clicked(self) -> None:
        """改动面板点击「导出评审稿」时唤起评审稿向导。"""
        self.show_review()
        panel = getattr(self, "_review_panel", None)
        if panel is not None:
            panel._on_export_draft()

    def run_lint(self) -> bool:
        self._select_panel("格式检查")
        panel = getattr(self, "_lint_panel", None)
        if panel is None:
            if self._on_status is not None:
                self._on_status("内容索引尚未就绪，本次检查未执行；稍后可按 F5 重试。")
            return False
        return bool(panel.run_check())

    def _on_lint_issues(self, issues) -> None:
        document_type = ""
        if self._index is not None and len(self._index.document_types) == 1:
            document_type = next(iter(self._index.document_types))
        panel = getattr(self, "_issues_panel", None)
        # 上一轮完整结果作为基线，供「新增/消失/保留」比较（首次检查无基线为未知）。
        previous = None
        if self._lint_issues or self._pipeline_issues or self._validation_issues:
            previous = list(
                self._pipeline_issues + self._validation_issues + self._lint_issues
            )
        self._lint_issues = issues_from_lint(issues, document_type)
        self._render_issues()
        if panel is not None:
            panel.set_baseline_issues(previous)
            panel.set_check_context(
                scope_text=(getattr(getattr(self, "_lint_panel", None), "_scope_note", "未知范围") +
                            ("（含未保存正文）" if getattr(getattr(self, "_lint_panel", None), "_text_overrides", {}) else "（已保存正文）")),
                checked_at=getattr(getattr(self, "_lint_panel", None), "_checked_at", ""),
                staleness=("fresh" if getattr(self, "_lint_panel", None) is not None and
                           self._lint_panel.quality_facts().state in ("clean", "issues") else "unknown"),
            )
        changed = getattr(self, "on_quality_changed", None)
        if callable(changed):
            changed()

    def refresh_issues(
        self,
        *,
        pipeline_events=None,
        document_type: str = "",
        validation_report: Optional[Path] = None,
    ) -> None:
        """任务终态刷新管线/校验来源；lint 集合保持并入。"""
        if pipeline_events is not None:
            self._pipeline_issues = issues_from_pipeline(
                pipeline_events, document_type or "general"
            )
        if validation_report is not None:
            self._validation_issues = issues_from_validation_report(
                validation_report, document_type or "general"
            )
        self._render_issues()

    def _render_issues(self) -> None:
        panel = getattr(self, "_issues_panel", None)
        if panel is not None:
            panel.set_issues(
                self._pipeline_issues + self._validation_issues + self._lint_issues
            )

    def open_current_external(self) -> None:
        editor = self.tabs_host.current_editor()
        if editor is not None:
            editor.open_external()

    def current_file(self) -> Optional[str]:
        return self.tabs_host.current_rel_path()

    def current_editor(self):
        """返回当前激活的编辑器实例（供主窗口及命令面板调用）。"""
        return self.tabs_host.current_editor()

    def open_refactor_dialog(self) -> None:
        """V3.0.6：按需以对话框展示重命名/重编号重构面板。"""
        if self._index is None:
            return
        if not hasattr(self, "_refactor_panel"):
            self._create_refactor_panel()
        panel = self._refactor_panel
        from PySide6.QtWidgets import QDialog, QVBoxLayout
        dlg = getattr(self, "_refactor_dialog", None)
        if dlg is None:
            dlg = QDialog(self)
            dlg.setWindowTitle("重命名 / 重编号")
            dlg.resize(680, 460)
            lay = QVBoxLayout(dlg)
            lay.setContentsMargins(8, 8, 8, 8)
            panel.setParent(dlg)
            panel.show()
            lay.addWidget(panel)
            self._refactor_dialog = dlg
        dlg.show()
        dlg.raise_()

    def _select_panel(self, name: str) -> None:
        if name == "重命名/重编号":
            self.open_refactor_dialog()
            return
        if name in ("搜索", "替换"):
            target_tab = "搜索与替换"
        elif name in ("检查", "格式检查", "问题"):
            target_tab = "问题与检查"
        else:
            target_tab = name
        self._ensure_panel(target_tab)
        if name in ("搜索", "替换"):
            dual = getattr(self, "_search_replace_panel", None)
            if dual is not None:
                dual.show_mode(0 if name == "搜索" else 1)
        elif name in ("检查", "格式检查", "问题"):
            dual = getattr(self, "_quality_panel", None)
            if dual is not None:
                dual.show_mode(0 if name in ("检查", "格式检查") else 1)
        for index in range(self._panels.count()):
            tab_name = self._panels.tabText(index)
            if tab_name == target_tab or tab_name == name:
                self._panels.setCurrentIndex(index)
                return

    def show_changes(self) -> None:
        """刷新并聚焦左侧改动清单。"""
        self._refresh_changes_panel()
        panel = getattr(self, "_changes_panel", None)
        if panel is not None and hasattr(panel, "_tree"):
            panel._tree.setFocus()

    def trigger_commit(self) -> None:
        """聚焦改动面板并弹出提交对话框。"""
        self.show_changes()
        panel = getattr(self, "_changes_panel", None)
        if panel is not None:
            panel.trigger_commit()

    # --- 写后联动 ---

    def _ensure_snapshot_baseline(self) -> None:
        """确保快照基线存在（在无基线时安全兜底，避免将现有所有文件误判为 added）。"""
        if not self._snapshot.has_baseline:
            try:
                self._snapshot.load()
            except Exception:
                pass
            if not self._snapshot.has_baseline:
                files = (
                    self._index.all_files()
                    if self._index is not None
                    else [rel for rel, _ in self._index_service.discover_files()]
                )
                try:
                    self._snapshot.take(self._content_root, files)
                    self._snapshot.save()
                except Exception:
                    pass

    def _status_map(self) -> Dict[str, str]:
        """Git > SVN > 本地快照 → 徽标状态（需索引已就绪）。

        Git/SVN 报告由窗口级检测器按 project_root 过滤后映射到内容路径；
        本地兜底沿用快照 diff。两种来源都会叠加改动清单 rename 语义，
        保证改动面板的恢复能力与展示一致。
        """
        self._writer.manifest.load()
        report = self._vcs.detect()
        is_vcs = report.source in ("git", "svn")
        self._vcs_managed = is_vcs
        self._writer.set_backup_enabled(not self._vcs_managed)
        self._ensure_snapshot_baseline()

        if self._change_detection_mode == "local":
            status = self._snapshot.diff(
                self._content_root, self._index.all_files()
            )
            self._change_source = "local"
            self._change_source_note = "本地记录模式"
        elif is_vcs:
            status = self._vcs.status_map(
                report, self._index.all_files()
            )
            self._change_source = report.source
            self._change_source_note = ""
        else:
            status = self._snapshot.diff(
                self._content_root, self._index.all_files()
            )
            self._change_source = "local"
            self._change_source_note = report.error or ""
        status = overlay_rename_status(status, self._writer.manifest.entries)
        # 资源不属于 content 快照，但软删除仍需出现在改动面板，供单项恢复。
        for entry in self._writer.manifest.entries:
            if entry.operation == OP_DELETE and entry.rel_path.startswith("assets/"):
                status[entry.rel_path] = "deleted"
        return status

    def set_change_detection_mode(self, mode: str) -> None:
        """设置改动检测模式：'local'（本地记录改动点）或 'vcs'（按 Git/版本控制）。"""
        if mode not in ("local", "vcs"):
            mode = "local"
        self._change_detection_mode = mode
        self.schedule_review()
        try:
            (self._state_dir / "change_mode.txt").write_text(mode, encoding="utf-8")
        except Exception:
            pass
        panel = getattr(self, "_changes_panel", None)
        if panel is not None:
            panel.set_detection_mode(mode)
        self._apply_status_map()
        self._refresh_changes_panel()

    def set_current_as_baseline(self) -> None:
        """将当前工作区所有文件更新为 ContentSnapshot 的新基线，清空本地记录改动点。"""
        if self._index is None:
            return
        self._snapshot.take(
            self._content_root,
            [rel for rel, _ in self._index_service.discover_files()],
        )
        self._snapshot.save()
        self._trusted_baseline = True
        self.schedule_review()
        self._writer.manifest.clear()
        self._apply_status_map()
        self._refresh_changes_panel()
        if self._on_status is not None:
            self._on_status("已将当前状态设为新基线")

    def _apply_status_map(self) -> None:
        """从内容快照对比当前真实变动并应用到章节树徽标与改动面板。"""
        if self._index is None:
            return
        status = self._status_map()
        self._tree.set_status_map(status)
        self._refresh_changes_panel(status)
        if self._on_branch_changed is not None and self._change_source == "git":
            try:
                self._on_branch_changed(self.current_branch_name())
            except Exception:
                pass

    def refresh_changes(self) -> None:
        """手动刷新改动面板与章节变动徽标。

        使 VCS 缓存失效、重载改动清单、重扫内容索引以感知外部文件增删改、
        重新比对状态并推送到改动面板与章节树。
        """
        self._vcs.invalidate_cache()
        self.schedule_review()
        self._invalidate_sync_state_cache()
        if self._index is not None:
            try:
                self._index_service.refresh(self._index)
                items = build_tree(self._index.all_files())
                self._tree.set_items(items)
            except Exception:
                pass
        self._apply_status_map()
        if self._on_status is not None:
            self._on_status("已刷新改动列表")

    # --- 改动面板 ---

    def _change_items(
        self, status: Dict[str, str], source: Optional[str] = None
    ) -> List[ChangeItem]:
        """快照状态 + 改动清单 rename/delete 映射 → 改动项列表。"""
        entries = self._writer.manifest.entries
        rename_map = {
            e.rel_path: e.original_path
            for e in entries
            if e.operation == OP_RENAME and e.original_path
        }
        trash_map = {
            e.rel_path: e.trash_path
            for e in entries
            if e.operation == OP_DELETE and e.trash_path
        }
        src = source or self._change_source
        non_restorable = (
            ["project.yml"] if src in ("git", "svn") else []
        )
        return build_change_items(
            status,
            rename_map=rename_map,
            trash_map=trash_map,
            non_restorable=non_restorable,
        )

    def change_source(self) -> str:
        """当前变更检测来源（git/svn/local），供面板标注。"""
        return self._change_source

    def changed_chapters(self):
        """章节级变更列表（Git/SVN 来源），为后续影响分析预留接口。

        本地兜底（无版本控制）返回空列表——本地快照语义与版本控制变化
        不同，章节级变化仍由改动面板/树徽标表达。
        """
        if self._index is None:
            return []
        report = self._vcs.detect()
        if report.source not in ("git", "svn"):
            return []
        return self._vcs.chapters(report, self._index.all_files())

    def _rollback_all_changes(self) -> List[str]:
        """改动面板「回滚全部」：VCS 模式用版本控制恢复，否则本地清单回滚。

        VCS 模式下（git/svn）不再依赖 .bak：恢复被跟踪文件到 HEAD/BASE，
        仅删除本会话由工具创建（清单 OP_CREATE）的未跟踪文件，其它未跟踪
        文件保留并提示，避免误删用户手动新建的内容。
        """
        report = self._vcs.detect()
        if report.source not in ("git", "svn"):
            return self._writer.rollback()
        panel = getattr(self, "_changes_panel", None)
        if panel is not None and panel.detection_mode() == "local":
            return self._writer.rollback()
        # 未跟踪文件不在此处删除：由下方按改动清单判定（只删本会话创建的）。
        failures = rollback_all(report, delete_untracked=False)
        notices: List[str] = []
        # 未跟踪新增文件：仅删除本会话工具创建的（清单 OP_CREATE），
        # 其它保留并提示（notices，不算失败），避免误删用户手动新建的文件。
        self._writer.manifest.load()
        created_abs = set()
        for entry in self._writer.manifest.entries:
            if entry.operation != OP_CREATE:
                continue
            try:
                created_abs.add(str(self._writer.resolve(entry.rel_path).resolve()))
            except Exception:  # noqa: BLE001
                continue
        for item in report.files:
            if not item.untracked:
                continue
            if item.abs_path and str(Path(item.abs_path).resolve()) in created_abs:
                try:
                    Path(item.abs_path).unlink(missing_ok=True)
                except OSError as exc:
                    failures.append("{0}：{1}".format(item.path, exc))
            else:
                notices.append(
                    "未跟踪文件（非本会话创建）已保留：{0}".format(item.path)
                )
        self._vcs.invalidate_cache()
        if not failures:
            # 版本控制已整体恢复：清空会话改动清单，避免陈旧条目影响徽标/面板。
            try:
                self._writer.manifest.load()
                self._writer.manifest.clear()
            except OSError:
                pass
        return failures + notices

    def _commit_all_changes(self, message: str) -> List[str]:
        """改动面板「提交改动」：VCS 模式提交项目内全部未提交改动。

        提交成功后清空会话改动清单（条目已入库，避免陈旧条目影响徽标/面板），
        并失效仓库缓存，使刷新立即反映提交后的干净状态。git > svn。
        """
        report = self._vcs.detect()
        if report.source not in ("git", "svn"):
            return ["当前项目不在版本控制内，无法提交"]
        failures = commit_all(report, message)
        if not failures:
            try:
                self._writer.manifest.load()
                self._writer.manifest.clear()
            except OSError:
                pass
        self._vcs.invalidate_cache()
        return failures

    def _commit_selected_changes(
        self, files: Sequence[str], message: str, scope: str = "current"
    ) -> List[str]:
        """改动面板提交勾选的文件改动（支持当前文档与整个工作树范围）。"""
        report = self._vcs.detect_worktree() if scope == "worktree" else self._vcs.detect()
        if report.source not in ("git", "svn"):
            return ["当前项目不在版本控制内，无法提交"]
        failures = commit_files(report, files, message)
        if not failures:
            try:
                self._writer.manifest.load()
                for f in files:
                    self._writer.manifest.drop(OP_CREATE, f)
                    self._writer.manifest.drop(OP_EDIT, f)
                    self._writer.manifest.drop(OP_DELETE, f)
                    self._writer.manifest.drop(OP_RENAME, f)
            except OSError:
                pass
        self._vcs.invalidate_cache()
        return failures

    def _push_changes(self) -> PushResult:
        """改动面板「推送代码」：执行 git push。"""
        report = self._vcs.detect()
        if report.source != "git":
            return PushResult(ok=False, error="当前项目不在 Git 版本控制内，无法推送")
        result = self._vcs.push()
        self._vcs.invalidate_cache()
        self._invalidate_sync_state_cache()
        return result

    def get_cached_branches(self) -> Tuple[List[GitBranch], bool]:
        """获取当前有效缓存的分支列表（若有且在 TTL 内）。"""
        return self._vcs.get_cached_branches()

    def list_branches(self, timeout: Optional[float] = None) -> Tuple[List[GitBranch], Optional[str]]:
        """获取当前仓库的分支列表。"""
        return self._vcs.branches(timeout=timeout)

    def current_branch_name(self) -> str:
        """获取当前检出分支的名称。"""
        branches, _ = self.list_branches()
        for b in branches:
            if b.is_current:
                return b.name
        return ""

    def switch_branch(
        self,
        branch_name: str,
        *,
        create: bool = False,
        base_branch: Optional[str] = None,
        force: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """切换 Git 分支并在成功后重载所有打开文件、重刷章节树与索引。"""
        ok, err = self._vcs.switch_branch(
            branch_name, create=create, base_branch=base_branch, force=force
        )
        if not ok:
            return False, err

        self._invalidate_sync_state_cache()
        # 重载所有已打开的文件标签页
        if hasattr(self, "tabs_host"):
            for rel in self.tabs_host.open_rel_paths():
                self.tabs_host.reload_file(rel)

        # 重建索引与树并刷新改动面板
        self._rebuild_index()
        self._refresh_changes_panel()

        if self._on_branch_changed is not None:
            self._on_branch_changed(branch_name)

        if self._on_status is not None:
            self._on_status(f"已切换至分支: {branch_name}")

        return True, None

    def fetch_branches(self, remote: str = "") -> Tuple[bool, Optional[str]]:
        """从远端拉取最新分支信息 (git fetch --prune)。"""
        result = self._vcs.fetch_remotes(remote=remote)
        # fetch 会改变 ahead/behind，侧栏同步状态缓存必须失效。
        self._invalidate_sync_state_cache()
        return result

    def delete_branch(self, branch_name: str, force: bool = False) -> Tuple[bool, Optional[str]]:
        """删除本地分支。"""
        return self._vcs.delete_branch(branch_name, force=force)

    def rename_branch(self, old_name: str, new_name: str) -> Tuple[bool, Optional[str]]:
        """重命名本地分支。"""
        ok, err = self._vcs.rename_branch(old_name, new_name)
        if ok:
            self._invalidate_sync_state_cache()
            if self._on_branch_changed is not None:
                self._on_branch_changed(new_name)
        return ok, err

    def stash_changes(
        self, message: str = "", *, include_untracked: bool = False
    ) -> Tuple[bool, Optional[str]]:
        """暂存工作区未提交改动并刷新。"""
        ok, err = self._vcs.stash(message, include_untracked=include_untracked)
        if ok:
            self._after_restore()
            self._refresh_changes_panel()
        return ok, err

    def pop_stash(self) -> Tuple[bool, Optional[str]]:
        """弹出恢复暂存改动并刷新。"""
        ok, err = self._vcs.pop_stash()
        if ok or (err and ("conflict" in err.lower() or "unmerged" in err.lower())):
            self._after_restore()
            self._refresh_changes_panel()
        return ok, err

    def _pull_changes(self) -> PullResult:
        """改动面板「拉取更新」（git pull / svn update）附带统计的结果。

        成功后摘要列更新 N 个文件 / 已是最新版本；存在未合并冲突时附带
        冲突文件清单；失败时带命令错误文本。缓存失效在完成时触发，刷新
        由面板 ``on_restored`` 或主窗口回调触发（必须在主线程执行）。
        """
        report = self._vcs.detect()
        if report.source not in ("git", "svn"):
            return PullResult(
                ok=False, summary="", error="当前项目未在版本控制内，无法拉取"
            )
        result = pull_changes(report)
        self._vcs.invalidate_cache()
        self._invalidate_sync_state_cache()
        return result

    def _pull_changes_safe(self) -> PullResult:
        """侧栏安全拉取：Git 模式使用 --ff-only 避免静默合并分歧或破坏工作区。"""
        report = self._vcs.detect()
        if report.source not in ("git", "svn"):
            return PullResult(
                ok=False, summary="", error="当前项目未在版本控制内，无法拉取"
            )
        result = pull_changes(report, ff_only=(report.source == "git"))
        self._vcs.invalidate_cache()
        self._invalidate_sync_state_cache()
        return result

    def _draft_count_for_sync(self) -> int:
        if self._on_worktree_drafts_count is not None:
            try:
                return max(0, int(self._on_worktree_drafts_count()))
            except Exception:
                pass
        return sum(1 for ed in self.tabs_host.editors() if ed.is_dirty())

    def _inspect_sync_state(self) -> Optional[GitSyncState]:
        """实时检查 Git 同步状态（拉取/推送预检必须走这里）。"""
        return self._vcs.inspect_sync_state(drafts_count=self._draft_count_for_sync())

    def _invalidate_sync_state_cache(self) -> None:
        self._sync_state_cache = None

    def _inspect_sync_state_cached(self) -> Optional[GitSyncState]:
        """侧栏刷新用的同步状态（短 TTL 去抖，避免每次保存都起多个 git 进程）。"""
        worktree_key = (
            str(self.git_worktree_root.resolve())
            if self.git_worktree_root is not None
            else str(self._project_root)
        )
        now = time.monotonic()
        cached = self._sync_state_cache
        if cached is not None:
            cached_at, cached_key, cached_state = cached
            if (
                cached_key == worktree_key
                and now - cached_at <= _SYNC_STATE_CACHE_TTL
            ):
                return cached_state
        state = self._inspect_sync_state()
        self._sync_state_cache = (now, worktree_key, state)
        return state

    def _build_draft_sidebar_entries(self):
        from doc_tool.ui.content.changes_panel import SidebarChangeEntry

        entries = []
        for ed in self.tabs_host.editors():
            if not ed.is_dirty():
                continue
            rel = ed.current_rel_path()
            if not rel:
                continue
            abs_p = self._writer.resolve(rel)
            repo_rel = rel
            if self.git_worktree_root is not None:
                try:
                    repo_rel = abs_p.resolve().relative_to(self.git_worktree_root.resolve()).as_posix()
                except ValueError:
                    repo_rel = rel
            entries.append(
                SidebarChangeEntry(
                    key=f"draft:{rel}",
                    group="draft",
                    display_path=rel,
                    rel_path=rel,
                    repo_rel_path=repo_rel,
                    status="draft",
                    abs_path=str(abs_p),
                    checkable=False,
                )
            )
        return entries

    def _on_editor_dirty_changed(self, _rel_path: str, _dirty: bool) -> None:
        self.schedule_review()
        if hasattr(self, "reader") and not self.changes_host.isVisible():
            self._changes_loaded = False
            return
        panel = getattr(self, "_changes_panel", None)
        if panel is not None and hasattr(panel, "set_draft_entries"):
            panel.set_draft_entries(self._build_draft_sidebar_entries())

    def _save_draft_rel(self, rel_path: str) -> None:
        for ed in self.tabs_host.editors():
            if ed.current_rel_path() == rel_path and ed.is_dirty():
                ed.save()
                break

    def _save_all_drafts(self) -> None:
        self.tabs_host.save_all()
        self._refresh_changes_panel()

    def _read_git_head_text(self, repo_rel_path: str) -> Optional[str]:
        """读取 HEAD 中的文本内容。

        返回 ``None`` 表示内容无法安全按文本展示（二进制/非 UTF-8），调用方
        应显示占位而不是把文件当成「整篇删除」；返回 ``""`` 仅表示读取失败
        或文件确为空文本，调用方仍可回退本地快照基线。
        """
        if self.git_worktree_root is None or not repo_rel_path:
            return ""
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "show", f"HEAD:{repo_rel_path.replace(chr(92), '/')}"],
                cwd=str(self.git_worktree_root),
                capture_output=True,
                timeout=2.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                raw = proc.stdout or b""
                if b"\x00" in raw:
                    return None
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    return None
                # 与文本模式读取工作树文件一致：统一换行符后再比较。
                return text.replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            pass
        return ""

    def _open_diff_for_entry(self, entry) -> None:
        """单击侧栏改动项：在中央 TabsHost 打开只读差异对比标签页。"""
        _TEXT_EXTS = (".md", ".markdown", ".yml", ".yaml", ".txt", ".json", ".csv", ".xml", ".html", ".css", ".js", ".py")
        if entry.group == "draft":
            disk_path = self._writer.resolve(entry.rel_path)
            try:
                old_text = disk_path.read_text(encoding="utf-8") if disk_path.is_file() else ""
            except (OSError, UnicodeError):
                old_text = ""
            new_text = ""
            for ed in self.tabs_host.editors():
                if ed.current_rel_path() == entry.rel_path:
                    new_text = ed.plain_text()
                    break
            self.tabs_host.open_diff_tab(
                entry.key,
                entry.display_path,
                old_text=old_text,
                new_text=new_text,
                display_path=entry.display_path,
                status="draft",
                old_label="磁盘已保存版本",
                new_label="当前未保存草稿",
                edit_rel_path=entry.rel_path,
                on_open_editor=lambda rel=entry.rel_path: self.open_file(rel, source="改动草稿"),
            )
            return

        target_path = entry.display_path or entry.repo_rel_path or entry.rel_path
        is_text = target_path.lower().endswith(_TEXT_EXTS)
        can_edit = (
            entry.group == "current_doc"
            and entry.status != "deleted"
            and entry.rel_path.lower().endswith((".md", ".markdown"))
        )
        edit_cb = (lambda rel=entry.rel_path: self.open_file(rel, source="差异对比")) if can_edit else None

        if not is_text:
            status_cn = {"added": "新增", "modified": "已修改", "deleted": "已删除", "renamed": "重命名"}.get(
                entry.status, entry.status
            )
            self.tabs_host.open_diff_tab(
                entry.key,
                target_path,
                display_path=entry.repo_rel_path or entry.display_path,
                status=entry.status,
                non_text_message=f"（{status_cn}：非文本文件，不显示文本差异）",
                edit_rel_path=entry.rel_path if can_edit else None,
                on_open_editor=edit_cb,
            )
            return

        if entry.status == "added":
            old_text = ""
        elif self._change_source == "git" and entry.repo_rel_path:
            head_text = self._read_git_head_text(
                entry.old_path or entry.repo_rel_path
            )
            if head_text is None:
                self.tabs_host.open_diff_tab(
                    entry.key,
                    target_path,
                    display_path=entry.repo_rel_path or entry.display_path,
                    status=entry.status,
                    non_text_message=(
                        "（HEAD 基线内容为二进制或编码不可识别，未生成文本差异）"
                    ),
                    edit_rel_path=entry.rel_path if can_edit else None,
                    on_open_editor=edit_cb,
                )
                return
            old_text = head_text
            if not old_text and entry.item is not None and entry.group == "current_doc":
                old_text = self._snapshot.content_of(entry.item.baseline_rel_path) or ""
        elif entry.item is not None:
            old_text = self._snapshot.content_of(entry.item.baseline_rel_path) or ""
        else:
            old_text = ""

        if entry.status == "deleted":
            new_text = ""
        else:
            disk_p = Path(entry.abs_path) if entry.abs_path else (self._content_root / entry.rel_path)
            unreadable = False
            try:
                new_text = disk_p.read_text(encoding="utf-8") if disk_p.is_file() else ""
            except UnicodeError:
                new_text = ""
                unreadable = True
            except OSError:
                new_text = ""
            if new_text and "\x00" in new_text:
                unreadable = True
            if unreadable:
                self.tabs_host.open_diff_tab(
                    entry.key,
                    target_path,
                    display_path=entry.repo_rel_path or entry.display_path,
                    status=entry.status,
                    non_text_message=(
                        "（当前工作树文件为二进制或编码不可识别，未生成文本差异）"
                    ),
                    edit_rel_path=entry.rel_path if can_edit else None,
                    on_open_editor=edit_cb,
                )
                return

        self.tabs_host.open_diff_tab(
            entry.key,
            target_path,
            old_text=old_text,
            new_text=new_text,
            display_path=entry.repo_rel_path or entry.display_path,
            status=entry.status,
            old_label="HEAD 基线" if self._change_source == "git" else "本地基线",
            new_label="当前工作树文件",
            edit_rel_path=entry.rel_path if can_edit else None,
            on_open_editor=edit_cb,
        )

    def _refresh_changes_panel(self, status: Optional[Dict[str, str]] = None) -> None:
        """刷新改动面板（侧栏三分组：未保存草稿 / 当前文档待提交 / 同工作树其他改动 + 分支同步状态）。"""
        from doc_tool.ui.content.changes_panel import SidebarChangeEntry

        panel = getattr(self, "_changes_panel", None)
        if panel is None or self._index is None:
            return
        mode = panel.detection_mode() if hasattr(panel, "detection_mode") else self._change_detection_mode
        draft_entries = self._build_draft_sidebar_entries()
        other_entries: List[SidebarChangeEntry] = []
        sync_state = None

        if mode == "local":
            self._ensure_snapshot_baseline()
            local_status = self._snapshot.diff(
                self._content_root, self._index.all_files()
            )
            local_status = overlay_rename_status(local_status, self._writer.manifest.entries)
            for entry in self._writer.manifest.entries:
                if entry.operation == OP_DELETE and entry.rel_path.startswith("assets/"):
                    local_status[entry.rel_path] = "deleted"
            items = self._change_items(local_status, source="local")
            panel.set_source("local", "本地记录模式")
            panel.set_items(items)
            current_entries = [
                SidebarChangeEntry(
                    key=f"doc:{it.rel_path}",
                    group="current_doc",
                    display_path=it.rel_path,
                    rel_path=it.rel_path,
                    repo_rel_path=it.rel_path,
                    status=it.status,
                    abs_path=str(self._content_root / it.rel_path),
                    old_path=it.baseline_rel_path if it.is_rename else None,
                    checkable=False,
                    item=it,
                )
                for it in items
            ]
        else:
            if status is None:
                status = self._status_map()
            items = self._change_items(status, source=self._change_source)
            panel.set_source(self._change_source, self._change_source_note)
            panel.set_items(items)

            # 按当前项目与整个工作树构建 Git 精确映射
            current_repo_paths: set = set()
            current_entries: List[SidebarChangeEntry] = []
            repo_root = self.git_worktree_root.resolve() if self.git_worktree_root is not None else None
            wt_report = self._vcs.detect_worktree() if self._change_source == "git" else None
            wt_by_path = {f.path: f for f in wt_report.files} if wt_report is not None else {}

            for it in items:
                if it.rel_path == "project.yml":
                    abs_p = (self._project_root / "project.yml").resolve()
                else:
                    abs_p = (self._content_root / it.rel_path).resolve()
                repo_rel = it.rel_path
                if repo_root is not None:
                    try:
                        repo_rel = abs_p.relative_to(repo_root).as_posix()
                    except ValueError:
                        repo_rel = it.rel_path
                current_repo_paths.add(repo_rel)
                cf = wt_by_path.get(repo_rel)
                current_entries.append(
                    SidebarChangeEntry(
                        key=f"doc:{repo_rel}",
                        group="current_doc",
                        display_path=it.rel_path,
                        rel_path=it.rel_path,
                        repo_rel_path=repo_rel,
                        status=it.status,
                        abs_path=str(abs_p),
                        old_path=cf.old_path if cf is not None else (it.baseline_rel_path if it.is_rename else None),
                        staged=bool(cf.staged) if cf is not None else False,
                        unstaged=bool(cf.unstaged) if cf is not None else False,
                        untracked=bool(cf.untracked) if cf is not None else False,
                        checkable=self._change_source in ("git", "svn"),
                        item=it,
                    )
                )

            if wt_report is not None and wt_report.source == "git":
                proj_prefix = ""
                if repo_root is not None:
                    try:
                        rel_proj = self._project_root.resolve().relative_to(repo_root).as_posix()
                        proj_prefix = (rel_proj + "/") if rel_proj not in ("", ".") else ""
                    except ValueError:
                        proj_prefix = ""
                for cf in wt_report.files:
                    if cf.path in current_repo_paths:
                        continue
                    if proj_prefix and cf.path.startswith(proj_prefix):
                        # 同项目但不在 content_root/project.yml 内的可提交文件（如 README / 模板）归当前文档待提交
                        rel_in_proj = cf.path[len(proj_prefix):]
                        current_entries.append(
                            SidebarChangeEntry(
                                key=f"doc:{cf.path}",
                                group="current_doc",
                                display_path=rel_in_proj,
                                rel_path=rel_in_proj,
                                repo_rel_path=cf.path,
                                status=cf.change_type,
                                abs_path=cf.abs_path,
                                old_path=cf.old_path,
                                staged=cf.staged,
                                unstaged=cf.unstaged,
                                untracked=cf.untracked,
                                checkable=True,
                                item=None,
                            )
                        )
                        current_repo_paths.add(cf.path)
                    else:
                        other_entries.append(
                            SidebarChangeEntry(
                                key=f"wt:{cf.path}",
                                group="other_worktree",
                                display_path=cf.path,
                                rel_path=cf.path,
                                repo_rel_path=cf.path,
                                status=cf.change_type,
                                abs_path=cf.abs_path,
                                old_path=cf.old_path,
                                staged=cf.staged,
                                unstaged=cf.unstaged,
                                untracked=cf.untracked,
                                checkable=True,
                                item=None,
                            )
                        )
                sync_state = self._inspect_sync_state_cached()

        self._changes_loaded = True
        if hasattr(panel, "set_sidebar_data"):
            panel.set_sidebar_data(
                drafts=draft_entries,
                current_items=current_entries,
                other_worktree_items=other_entries,
                sync_state=sync_state,
            )

    def open_trash(self):
        from doc_tool.ui.content.recovery_dialog import RecoveryDialog
        RecoveryDialog(self._writer, guard=lambda rel: self._confirm_rename_dirty([rel]),
                       on_restored=self._after_restore, parent=self).exec()

    def _after_restore(self, rel_path: Optional[str] = None) -> None:
        """改动面板恢复单个文件后：重建索引与树并刷新徽标/面板。"""
        self._vcs.invalidate_cache()
        self._invalidate_sync_state_cache()
        if hasattr(self, "tabs_host"):
            if rel_path is not None and not rel_path.startswith('assets/'):
                self.tabs_host.reload_file(rel_path)
            elif rel_path is None:
                for p in self.tabs_host.open_rel_paths():
                    self.tabs_host.reload_file(p)
        if self._index is None:
            return
        self._index_service.refresh(self._index)
        ReferenceScanner(self._index, assets_root=self._assets_root).scan_all()
        items = build_tree(self._index.all_files())
        self._tree.set_items(items)
        self._apply_status_map()
        panel = getattr(self, "_image_assets_panel", None)
        if panel is not None:
            panel.set_index(self._index)

    def _rollback_single_change(self, item: ChangeItem) -> Optional[str]:
        """单文件撤销改动：VCS 模式用版本控制恢复，否则本地清单/快照恢复。

        返回 None 表示成功；返回错误说明表示失败。
        """
        if not self._writable:
            return "项目为只读状态，无法撤销改动"

        def _safe_after_restore() -> None:
            # 仅在 Qt 主线程安全执行 UI 刷新与模型重建；若在后台工作线程中则由主线程回调负责
            from PySide6.QtCore import QThread
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None and QThread.currentThread() == app.thread():
                self._after_restore(item.rel_path)

        report = self._vcs.detect()
        panel = getattr(self, "_changes_panel", None)
        is_local = (panel is not None and panel.detection_mode() == "local")
        if report.source in ("git", "svn") and not is_local:
            err = rollback_single_file(
                report, item.rel_path, content_root=self._content_root
            )
            if err:
                return err
            # 清理可能存在的本地会话清单记录
            try:
                self._writer.manifest.load()
                self._writer.manifest.drop(OP_CREATE, item.rel_path)
                self._writer.manifest.drop(OP_EDIT, item.rel_path)
                self._writer.manifest.drop(OP_DELETE, item.rel_path)
                self._writer.manifest.drop(OP_RENAME, item.rel_path)
            except Exception:
                pass
            self._vcs.invalidate_cache()
            _safe_after_restore()
            return None

        # 本地快照模式
        if item.is_rename:
            self._writer.manifest.load()
            for entry in list(self._writer.manifest.entries):
                if entry.operation == OP_RENAME and (
                    entry.rel_path == item.rel_path
                    or entry.original_path == item.rel_path
                ):
                    self._writer._rollback_entry(entry)
                    self._writer.manifest.drop(OP_RENAME, entry.rel_path)
                    break
            _safe_after_restore()
            return None

        baseline = None
        if item.status == "modified":
            baseline = self._snapshot.content_of(item.baseline_rel_path)
            if baseline is None:
                # 尝试从同名 .bak 备份恢复
                target = self._writer.resolve(item.rel_path)
                bak = target.with_name(target.name + ".bak")
                if bak.exists():
                    try:
                        baseline = bak.read_text(encoding="utf-8")
                    except OSError:
                        pass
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

        _safe_after_restore()
        return None

    def _on_tree_rollback_file(self, rel_path: str) -> None:
        """从章节树右键菜单触发撤销单文件改动（支持全屏加载遮罩与平滑刷新）。"""
        if not self._writable:
            return
        status_map = self._status_map()
        status = status_map.get(rel_path)
        if not status or status == "normal":
            return

        items = self._change_items(status_map)
        target_item = None
        for it in items:
            if it.rel_path == rel_path:
                target_item = it
                break

        if target_item is None:
            target_item = ChangeItem(
                rel_path=rel_path,
                status=status,
                baseline_rel_path=rel_path,
            )

        def _do_rollback_tree():
            return self._rollback_single_change(target_item)

        def _on_rollback_done(err):
            from PySide6.QtWidgets import QMessageBox
            if err:
                QMessageBox.warning(self, "撤销失败", f"撤销文件改动失败：{err}")
            else:
                self._after_restore(rel_path)
                if self._on_status is not None:
                    self._on_status(f"已撤销改动：{rel_path}")

        top = self.window() if hasattr(self, "window") and self.window() else self
        run_async_operation(
            top,
            _do_rollback_tree,
            title="正在撤销文件改动…",
            description=f"正在将「{rel_path}」还原到基准状态并重建索引，请稍候…",
            dark=getattr(self, "_dark", False),
            on_success=_on_rollback_done,
        )

    def reload_baseline(self) -> None:
        """重新从磁盘加载内容基线快照并刷新树状态与改动面板（例如在正式合并之后）。"""
        self._snapshot.load()
        if not self._snapshot.has_baseline and self._index is not None:
            self._snapshot.take(
                self._content_root, self._index.all_files()
            )
            self._snapshot.save()
        if self._index is not None:
            self._snapshot.ensure_baseline_content(
                self._content_root, self._index.all_files()
            )
        self._vcs.invalidate_cache()
        if hasattr(self._writer, "manifest"):
            self._writer.manifest.load()
            self._writer.manifest.clear()
        if self._index is not None:
            self._rebuild_index()
        else:
            self._apply_status_map()

    def _rebuild_index(self) -> None:
        """手动刷新：非破坏性重扫索引 + 重扫引用 + 重绘树。"""
        if self._index is None:
            self._start_index_build()
            return
        try:
            self._vcs.invalidate_cache()
            self._index_service.refresh(self._index)
            ReferenceScanner(self._index, assets_root=self._assets_root).scan_all()
            items = build_tree(self._index.all_files())
            self._tree.set_items(items)
            self._ensure_snapshot_baseline()
            self._apply_status_map()
            if hasattr(self, "_refactor_panel"):
                self._refactor_panel.set_files(self._index.all_files())
            if self._on_status is not None:
                self._on_status(
                    "索引已刷新：{0} 个文件".format(len(self._index.files))
                )
        except Exception as exc:  # noqa: BLE001
            if self._on_status is not None:
                self._on_status("刷新索引失败：{0}".format(exc))

    # --- MAIN-B 2.1：替换面板的范围与活缓冲接入 ---

    def _replace_scope(self):
        """返回 ``(范围种类, 当前章, 所选章)``：范围来自编辑器与章节树真实状态。"""
        current = None
        try:
            editor = self.tabs_host.current_editor()
        except Exception:  # noqa: BLE001 - 编辑器未就绪时按无当前章
            editor = None
        if editor is not None:
            try:
                current = editor.current_rel_path()
            except Exception:  # noqa: BLE001 - 编辑器状态不可读时按无当前章
                current = None
        selected: List[str] = []
        try:
            selected = list(self._tree.selected_files())
        except Exception:  # noqa: BLE001 - 树未就绪时按无多选
            selected = []
        return ("current", current, selected)

    def _live_buffer_text(self, rel_path: str) -> Optional[str]:
        """按路径读取任意已打开标签的未保存正文。"""
        editor = self.tabs_host.editor_for(rel_path)
        if editor is None or not editor.is_dirty():
            return None
        return editor.plain_text()

    def _apply_buffer_text(self, rel_path: str, new_text: str) -> bool:
        """按路径写回活缓冲；未打开或不可写时由调用方报告失败。"""
        editor = self.tabs_host.editor_for(rel_path)
        if editor is None:
            return False
        return bool(editor.apply_buffer_text(new_text))

    def _asset_buffer_texts(self) -> Dict[str, str]:
        """当前打开标签的未保存正文（供图片清单/缺失扫描叠加当前引用）。

        只读编辑器内存文本，不写盘、不清除脏标记（MAIN2-D 4.1）。
        """
        texts: Dict[str, str] = {}
        try:
            rel_paths = list(self.tabs_host.open_rel_paths())
        except Exception:  # noqa: BLE001 - 编辑器未就绪时按无缓冲
            return texts
        for rel_path in rel_paths:
            editor = self.tabs_host.editor_for(rel_path)
            if editor is None:
                continue
            try:
                if not editor.is_dirty():
                    continue
                texts[rel_path] = editor.plain_text()
            except Exception:  # noqa: BLE001 - 单章读取失败不影响其余章节
                continue
        return texts

    def _scoped_linter(self, scope_paths, overrides):
        """按范围与未保存缓冲建立检查器（MAIN-D 4.1）。

        复用同一份索引服务（含派生缓存），只对命中缓冲的章节改用内存文本，
        因此「当前章/所选章」检查看到的是真实当前内容，且不写盘、不改脏状态。
        """
        service = _index_service_for(self._content_root, state_dir=self._state_dir,
                                     override_texts=dict(overrides or {}))
        index = service.build(save_cache=False)
        if scope_paths is not None:
            allowed = set(scope_paths)
            for mapping in (index.files, index.lines, index.headings, index.references):
                for key in [key for key in mapping if key not in allowed]:
                    mapping.pop(key, None)
        rules = QualityRulesConfig(
            self._state_dir, next(iter(self._index.document_types), "general")
        )
        return ContentLinter(index, rules)

    def _on_file_saved(self, rel_path: str) -> None:
        """编辑器保存后失效并重建该文件索引，增量刷新徽标（不重建树模型）。"""
        self._vcs.invalidate_cache()
        if self._index is None:
            return
        self.schedule_review()
        self._index.invalidate(rel_path)
        self._index_service.rebuild_file(self._index, rel_path)
        if hasattr(self, "reader") and not self.changes_host.isVisible():
            # 隐藏侧栏时目录由异步比较更新，保存不等待整个工作树的状态和同步信息。
            self._changes_loaded = False
            if self.git_worktree_root and self._on_branch_changed:
                self._on_branch_changed("")
            return
        status = self._status_map()
        self._tree.set_status(status)
        self._refresh_changes_panel(status)

    def _on_current_file_changed(self, rel_path: Optional[str]) -> None:
        if rel_path is not None and self._on_open_file is not None:
            self._on_open_file(rel_path)
        elif rel_path is None and hasattr(self, 'reader') and not self._closing:
            self.reader.clear_chapter()
        self.refresh_review_indicators()

    def refresh_review_indicators(self) -> None:
        """同步未解决评审批注到左侧章节树计数徽标与当前编辑器行高亮。"""
        store = getattr(self, "_review_store", None)
        if store is None:
            return
        try:
            all_comments = store.comments()
        except Exception:
            return
        counts: Dict[str, int] = {}
        by_rel: Dict[str, List[object]] = {}
        for c in all_comments:
            if getattr(c, "status", "") == "resolved" or getattr(c, "confirm_status", "") == "已确认":
                continue
            rel = str(getattr(c, "rel_path", "") or "").replace("\\", "/")
            if not rel:
                continue
            counts[rel] = counts.get(rel, 0) + 1
            by_rel.setdefault(rel, []).append(c)
        if hasattr(self, "_tree") and hasattr(self._tree, "set_comment_counts"):
            self._tree.set_comment_counts(counts)
        cur_rel = self.tabs_host.current_rel_path() if hasattr(self.tabs_host, "current_rel_path") else None
        cur_editor = self.tabs_host.current_editor() if hasattr(self.tabs_host, "current_editor") else None
        if cur_editor is not None and hasattr(cur_editor, "set_review_comments"):
            norm_rel = str(cur_rel or "").replace("\\", "/")
            cur_editor.set_review_comments(by_rel.get(norm_rel, []))
        cb = getattr(self, "_on_review_indicators_changed", None)
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def show_incoming_review_banner(
        self,
        message: str,
        on_view: Optional[Callable[[], None]] = None,
    ) -> None:
        if hasattr(self.tabs_host, "show_review_notification"):
            self.tabs_host.show_review_notification(message, on_view=on_view)

    # --- 新增/删除/清除标记 ---

    def _on_create_file(self, dir_rel_path: str) -> None:
        """在指定目录自动编号新建章节文件并定位到编辑器。"""
        from PySide6.QtWidgets import QInputDialog, QMessageBox

        from doc_tool.application.content.tree import next_chapter_rel_path

        if self._index is None:
            return
        title, ok = QInputDialog.getText(self, "新增章节/文件", "章节标题：")
        if not ok or not title.strip():
            return
        title = title.strip()
        rel_path = next_chapter_rel_path(
            dir_rel_path, self._index.all_files(), title
        )
        result = self._writer.create_file(rel_path, "# {0}\n".format(title))
        if not result.written:
            QMessageBox.warning(
                self, "新增失败", result.error or "写入失败"
            )
            return
        self._vcs.invalidate_cache()
        self._index_service.rebuild_file(self._index, rel_path)
        items = build_tree(self._index.all_files())
        self._tree.set_items(items)
        self._apply_status_map()
        self.open_file(rel_path)

    def _on_copy_file(self, rel_path: str) -> None:
        """复制章节为同目录新文件（MAIN-B 2.3）。

        复制出的章节是独立条目身份：正文里的 ``DOC-ITEM`` 标记全部生成新 ID，
        原章节与其它文件不被改写。重命名/移动仍保持原 ID（见 refactor 服务）。
        """
        from PySide6.QtWidgets import QInputDialog, QMessageBox

        from doc_tool.application.content.refactor import copy_chapter

        default_title = Path(rel_path).stem + "（副本）"
        title, ok = QInputDialog.getText(
            self, "复制章节", "新章节标题：", text=default_title,
        )
        if not ok:
            return
        title = (title or "").strip() or default_title
        # MAIN2-C 3.1：复制当前**有效正文**（编辑器活缓冲优先），不再只用旧索引内容。
        try:
            result = copy_chapter(
                self._index, rel_path, self._writer, title=title,
                source_text=self._current_chapter_text(rel_path),
            )
        except Exception as exc:  # noqa: BLE001 - 复制失败给出可读原因，不改动原章
            QMessageBox.warning(self, "复制失败", str(exc))
            return
        if not result.ok:
            QMessageBox.warning(self, "复制失败", result.message or "写入失败")
            return
        # MAIN2-C 3.4：走统一写后路径（重扫索引 + 引用 + 标检查结果过期 +
        # 请求校验），保证复制出的新章立刻进入预览/检查/出稿范围。
        self._after_write(changed_paths=[result.target])
        if self._on_status is not None:
            self._on_status(result.summary_line())
        self.open_file(result.target)

    def _current_chapter_text(self, rel_path: str) -> Optional[str]:
        """当前有效正文：编辑器活缓冲优先，未打开时返回 None（由索引兜底）。

        只读内存文本，不写盘、不清除脏标记（MAIN2-C 3.1）。
        """
        workspace = getattr(self, "_tabs", None)
        if workspace is None:
            workspace = getattr(self, "tabs_host", None)
        editor = None
        if workspace is not None and hasattr(workspace, "editor_for"):
            try:
                editor = workspace.editor_for(rel_path)
            except Exception:  # noqa: BLE001 - 查询失败退回到索引内容
                editor = None
        if editor is None:
            return None
        for attr in ("plain_text", "toPlainText", "text"):
            getter = getattr(editor, attr, None)
            if callable(getter):
                try:
                    text = getter()
                except Exception:  # noqa: BLE001 - 读取失败退回到索引内容
                    continue
                if isinstance(text, str):
                    return text
        return None

    def _on_delete_file(self, rel_path: str) -> None:
        """确认后把文件移入回收站并刷新树与索引。"""
        from PySide6.QtWidgets import QMessageBox

        if self._index is None:
            return
        # 目标文件有未保存编辑时先确认（放弃/取消），避免静默丢弃。
        if self._editor_is_dirty(rel_path):
            choice = self._unsaved_resolver([rel_path], "delete")
            if choice != UnsavedChoice.DISCARD:
                return  # 取消 → 中止删除
        else:
            answer = QMessageBox.question(
                self,
                "删除文件",
                "将删除并移入回收站（可回滚）：\n{0}\n\n确认？".format(rel_path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        result = self._writer.delete_file(rel_path)
        if not result.written:
            QMessageBox.warning(
                self, "删除失败", result.error or "删除失败"
            )
            return
        self._vcs.invalidate_cache()
        # 文件已入回收站：清除其草稿（草稿无意义）。
        self._autosave.clear(rel_path)
        self.tabs_host.close_file(rel_path)
        if self._maybe_renumber_after_delete(rel_path):
            # 级联重编号改变了多个文件路径 → 全量刷新并自动校验
            self._after_write()
        else:
            self._after_write(changed_paths=[rel_path])
        # 删除/重编号后同步评审意见关联状态（关联章节已变更标注）。
        self._mark_review_association()

    def _maybe_renumber_after_delete(self, rel_path: str) -> bool:
        """删除中间编号后询问并执行后续同级重编号；返回是否执行了重编号。

        对每个重编号目标：若其旧路径有未保存编辑，先按「先保存/放弃/取消」
        确认（取消中止整个重编号）。重命名成功后关闭旧路径标签并清除其草稿，
        避免旧路径标签后续保存时重建已改名的文件；重命名失败逐个汇总提示，
        不再静默忽略。
        """
        from PySide6.QtWidgets import QMessageBox

        from doc_tool.application.content.refactor import RefactorService
        from doc_tool.application.content.tree import renumber_plan_after_delete

        if self._index is None:
            return False
        renames = renumber_plan_after_delete(rel_path, self._index.all_files())
        if not renames:
            return False
        preview = "\n".join(
            "  {0} → {1}".format(old, new) for old, new in renames
        )
        answer = QMessageBox.question(
            self,
            "重新编号后续章节",
            "已删除中间编号章节。检测到 {0} 个后续同级章节需重新编号：\n{1}\n\n"
            "将自动重命名并联动更新引用与标题。确认？".format(len(renames), preview),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        # 未保存保护：目标旧路径有未保存编辑时先确认，避免重编号静默丢弃编辑。
        for old, _new in renames:
            if self._editor_is_dirty(old):
                choice = self._unsaved_resolver([old], "rename")
                if choice == UnsavedChoice.CANCEL:
                    return False  # 取消 → 中止整个重编号
                if choice == UnsavedChoice.SAVE:
                    editor = self.tabs_host.editor_for(old)
                    if editor is not None and not editor.save():
                        QMessageBox.warning(
                            self, "重编号中止", "保存失败，已中止重编号：{0}".format(old)
                        )
                        return False
        service = RefactorService(self._index)
        # 批量计划 + staging 应用：让位链（同名标题 + 连续编号）下逐条
        # apply 会因索引尚未刷新而误判目标占用、抛 ValueError 且前面的
        # 重命名已实际应用；批量计划一次完成冲突校验，冲突时整体中止，
        # 不产生半迁移状态（与 _on_renumber_dir 一致）。
        plan = service.compute_batch_rename_plan(renames)
        if plan is None:
            QMessageBox.warning(
                self, "重编号失败", "目标文件不在内容索引中，请刷新后重试"
            )
            return True
        if plan.conflicts:
            QMessageBox.warning(
                self, "重编号冲突", "；".join(plan.conflicts)
            )
            return True
        try:
            results = service.apply_rename_plan(plan, self._writer)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self, "重编号失败", "已中止并尝试回滚：{0}".format(exc)
            )
            return True
        if not all(r.written for r in results):
            QMessageBox.warning(
                self, "重编号失败", "部分写回失败，请查看备份与改动清单"
            )
            return True
        # 旧路径已改名（MAIN2-C 3.2）：沿用同一个编辑器实例改挂到新路径，
        # 保留未保存正文/撤销栈/光标；同时清除旧路径草稿。
        for old, new in renames:
            if not self.tabs_host.remap_path(old, new):
                self.tabs_host.close_file(old)
            self._autosave.clear(old)
        self._mark_review_association(dict(renames))
        return True

    def _on_renumber_dir(self, dir_rel_path: str) -> None:
        """一键把目录下已编号子节点重排为连续编号（预览确认后联动应用）。

        手动新增文件导致编号断档（如 4.7.1..4.7.24 后新增 4.7.28/29/30）时，
        右键章节目录选择本操作：预览全部 ``旧 → 新``，确认后经 RefactorService
        重命名并联动更新引用与标题。
        """
        from PySide6.QtWidgets import QMessageBox

        from doc_tool.application.content.refactor import RefactorService
        from doc_tool.application.content.tree import (
            ChapterMoveError,
            renumber_plan,
        )

        if not self._writable:
            QMessageBox.information(self, "无法重编号", "当前项目为只读模式")
            return
        if self._index is None:
            QMessageBox.information(self, "无法重编号", "内容索引尚未就绪")
            return
        try:
            renames = renumber_plan(dir_rel_path, self._index.all_files())
        except ChapterMoveError as exc:
            QMessageBox.warning(self, "无法重编号", str(exc))
            return
        if not renames:
            QMessageBox.information(
                self, "重新编号", "该目录编号已连续，无需调整。"
            )
            return
        preview = "\n".join(
            "  {0} → {1}".format(old, new) for old, new in renames
        )
        answer = QMessageBox.question(
            self,
            "重新编号本目录",
            "将按自然顺序把 {0} 个已编号子节点重排为连续编号：\n{1}\n\n"
            "将自动重命名并联动更新引用与标题。确认？".format(
                len(renames), preview
            ),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # 未保存保护：目标旧路径有未保存编辑时先确认，避免重编号静默丢弃编辑。
        for old, _new in renames:
            if self._editor_is_dirty(old):
                choice = self._unsaved_resolver([old], "rename")
                if choice == UnsavedChoice.CANCEL:
                    return  # 取消 → 中止整个重编号
                if choice == UnsavedChoice.SAVE:
                    editor = self.tabs_host.editor_for(old)
                    if editor is not None and not editor.save():
                        QMessageBox.warning(
                            self, "重编号中止", "保存失败，已中止重编号：{0}".format(old)
                        )
                        return
        service = RefactorService(self._index)
        plan = service.compute_batch_rename_plan(renames)
        if plan is None:
            QMessageBox.warning(
                self, "重编号失败", "目标文件不在内容索引中，请刷新后重试"
            )
            return
        if plan.conflicts:
            QMessageBox.warning(self, "重编号冲突", "\n".join(plan.conflicts))
            return
        results = service.apply_rename_plan(plan, self._writer)
        if not all(r.written for r in results):
            QMessageBox.warning(
                self, "重编号失败", "部分写回失败，请查看备份与改动清单"
            )
            return
        # 旧路径已改名（MAIN2-C 3.2）：沿用同一个编辑器实例改挂到新路径，
        # 保留未保存正文/撤销栈/光标；同时清除旧路径草稿。
        for old, new in renames:
            if not self.tabs_host.remap_path(old, new):
                self.tabs_host.close_file(old)
            self._autosave.clear(old)
        self._mark_review_association({old: new for old, new in renames})
        self._after_write(
            changed_paths=[new for _old, new in renames],
            removed_paths=[old for old, _new in renames],
        )

    def _on_rename_file(self, rel_path: str) -> None:
        """内联重命名文件并联动更新引用（复用 RefactorService）。"""
        from pathlib import Path

        from PySide6.QtWidgets import QInputDialog, QMessageBox

        from doc_tool.application.content.refactor import RefactorService

        if self._index is None:
            return
        # 目标文件有未保存编辑时先确认（先保存/放弃/取消），避免静默丢弃。
        if self._editor_is_dirty(rel_path):
            choice = self._unsaved_resolver([rel_path], "rename")
            if choice == UnsavedChoice.CANCEL:
                return  # 取消 → 中止重命名
            if choice == UnsavedChoice.SAVE:
                # 先把当前编辑保存到原路径，再执行重命名与引用联动。
                editor = self.tabs_host.editor_for(rel_path)
                if editor is not None and not editor.save():
                    return  # 保存失败 → 中止重命名，避免内容丢失
        new_name, ok = QInputDialog.getText(
            self,
            "重命名文件",
            "新文件名：",
            text=Path(rel_path).name,
        )
        if not ok or not new_name.strip():
            return
        new_name = new_name.strip()
        if new_name == Path(rel_path).name:
            return  # 未修改，无操作
        service = RefactorService(self._index)
        plan = service.compute_rename_plan(rel_path, new_name)
        if plan is None:
            QMessageBox.warning(
                self, "重命名失败", "目标文件不在内容索引中"
            )
            return
        if plan.new_rel_path in self._index.all_files():
            QMessageBox.warning(
                self,
                "重命名失败",
                "目标文件已存在：{0}".format(plan.new_rel_path),
            )
            return
        if plan.total > 0:
            answer = QMessageBox.question(
                self,
                "确认重命名",
                "将同步更新 {0} 处引用（{1} 个文件），并重命名文件为：\n{2}\n\n确认？".format(
                    plan.total, len(plan.affected_files), plan.new_rel_path
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        results = service.apply_rename_plan(plan, self._writer)
        if not all(r.written for r in results):
            QMessageBox.warning(
                self, "重命名失败", "部分写回失败，请查看备份"
            )
            return
        # 重命名后同步评审意见关联（旧路径意见更新到新路径并标注已变更）。
        self._mark_review_association({rel_path: plan.new_rel_path})
        # MAIN2-C 3.2：沿用同一个编辑器实例改挂到新路径——保留未保存正文、
        # 撤销栈、光标与返回位置；关闭标签会丢掉这些上下文。
        if not self.tabs_host.remap_path(rel_path, plan.new_rel_path):
            self.tabs_host.close_file(rel_path)
        # 旧路径的草稿不再有意义：清除，避免崩溃恢复复活已改名的旧路径内容。
        self._autosave.clear(rel_path)
        self._after_write(
            changed_paths=[plan.new_rel_path], removed_paths=[rel_path]
        )

    def _on_move_node(
        self, source_node: str, target_parent: str, before_node: Optional[str]
    ) -> bool:
        """章节树拖放：生成 dry-run、确认、事务应用并恢复定位状态。"""
        from PySide6.QtWidgets import QMessageBox

        from doc_tool.application.content.refactor import RefactorService
        from doc_tool.application.content.tree import (
            ChapterMoveError,
            chapter_move_renumber_plan,
        )

        if not self._writable:
            QMessageBox.information(self, "无法移动", "当前项目为只读模式")
            return False
        if self._index is None:
            QMessageBox.information(self, "无法移动", "内容索引尚未就绪")
            return False
        try:
            renames = chapter_move_renumber_plan(
                source_node,
                target_parent,
                self._index.all_files(),
                before_node=before_node,
            )
        except ChapterMoveError as exc:
            QMessageBox.warning(self, "无法移动", str(exc))
            return False
        if not renames:
            if self._on_status is not None:
                self._on_status("拖放位置未产生编号或路径变化")
            return False
        plan = RefactorService(self._index).compute_batch_rename_plan(renames)
        if plan is None:
            QMessageBox.warning(self, "无法移动", "移动源已不在内容索引中，请刷新后重试")
            return False
        if plan.conflicts:
            QMessageBox.warning(
                self, "移动计划冲突", "\n".join(plan.conflicts)
            )
            return False
        preview_rows = ["  {0} → {1}".format(old, new) for old, new in plan.renames]
        warning_text = "\n警告：" + "；".join(plan.warnings) if plan.warnings else ""
        answer = QMessageBox.question(
            self,
            "确认章节移动",
            "将移动/重编号 {0} 个文件，更新 {1} 处引用（共影响 {2} 个文件）。{3}\n\n{4}\n\n确认应用？".format(
                len(plan.renames),
                plan.total,
                len(plan.affected_files),
                warning_text,
                "\n".join(preview_rows[:30]),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        dirty = [old for old, _new in plan.renames if self._editor_is_dirty(old)]
        if dirty:
            choice = self._unsaved_resolver(dirty, "rename")
            if choice == UnsavedChoice.CANCEL:
                return False
            if choice == UnsavedChoice.SAVE:
                for old in dirty:
                    editor = self.tabs_host.editor_for(old)
                    if editor is not None and not editor.save():
                        return False

        expanded = self._tree.expanded_node_ids()
        current = self.tabs_host.current_rel_path()
        relocation = dict(plan.renames)
        try:
            results = RefactorService(self._index).apply_rename_plan(plan, self._writer)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "章节移动失败", "已回滚本次操作：{0}".format(exc))
            return False
        if not all(result.written for result in results):
            QMessageBox.warning(self, "章节移动失败", "写入未完成，已尝试回滚")
            return False
        # MAIN2-C 3.2/3.4：沿用同一个编辑器实例改挂到新路径，保留未保存正文、
        # 表格草稿、撤销栈与光标；只有改挂不成功时才关闭旧标签。
        for old, new in plan.renames:
            if not self.tabs_host.remap_path(old, new):
                self.tabs_host.close_file(old)
            self._autosave.clear(old)
        self._after_write(
            changed_paths=[new for _old, new in plan.renames],
            removed_paths=[old for old, _new in plan.renames],
        )
        self._tree.restore_expanded([relocation.get(node, node) for node in expanded])
        if current:
            new_current = relocation.get(current, current)
            if new_current in self._index.all_files():
                self.open_file(new_current)
                self._tree.select_file(new_current)
        return True

    def _on_clear_markers(self) -> None:
        """重新打基线：清空全部改动徽标（改动内容与回滚能力均保留）。"""
        from PySide6.QtWidgets import QMessageBox

        self._snapshot.load()
        if not self._snapshot.has_baseline and not self._snapshot.entries:
            return
        answer = QMessageBox.question(
            self,
            "清除标记",
            "将当前内容重新设为基线，全部改动徽标清空？\n（改动内容与回滚能力均保留）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._snapshot.take(
            self._content_root,
            [rel for rel, _ in self._index_service.discover_files()],
        )
        self._snapshot.save()
        self._trusted_baseline = True
        self.schedule_review()
        self._vcs.invalidate_cache()
        self._apply_status_map()

    def _on_open_external(self, rel_path: str) -> None:
        """用系统默认程序在外部编辑器打开树中某文件。"""
        import os

        from PySide6.QtWidgets import QMessageBox

        target = self._writer.resolve(rel_path)
        if not target.exists():
            QMessageBox.warning(
                self, "无法打开", "文件不存在：{0}".format(rel_path)
            )
            return
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]  # noqa: S606
        except OSError as exc:
            QMessageBox.warning(self, "无法打开", "打开失败：{0}".format(exc))

    def _on_open_directory(self, dir_rel_path: str) -> None:
        """在文件管理器打开树中某目录。"""
        import os

        from PySide6.QtWidgets import QMessageBox

        target = self._writer.resolve(dir_rel_path)
        if not target.is_dir():
            QMessageBox.warning(
                self, "无法打开", "目录不存在：{0}".format(dir_rel_path)
            )
            return
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]  # noqa: S606
        except OSError as exc:
            QMessageBox.warning(self, "无法打开", "打开失败：{0}".format(exc))

    def _search_context(self) -> dict:
        """当前搜索请求身份：projectId + 本轮索引 captureId（只读，不写盘）。"""
        project_id = ""
        try:
            from doc_tool.domain.manifest import ProjectManifest

            project_id = str(ProjectManifest.load(self._project_root).projectId or "")
        except Exception:  # noqa: BLE001 - 清单不可读时只保留捕获标识
            project_id = ""
        return {"projectId": project_id, "captureId": self._index_capture_id}

    def _after_write(self, changed_paths=None, removed_paths=None) -> None:
        """章节写回后：刷新索引/引用、标检查结果过期，再请求校验管线。

        ``changed_paths``：正文或路径已变化的章节（复制出的新章、改名/移动的新路径）；
        ``removed_paths``：原路径已不存在的章节（改名/移动）。两者都复用检查面板
        既有的「正文已变化，请重新检查」过期判定，不新增第二套状态。
        """
        self._vcs.invalidate_cache()
        self._invalidate_sync_state_cache()
        # MAIN2-C 3.4：先标过期再刷新——顺序反了会把刚按当前正文重算出的结果
        # 立刻又标成过期（面板的 run_check 会重建 _text_overrides）。
        stale = [
            rel for rel in list(changed_paths or []) + list(removed_paths or [])
            if rel
        ]
        if stale:
            self._mark_stale_check_results(stale)
        # 代次自增——晚到的旧请求据此判定「已过期」而不写盘。
        self._chapter_op_gen += 1
        if self._index is not None:
            self._index_service.refresh(self._index)
            ReferenceScanner(self._index, assets_root=self._assets_root).scan_all()
            items = build_tree(self._index.all_files())
            self._tree.set_items(items)
            self._apply_status_map()
            if hasattr(self, "_refactor_panel"):
                self._refactor_panel.set_files(self._index.all_files())
            panel = getattr(self, "_image_assets_panel", None)
            if panel is not None:
                panel.set_index(self._index)
        # 批量写回直接落盘、绕过编辑器缓冲区：同步已打开标签的磁盘状态，
        # 避免用户基于过期内容保存、静默回退本次批量改动（双向数据丢失）。
        # 干净标签静默重载，脏标签弹确认（与 check_external_change 一致）。
        for rel_path in list(self.tabs_host.open_rel_paths()):
            editor = self.tabs_host.editor_for(rel_path)
            if editor is None:
                continue
            try:
                editor.check_external_change()
            except Exception:  # noqa: BLE001  # 刷新失败不阻断写后联动
                continue
        if self._on_request_validate is not None:
            self._on_request_validate()

    def _mark_stale_check_results(self, rel_paths) -> None:
        """把已算出的检查结果标为过期（复用检查面板既有的重检判定）。

        章节复制/改名/移动后，旧结果对应的是操作前的正文与路径，直接拿它做
        「一键修复」会按过时行号改错位置。这里清掉面板内记的正文快照，面板随后
        按同一条既有规则提示「正文已变化，请重新检查后修复」，不新增状态字段。
        """
        panel = getattr(self, "_lint_panel", None)
        if panel is None or not hasattr(panel, "mark_chapters_changed"):
            return
        try:
            panel.mark_chapters_changed(rel_paths)
        except Exception:  # noqa: BLE001 - 标记失败不影响写后刷新
            pass

    # --- MAIN2-C 3.3：批量复制/移动（真实目标摘要 + 逐项结果） ---

    def _on_batch_copy(self, rel_paths) -> None:
        """章节树多选 → 批量复制所选章节（复用 copy_chapter 与活缓冲正文）。"""
        from doc_tool.application.content.batch_chapter_ops import BATCH_COPY
        self._show_batch_chapter_ops(rel_paths, BATCH_COPY)

    def _on_batch_move(self, rel_paths) -> None:
        """章节树多选 → 批量移动到目标目录（复用 RefactorService）。"""
        from doc_tool.application.content.batch_chapter_ops import BATCH_MOVE
        self._show_batch_chapter_ops(rel_paths, BATCH_MOVE)

    def _show_batch_chapter_ops(self, rel_paths, kind: str, *, apply: bool = True):
        """批量章节操作的真实入口：预览真实目标 → 逐项应用 → 刷新并标过期。

        ``apply=False`` 只算计划不写盘（供测试与只读预览复用）。
        """
        from PySide6.QtWidgets import QMessageBox

        from doc_tool.ui.content.batch_chapter_dialog import BatchChapterDialog

        sources = [rel for rel in dict.fromkeys(rel_paths or []) if rel]
        if not self._writable:
            QMessageBox.information(self, "无法执行", "当前项目为只读模式")
            return None
        if self._index is None:
            QMessageBox.information(self, "无法执行", "内容索引尚未就绪")
            return None
        if not sources:
            return None
        dialog = BatchChapterDialog(
            self._index,
            sources,
            kind,
            writer=self._writer,
            source_text=self._current_chapter_text,
            generation=lambda: self._chapter_op_gen,
            refresh_index=self._refresh_batch_index,
            apply=apply,
            parent=self,
        )
        # 只保留最近一次对话框：否则长时间编辑会持续累积隐藏顶层窗口。
        previous = getattr(self, "_batch_chapter_dialog", None)
        if previous is not None and previous is not dialog:
            previous.deleteLater()
        self._batch_chapter_dialog = dialog
        if not apply:
            return dialog
        if dialog.exec() != dialog.DialogCode.Accepted:
            # 取消：对话框只在内存里算计划，没有写过任何文件。
            return None
        plan = dialog.plan()
        if plan is None:
            return None
        self._finish_batch_chapter_ops(plan)
        return dialog

    def _apply_batch_chapter_plan(self, plan, *, generation=None):
        """逐项应用批量计划并刷新（供对话框之外的调用方与测试复用）。

        代次核对以 ``plan.generation`` 为准（``plan_batch_chapters`` 生成时记录）；
        ``generation`` 只在计划未记录代次时补一个基准，用于模拟「晚到请求」。
        """
        # 计划带上生成时的代次（plan_batch_chapters 会缓存），应用时逐项核对：
        # 代次已前进说明项目又写了一轮，本次晚到请求必须作废而不是照写。
        if getattr(plan, "generation", None) is None:
            plan.generation = (
                self._chapter_op_gen if generation is None else generation
            )
        from doc_tool.application.content.batch_chapter_ops import apply_batch_plan
        results = apply_batch_plan(
            plan,
            self._index,
            self._writer,
            source_text=self._current_chapter_text,
            generation=lambda: self._chapter_op_gen,
            refresh_index=self._refresh_batch_index,
        )
        self._finish_batch_chapter_ops(plan, generation)
        return results

    def _refresh_batch_index(self, index) -> None:
        """跨目录批量移动期间让索引读回磁盘现状并重扫引用。

        原服务据此看到临时路径/新路径，引用联动与后续计划都基于当前真实文件。
        """
        self._index_service.refresh(index)
        ReferenceScanner(index, assets_root=self._assets_root).scan_all()

    def _finish_batch_chapter_ops(self, plan, generation=None) -> None:
        """批量写盘后：迁移标签缓冲、刷新索引/引用、标检查结果过期。"""
        from doc_tool.application.content.batch_chapter_ops import BATCH_MOVE
        written = [item for item in plan.items if item.ok and item.target]
        if not written:
            if self._on_status is not None:
                self._on_status(plan.result_text())
            return
        changed = [item.target for item in written]
        moved = {
            item.source: item.target
            for item in written
            if plan.kind == BATCH_MOVE and item.source != item.target
        }
        for old, new in moved.items():
            # MAIN2-C 3.2/3.4：沿用同一编辑器实例改挂新路径，保留正文/光标/撤销栈。
            if not self.tabs_host.remap_path(old, new):
                self.tabs_host.close_file(old)
            self._autosave.clear(old)
        if moved:
            self._mark_review_association(moved)
        self._after_write(
            changed_paths=changed,
            removed_paths=list(moved) if moved else None,
        )
        if self._on_status is not None:
            self._on_status(plan.result_text())

    def _mark_review_association(self, renamed: Optional[Dict[str, str]] = None) -> None:
        """删除/重命名文件后同步评审意见的关联状态（保留并标注已变更）。

        spec「意见关联失效文件」：被删除章节的意见标记 association_changed，
        被重命名章节的意见更新 rel_path 并标记。仅在有评审存储时生效，失败
        不阻断文件操作。
        """
        try:
            from doc_tool.application.review.review_store import ReviewStore

            existing = list(self._index.all_files()) if self._index is not None else []
            ReviewStore(self._state_dir).mark_association_changes(existing, renamed)
        except Exception:
            pass

    def _confirm_rename_dirty(self, rel_paths) -> bool:
        """重命名/重编号（底部面板入口）执行前确认受影响旧路径的未保存编辑。

        与章节树入口（``_maybe_renumber_after_delete`` / ``_on_rename_file``）
        同一决策：先保存/放弃/取消；取消中止整个联动。返回 True 表示可继续。
        """
        dirty = [rel for rel in rel_paths if self._editor_is_dirty(rel)]
        if not dirty:
            return True
        choice = self._unsaved_resolver(dirty, "rename")
        if choice == UnsavedChoice.CANCEL:
            return False
        if choice == UnsavedChoice.SAVE:
            for rel in dirty:
                editor = self.tabs_host.editor_for(rel)
                if editor is not None and not editor.save():
                    return False
        return True  # DISCARD → 继续（编辑被放弃，旧标签关闭）

    def _on_file_renamed(self, old_rel_path: str) -> None:
        """重命名成功后关闭旧路径标签并清除其草稿（重命名面板联动）。

        旧路径标签若不关闭，用户在其上 Ctrl+S 会重建已改名的旧路径文件；
        旧路径草稿若不清理，崩溃恢复会在下次打开时复活废弃内容。
        """
        self.tabs_host.close_file(old_rel_path)
        self._autosave.clear(old_rel_path)

    # --- 未保存保护 / 崩溃恢复 / 会话 ---

    def _editor_is_dirty(self, rel_path: str) -> bool:
        """目标文件在编辑器中有未保存编辑。"""
        editor = self.tabs_host.editor_for(rel_path)
        return editor is not None and editor.is_dirty()

    def clear_drafts(self, rel_paths) -> None:
        """清除指定文件的草稿（退出/切换「不保存」时调用）。

        同时停掉对应编辑器的待触发草稿定时器——否则「不保存」后若事件循环
        继续运行（慢关闭/任务取消等），定时器仍会把已放弃的草稿重新写回。
        清除失败时提示，避免下次打开误弹「恢复自草稿」。
        """
        failed = []
        for rel in rel_paths:
            error = self._autosave.clear(rel)
            if error:
                failed.append(error)
            editor = self.tabs_host.editor_for(rel)
            if editor is not None:
                editor.stop_autosave()
        if failed and self._on_status is not None:
            self._on_status(
                "部分草稿清除失败，下次打开可能提示恢复：" + "；".join(failed)
            )

    def session_store(self) -> WorkspaceStateStore:
        return self._session_store

    def collect_session_state(
        self,
        *,
        theme: str,
        dock_visibility: dict,
        dock_state: str,
    ) -> SessionState:
        """收集当前工作区会话快照（标签/当前文件/滚动/预览）。

        Dock 显隐/布局与主题由主窗口提供（主窗口持有 Dock 与主题状态）。
        """
        open_tabs = self.tabs_host.open_rel_paths()
        scroll = {}
        preview = {}
        cursors = {}
        view_mode = "write"
        font_step = 1.0
        for rel in open_tabs:
            editor = self.tabs_host.editor_for(rel)
            if editor is None:
                continue
            scroll[rel] = editor.scroll_position()
            preview[rel] = editor.preview_enabled()
            if hasattr(editor, "cursor_position"):
                cursors[rel] = editor.cursor_position()
            if hasattr(editor, "view_mode"):
                view_mode = editor.view_mode()
            if hasattr(editor, "font_step"):
                font_step = editor.font_step()
        branch_name = ""
        try:
            cached_branches, _ = self.get_cached_branches()
            branch_name = next((b.name for b in cached_branches if b.is_current), "")
        except Exception:
            branch_name = ""
        return SessionState(
            dock_visibility=dict(dock_visibility),
            dock_state=dock_state,
            theme=theme,
            open_tabs=open_tabs,
            current_file=self.tabs_host.current_rel_path(),
            preview_enabled=preview,
            scroll_positions=scroll,
            reading_positions=self.reader.reading_position() if hasattr(self, "reader") else {},
            cursor_positions=cursors,
            view_mode=getattr(self, "edit_mode", view_mode),
            font_step=font_step,
            branch_name=branch_name,
        )

    def _default_restore_drafts_choice(self, rels: List[str]) -> bool:
        """崩溃草稿恢复默认决策：弹「恢复 / 忽略」，返回是否恢复。"""
        from PySide6.QtWidgets import QMessageBox

        box = QMessageBox(self)
        box.setWindowTitle("未保存的草稿")
        box.setIcon(QMessageBox.Icon.Warning)
        body = "\n".join("  " + rel for rel in rels[:10])
        more = "" if len(rels) <= 10 else "\n  …共 {0} 个".format(len(rels))
        box.setText(
            "检测到 {0} 个未保存的恢复内容：\n{1}{2}\n\n"
            "恢复后内容保持未保存状态，正式文件不被覆盖。".format(
                len(rels), body, more
            )
        )
        restore_btn = box.addButton("恢复", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("忽略", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is restore_btn

    def _restore_drafts_and_session(self) -> None:
        """索引就绪后：优先恢复同窗热切换暂存会话，否则按磁盘会话与草稿恢复。"""
        archived = getattr(self, "_archived_session", None)
        if archived is not None:
            self._archived_session = None
            if self._archived_session_has_content(archived):
                self._restore_archived_session(archived)
                return
        session = self._session_store.load()
        if not session.empty:
            self._restore_session_tabs(session)
        drafts = self._autosave.list_drafts()
        if drafts:
            self._prompt_restore_drafts(drafts)

    @staticmethod
    def _archived_session_has_content(archived) -> bool:
        """归档会话是否真的包含待恢复的编辑现场（空归档不抑制草稿恢复）。"""
        return bool(
            getattr(archived, "open_tabs", None)
            or getattr(archived, "dirty_buffers", None)
        )

    def _restore_archived_session(self, archived) -> None:
        """恢复同窗热切换暂存的编辑现场（页签、草稿、光标与滚动；不写正式文件）。"""
        if hasattr(self, "reader"):
            self.reader.restore_scroll = dict(getattr(archived, "reading_positions", {}))
        tabs_widget = getattr(self.tabs_host, "_tabs", None)
        if tabs_widget is not None:
            tabs_widget.blockSignals(True)
        missing_tabs = []
        current_branch = ""
        try:
            branches, _ = self.get_cached_branches()
            current_branch = next((b.name for b in branches if b.is_current), "")
        except Exception:
            current_branch = ""
        branch_changed = bool(
            archived.needs_branch_sync
            and archived.branch_name
            and current_branch
            and archived.branch_name != current_branch
        )
        try:
            for rel in archived.open_tabs:
                if self.tabs_host.editor_for(rel) is not None:
                    continue
                is_active = rel == archived.current_file
                if (not branch_changed) and rel in archived.dirty_buffers:
                    self.tabs_host.open_draft(
                        rel,
                        archived.dirty_buffers[rel],
                        activate=False,
                        lazy_preview=not is_active,
                        disk_baseline_hash=archived.disk_baselines.get(rel),
                    )
                    continue
                text = self._session_tab_text(rel)
                if text is None:
                    missing_tabs.append(rel)
                    continue
                self.tabs_host.open_file(
                    rel,
                    text,
                    activate=False,
                    lazy_preview=not is_active,
                )
        finally:
            if tabs_widget is not None:
                tabs_widget.blockSignals(False)

        if archived.current_file and self.tabs_host.editor_for(archived.current_file):
            if archived.current_file != self.tabs_host.current_rel_path():
                self.tabs_host.activate(archived.current_file)
            else:
                self._on_current_file_changed(archived.current_file)
        elif self.tabs_host.current_rel_path():
            self._on_current_file_changed(self.tabs_host.current_rel_path())

        if not hasattr(self, "reader"):
            for rel, enabled in (archived.preview_enabled or {}).items():
                editor = self.tabs_host.editor_for(rel)
                if editor is not None:
                    editor.set_preview_enabled(enabled)
        for rel, position in (archived.cursor_positions or {}).items():
            editor = self.tabs_host.editor_for(rel)
            if editor is not None and hasattr(editor, "set_cursor_position"):
                editor.set_cursor_position(position)
        for rel in self.tabs_host.open_rel_paths():
            editor = self.tabs_host.editor_for(rel)
            if editor is None:
                continue
            if hasattr(editor, "set_font_step"):
                editor.set_font_step(archived.font_step or 1.0)
            if hasattr(editor, "set_view_mode"):
                self.edit_mode = "compare" if archived.view_mode == "compare" else "write"
                editor.set_view_mode("read" if hasattr(self, "reader") else archived.view_mode or "write")
        for rel, position in (archived.scroll_positions or {}).items():
            editor = self.tabs_host.editor_for(rel)
            if editor is not None:
                editor.set_scroll_position(position)
        if missing_tabs and self._on_status is not None:
            self._on_status(
                "分支已切换，以下原章节在当前分支不存在：{0}".format("、".join(missing_tabs[:3]))
            )

    def _restore_session_tabs(self, session: SessionState) -> None:
        """按会话恢复打开标签/当前文件/预览/滚动；缺失文件跳过不阻断。

        只从磁盘正式内容恢复；草稿一律走 `_prompt_restore_drafts` 的显式
        确认，避免把已忽略/废弃的草稿静默载入为未保存状态。
        """
        if getattr(self, "_on_stage", None) is not None:
            self._on_stage("正在恢复工作区标签…")

        # 批量恢复标签时临时阻断 currentChanged 信号，避免多标签产生级联重绘与状态刷新风暴
        if hasattr(self, "reader"):
            self.reader.restore_scroll = dict(getattr(session, "reading_positions", {}))
        tabs_widget = getattr(self.tabs_host, "_tabs", None)
        if tabs_widget is not None:
            tabs_widget.blockSignals(True)

        try:
            for rel in session.open_tabs:
                if self.tabs_host.editor_for(rel) is not None:
                    continue  # 已打开
                text = self._session_tab_text(rel)
                if text is None:
                    continue  # 文件缺失/不可读：跳过该标签
                is_active = (rel == session.current_file)
                self.tabs_host.open_file(
                    rel,
                    text,
                    activate=False,
                    lazy_preview=not is_active,
                )
        finally:
            if tabs_widget is not None:
                tabs_widget.blockSignals(False)

        # 仅在所有标签恢复后，一次性激活目标文件并通知外部
        # 先读期间用户可能已经换章，索引完成不能把阅读位置拉回旧会话。
        selected = session.current_file
        if getattr(getattr(self, "reader", None), "navigated", False):
            selected = self.tabs_host.current_rel_path() or selected
        if selected and self.tabs_host.editor_for(selected):
            if selected != self.tabs_host.current_rel_path():
                self.tabs_host.activate(selected)
            else:
                self._on_current_file_changed(selected)
        elif self.tabs_host.current_rel_path():
            self._on_current_file_changed(self.tabs_host.current_rel_path())

        if not hasattr(self, "reader"):
            for rel, enabled in session.preview_enabled.items():
                editor = self.tabs_host.editor_for(rel)
                if editor is not None:
                    editor.set_preview_enabled(enabled)
        # 顺序很重要：先放光标再恢复滚动。设置光标会让编辑器自动滚动到光标处，
        # 反过来会把刚恢复的滚动位置顶掉（审计发现的真实回归）。
        for rel, position in (session.cursor_positions or {}).items():
            editor = self.tabs_host.editor_for(rel)
            if editor is not None and hasattr(editor, "set_cursor_position"):
                editor.set_cursor_position(position)
        # UI2-C 3.3：阅读视图与字号是可选个人偏好；坏值只影响该项。
        for rel in self.tabs_host.open_rel_paths():
            editor = self.tabs_host.editor_for(rel)
            if editor is None:
                continue
            if hasattr(editor, "set_font_step"):
                editor.set_font_step(session.font_step or 1.0)
            if hasattr(editor, "set_view_mode"):
                self.edit_mode = "compare" if session.view_mode == "compare" else "write"
                editor.set_view_mode("read" if hasattr(self, "reader") else session.view_mode or "write")
        # 最后恢复滚动：切换视图/字号会触发重排，顺序反了会把滚动顶掉。
        for rel, position in session.scroll_positions.items():
            editor = self.tabs_host.editor_for(rel)
            if editor is not None:
                editor.set_scroll_position(position)

    def _session_tab_text(self, rel: str) -> Optional[str]:
        """返回会话标签的磁盘正式内容；缺失/不可读返回 None。"""
        try:
            path = self._writer.resolve(rel)
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            # 文件缺失/不可读或会话路径越界：跳过该标签不阻断恢复。
            return None

    def _prompt_restore_drafts(self, rels: List[str]) -> None:
        """按恢复/忽略决策加载剩余草稿（恢复为脏状态；忽略则草稿保留）。"""
        if not self._restore_drafts_choice(rels):
            return  # 忽略：不加载、不删除草稿，正式内容保持原状
        for rel in rels:
            text = self._autosave.read(rel)
            if text is not None:
                self.tabs_host.open_draft(rel, text)

    # --- 状态 ---

    def set_writable(self, writable: bool) -> None:
        self._writable = writable
        writable = writable and (not self._async_discovery or self.is_index_ready())
        self._writer.set_writable(writable)
        self._tree.set_writable(writable)
        self.tabs_host.set_writable(writable)
        if hasattr(self, "reader"):
            self.reader.bar.comment.setEnabled(writable and self.reader.deleted.isHidden())
            if self.current_editor():
                self.reader.paint(self.current_editor())
        for panel in (
            getattr(self, "_replace_panel", None),
            getattr(self, "_refactor_panel", None),
            getattr(self, "_lint_panel", None),
            getattr(self, "_changes_panel", None),
            getattr(self, "_review_panel", None),
        ):
            if panel is not None and hasattr(panel, "set_writable"):
                panel.set_writable(writable)

    def is_index_ready(self) -> bool:
        return self._index is not None

    def index_file_count(self) -> int:
        return len(self._index.files) if self._index is not None else 0

    def index(self) -> Optional[ContentIndex]:
        return self._index
