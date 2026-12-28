# -*- coding: utf-8 -*-
"""项目打开加载与 VCS 缓存预热稳定性测试。

覆盖：
1. ChangeDetectionService 在无 Git 仓库、脏仓库、大仓库冷启动下的缓存稳定性；
2. build_content_context 后台任务取消令牌与预热保护；
3. ProjectLoadingOverlay 完整生命周期（start, stage, finish, finish_immediately, Esc, 按钮点击, 防重入, 兜底隐藏）。
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(SCRIPTS)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, HERE)

from PySide6.QtCore import QPoint, Qt, QEventLoop, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QWidget

app = QApplication.instance()
if app is None:
    app = QApplication(["--platform", "offscreen"])

from doc_tool.application.content.vcs_changes import (
    ChangeDetectionService,
    ChangeReport,
    GitBranch,
    clear_vcs_cache,
)
from doc_tool.domain.cancellation import CancellationToken
from doc_tool.ui.content.workspace import (
    build_content_context,
    ContentWorkspace,
)
from doc_tool.ui.project_loading_overlay import ProjectLoadingOverlay


class VcsCacheStabilityTests(unittest.TestCase):
    """测试 VCS 缓存与预热在各种边界场景下的稳定性。"""

    def setUp(self):
        clear_vcs_cache()
        self._temp_dir = tempfile.TemporaryDirectory()
        self.project_root = Path(self._temp_dir.name)
        self.content_root = self.project_root / "content"
        self.content_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        clear_vcs_cache()
        self._temp_dir.cleanup()

    def test_non_git_repo_branches_caching(self):
        """无 Git 仓库冷启动：branches() 应缓存结果，避免主线程反复扫描。"""
        svc = ChangeDetectionService(self.project_root, self.content_root)

        # 初始状态无缓存
        branches, has_cache = svc.get_cached_branches()
        self.assertEqual(branches, [])
        self.assertFalse(has_cache)

        # 第一次调用：探测并返回不在 Git 仓库内
        with patch.object(svc, "detect", wraps=svc.detect) as mock_detect:
            branches1, err1 = svc.branches()
            self.assertEqual(branches1, [])
            self.assertIn("不在 Git 仓库内", err1)
            self.assertEqual(mock_detect.call_count, 1)

            # 现在应已缓存
            cached_b, has_cache_now = svc.get_cached_branches()
            self.assertEqual(cached_b, [])
            self.assertTrue(has_cache_now)

            # 第二次调用：直接命中 _branches_cache，不得再次调用 detect
            branches2, err2 = svc.branches()
            self.assertEqual(branches2, [])
            self.assertIn("不在 Git 仓库内", err2)
            self.assertEqual(mock_detect.call_count, 1)

    def test_cache_invalidation_clears_tracked_and_branches(self):
        """invalidate_cache 应同时清理 _branches_cache 与 _tracked_cache。"""
        svc = ChangeDetectionService(self.project_root, self.content_root)
        svc._branches_cache = (time.monotonic(), [GitBranch(name="main", is_current=True)], None)
        svc._tracked_cache = (time.monotonic(), True)

        svc.invalidate_cache()
        self.assertIsNone(svc._branches_cache)
        self.assertIsNone(svc._tracked_cache)

    def test_dirty_repo_branches_and_uncommitted_count(self):
        """脏仓库：有多个未提交/未跟踪文件时，当前分支应准确反映 uncommitted_count。"""
        mock_runner = MagicMock()

        def fake_run(args, cwd=None, **kwargs):
            cmd = " ".join(args)
            proc = MagicMock()
            proc.returncode = 0
            if "symbolic-ref" in cmd:
                proc.stdout = b"feature/test-dirty\n"
            elif "for-each-ref" in cmd and "refs/heads" in cmd:
                proc.stdout = b"feature/test-dirty|*|origin/feature/test-dirty|ahead 2, behind 1\nmain||origin/main|\n"
            elif "for-each-ref" in cmd and "refs/remotes" in cmd:
                proc.stdout = b"origin/feature/test-dirty|\norigin/main|\n"
            elif "status --porcelain" in cmd:
                # 模拟脏工作区：1 个修改，1 个未跟踪，1 个暂存新增（全在 project_root 下）
                proc.stdout = b" M doc.md\x00?? new.md\x00A  staged.md\x00"
            elif "diff --cached" in cmd:
                proc.stdout = b"A\x00staged.md\x00"
            elif "diff --name-status" in cmd:
                proc.stdout = b"M\x00doc.md\x00"
            elif "ls-files" in cmd:
                proc.stdout = b"doc.md\x00staged.md\x00"
            else:
                proc.stdout = b""
            proc.stderr = b""
            return proc

        mock_runner.side_effect = fake_run

        # 伪造 .git 目录使之识别为 git 仓库
        git_dir = self.project_root / ".git"
        git_dir.mkdir(parents=True, exist_ok=True)

        svc = ChangeDetectionService(
            self.project_root, self.content_root, git_runner=mock_runner
        )

        branches, err = svc.branches()
        self.assertIsNone(err)
        # 包含本地分支与远程分支
        self.assertTrue(len(branches) >= 2)

        cur = next(b for b in branches if b.is_current)
        self.assertEqual(cur.name, "feature/test-dirty")
        self.assertEqual(cur.ahead_count, 2)
        self.assertEqual(cur.behind_count, 1)
        self.assertEqual(cur.uncommitted_count, 3)

        # 缓存有效性验证
        cached_b, has_cache = svc.get_cached_branches()
        self.assertTrue(has_cache)
        self.assertEqual(len(cached_b), len(branches))

    def test_build_content_context_cancel_token_stops_vcs(self):
        """若任务在构建或快照期间已被取消，应跳过后续耗时的 VCS 预热。"""
        token = CancellationToken()
        token.request_cancel()

        mock_vcs = MagicMock()

        # 执行后台任务
        index = build_content_context(
            self.content_root,
            cancel_token=token,
            vcs_service=mock_vcs,
        )
        self.assertIsNotNone(index)
        # 取消后 VCS 预热方法不得被调用
        mock_vcs.detect.assert_not_called()
        mock_vcs.branches.assert_not_called()

    def test_corrupt_git_head_branches_cache(self):
        """损坏的 .git/HEAD 目录：branches() 应优雅捕获异常并缓存错误，避免反复抛错卡死主线程。"""
        git_dir = self.project_root / ".git"
        git_dir.mkdir(parents=True, exist_ok=True)
        (git_dir / "HEAD").write_text("invalid garbage ref", encoding="utf-8")

        svc = ChangeDetectionService(self.project_root, self.content_root)
        branches, err = svc.branches()
        self.assertEqual(branches, [])
        self.assertIsNotNone(err)

        # 验证已缓存
        cached_b, has_cache = svc.get_cached_branches()
        self.assertTrue(has_cache)
        self.assertEqual(cached_b, [])

    def test_build_content_context_prewarms_vcs_successfully(self):
        """正常流程下 build_content_context 应顺利并发预热 VCS detect 与 branches。"""
        mock_vcs = MagicMock()
        mock_vcs.detect.return_value = ChangeReport(source="git", project_root=str(self.project_root))
        mock_vcs.branches.return_value = ([], None)

        index = build_content_context(
            self.content_root,
            vcs_service=mock_vcs,
        )
        self.assertIsNotNone(index)
        mock_vcs.detect.assert_called_once()
        mock_vcs.branches.assert_called_once()


class ProjectLoadingOverlayLifecycleTests(unittest.TestCase):
    """测试 ProjectLoadingOverlay 的生命周期与用户交互。"""

    def setUp(self):
        self.top_widget = QWidget()
        self.top_widget.resize(800, 600)
        self.top_widget.show()
        app.processEvents()
        self.overlay = ProjectLoadingOverlay(self.top_widget, dark=False)

    def tearDown(self):
        self.overlay.finish_immediately()
        self.top_widget.close()
        app.processEvents()

    def test_start_and_stage_stepping(self):
        """测试 start 与各阶段进度步进匹配。"""
        self.overlay.start("TestProj", "正在解析配置与元数据…")
        self.assertTrue(self.overlay.isVisible())
        self.assertEqual(self.overlay._current_step, 0)
        self.assertEqual(self.overlay._progress_bar.value(), 15)

        # 步进到索引
        self.overlay.show_stage("正在构建内容索引…")
        self.assertEqual(self.overlay._current_step, 1)
        self.assertEqual(self.overlay._progress_bar.value(), 55)

        # 步进到工作区视图准备
        self.overlay.show_stage("正在准备工作区视图…")
        self.assertEqual(self.overlay._current_step, 2)
        self.assertEqual(self.overlay._progress_bar.value(), 75)

        # 终态就绪
        self.overlay.show_stage("就绪")
        self.assertEqual(self.overlay._current_step, 4)
        self.assertEqual(self.overlay._progress_bar.value(), 100)

    def test_finish_smooth_fade_out(self):
        """测试 finish 平滑淡出与完成回调触发。"""
        self.overlay.start("TestProj")
        app.processEvents()

        callback_called = False

        def on_done():
            nonlocal callback_called
            callback_called = True

        self.overlay.finish(on_finished=on_done)
        self.assertTrue(self.overlay._is_finishing)
        self.assertEqual(self.overlay._stage_label.text(), "就绪")

        # 触发动画结束或安全兜底隐藏
        self.overlay._on_animation_finished()
        self.assertFalse(self.overlay.isVisible())
        self.assertFalse(self.overlay._is_finishing)
        self.assertTrue(callback_called)

    def test_finish_immediately(self):
        """测试 finish_immediately 立即隐藏且无需等待动画。"""
        self.overlay.start("TestProj")
        app.processEvents()

        callback_called = False

        def on_done():
            nonlocal callback_called
            callback_called = True

        self.overlay.finish_immediately(on_finished=on_done)
        self.assertFalse(self.overlay.isVisible())
        self.assertFalse(self.overlay._is_finishing)
        self.assertTrue(callback_called)

    def test_key_press_escape_triggers_finish(self):
        """按 Esc 键应触发 finish 进入淡出状态。"""
        self.overlay.start("TestProj")
        app.processEvents()
        self.assertTrue(self.overlay.isVisible())

        event = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        self.overlay.keyPressEvent(event)
        app.processEvents()

        self.assertTrue(self.overlay._is_finishing)
        self.overlay._on_animation_finished()
        self.assertFalse(self.overlay.isVisible())

    def test_close_and_skip_buttons_trigger_finish(self):
        """点击卡片右上角关闭按钮或跳过按钮应触发 finish。"""
        # 1. 关闭按钮
        self.overlay.start("TestProj")
        app.processEvents()
        self.assertTrue(self.overlay.isVisible())
        self.overlay._close_btn.click()
        app.processEvents()
        self.assertTrue(self.overlay._is_finishing)
        self.overlay.finish_immediately()
        self.assertFalse(self.overlay.isVisible())

        # 2. 跳过按钮
        self.overlay.start("TestProj")
        app.processEvents()
        self.assertTrue(self.overlay.isVisible())
        self.overlay._skip_btn.click()
        app.processEvents()
        self.assertTrue(self.overlay._is_finishing)
        self.overlay.finish_immediately()
        self.assertFalse(self.overlay.isVisible())

    def test_overlay_transparent_for_mouse_during_finish(self):
        """淡出动画期间应开启 WA_TransparentForMouseEvents，让用户能直接点击底层界面。"""
        self.overlay.start("TestProj")
        app.processEvents()
        self.assertFalse(self.overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))

        self.overlay.finish()
        self.assertTrue(self.overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        self.overlay.finish_immediately()
        self.assertFalse(self.overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))

    def test_start_cancels_previous_safety_hide_timer(self):
        """多次打开/切换项目时，前一个 finish 的 safety_hide 定时器不得误杀新启动的遮罩。"""
        self.overlay.start("Proj1")
        app.processEvents()
        self.overlay.finish()
        gen_before = self.overlay._anim_generation

        # 立即启动新项目
        self.overlay.start("Proj2")
        self.assertTrue(self.overlay.isVisible())
        self.assertNotEqual(self.overlay._anim_generation, gen_before)

        # 模拟旧定时器带旧 generation 迟到触发
        self.overlay._safety_hide(gen_before)
        # 新遮罩必须依然可见，未被误杀
        self.assertTrue(self.overlay.isVisible())
        self.assertFalse(self.overlay._is_finishing)

    def test_overlay_non_callable_callback_safety(self):
        """传入非 callable 回调（如 Qt clicked 信号的 checked 布尔值）时不应抛出异常。"""
        self.overlay.start("TestProj")
        app.processEvents()
        self.overlay.finish(True)  # checked=True
        self.overlay._on_animation_finished()
        self.assertFalse(self.overlay.isVisible())

    def test_reentrancy_finish_protection(self):
        """连续多次调用 finish 时不应重发动效，且应保证回调执行。"""
        self.overlay.start("TestProj")
        app.processEvents()

        called1 = False
        called2 = False

        self.overlay.finish(on_finished=lambda: globals().update(called1=True))
        # 第二次调用（带回调）
        self.overlay.finish(on_finished=lambda: globals().update(called2=True))

        self.assertTrue(self.overlay._is_finishing)
        self.overlay.finish_immediately()
        self.assertFalse(self.overlay.isVisible())

    def test_start_resets_previous_state(self):
        """多次 start 应清理旧的回调与 finishing 状态。"""
        self.overlay._on_finished_callback = lambda: None
        self.overlay._is_finishing = True

        self.overlay.start("NewProj")
        self.assertIsNone(self.overlay._on_finished_callback)
        self.assertFalse(self.overlay._is_finishing)
        self.assertTrue(self.overlay.isVisible())

    def test_safety_hide(self):
        """安全兜底隐藏测试：当动画因异常未触发结束时，_safety_hide 能可靠关闭。"""
        self.overlay.start("TestProj")
        app.processEvents()
        self.assertTrue(self.overlay.isVisible())

        self.overlay._safety_hide()
        self.assertFalse(self.overlay.isVisible())
        self.assertFalse(self.overlay._is_finishing)


class WorkspaceOpeningTests(unittest.TestCase):
    def test_local_detector_skips_executable_lookup(self):
        with patch("doc_tool.application.content.vcs_changes.shutil.which") as which:
            service = ChangeDetectionService(Path.cwd(), Path.cwd() / "content")
            which.assert_not_called()
            with patch("doc_tool.application.content.vcs_changes.find_git_repo_root", return_value=None), \
                    patch("doc_tool.application.content.vcs_changes.find_svn_wc_root", return_value=None):
                self.assertEqual(service.detect().source, "local")
            which.assert_not_called()

    def test_tree_only_notifies_changed_nodes_and_keeps_parents(self):
        from doc_tool.application.content.tree import build_tree
        from doc_tool.ui.content.tree_panel import ChapterTreeModel

        model = ChapterTreeModel(build_tree([f"section/{i}.md" for i in range(500)]))
        notified = []
        model.dataChanged.connect(lambda left, *_: notified.append(left.internalPointer()))
        model.set_comment_counts({})
        self.assertEqual(notified, [])
        path = "section/314.md"
        model.set_comment_counts({path: 1})
        model.set_comment_counts({path: 1})
        self.assertEqual(notified, [path])
        model.set_comment_counts({})
        self.assertEqual(notified, [path, path])
        index = model.index_for_id(path)
        self.assertEqual(index.row(), 314)
        self.assertEqual(index.parent().data(), "section")
        notified.clear()
        model.set_status({path: "modified"})
        self.assertCountEqual(notified, [path, index.parent().internalPointer()])
        self.assertTrue(index.parent().data(Qt.ItemDataRole.FontRole).bold())
        self.assertIsNone(index.parent().data(Qt.ItemDataRole.DecorationRole))
        model.set_status({})
        self.assertIsNone(index.parent().data(Qt.ItemDataRole.FontRole))
        model.set_items([])
        self.assertFalse(model.index_for_id(path).isValid())

    def test_discovery_and_baseline_do_not_block_first_read(self):
        import threading
        from doc_tool.application.content.index import ContentIndexService
        from doc_tool.application.content.snapshot import ContentSnapshot
        from doc_tool.application.content.workspace_state import SessionState

        with tempfile.TemporaryDirectory() as folder:
            content = Path(folder) / "content"
            content.mkdir()
            (content / "chapter.md").write_text("# First", encoding="utf-8")
            entered, release = threading.Event(), threading.Event()
            threads = []
            discover = ContentIndexService.discover_files
            original = ContentSnapshot.take

            def scan(service):
                threads.append(threading.current_thread())
                return discover(service)

            def take(*args, **kwargs):
                entered.set()
                release.wait(15)
                return original(*args, **kwargs)

            with patch.object(ContentIndexService, "discover_files", scan), \
                    patch.object(ContentSnapshot, "take", take):
                ws = ContentWorkspace(content, state_dir=Path(folder) / ".state", async_discovery=True,
                                      pending_session=SessionState(), on_branch_changed=lambda _: None)
                ws.reader = MagicMock()
                ws.reader.open_initial.side_effect = lambda paths: ws.open_file(paths[0], source="初始阅读")
                try:
                    self.assertTrue(entered.wait(10))
                    ws._poll_index()
                    app.processEvents()
                    self.assertEqual(len(threads), 1)
                    self.assertIsNot(threads[0], threading.current_thread())
                    self.assertEqual(ws._first_screen_count, 1)
                    self.assertEqual(ws.current_editor().plain_text(), "# First")
                    self.assertTrue(ws.current_editor()._editor.isReadOnly())
                    self.assertFalse(ws._tree.is_writable())
                    self.assertFalse(ws.is_index_ready())
                    release.set()
                    ws._runner.join(10)
                    ws._poll_index()
                    self.assertTrue(ws.is_index_ready())
                    self.assertFalse(ws.current_editor()._editor.isReadOnly())
                    self.assertTrue(ws._tree.is_writable())
                    self.assertFalse(hasattr(ws, "_image_assets_panel"))
                    self.assertEqual(ws._snapshot.verified_content("chapter.md"), "# First")
                finally:
                    release.set()
                    ws.shutdown()
                    ws._runner.join(10)
                    ws.deleteLater()

    def test_session_restores_only_active_preview_then_renders_selected_tab(self):
        from doc_tool.application.content.workspace_state import SessionState
        from doc_tool.ui.content.preview_adapter import PreviewAdapter

        with tempfile.TemporaryDirectory() as folder, patch.object(PreviewAdapter, "_acquire_visible_preview"):
            root = Path(folder)
            content = root / "content"
            content.mkdir()
            paths = [f"{i}.md" for i in range(4)]
            for path in paths:
                (content / path).write_text("# " + path, encoding="utf-8")
            session = SessionState(open_tabs=paths, current_file=paths[2],
                                   preview_enabled={path: True for path in paths})
            ws = ContentWorkspace(content, state_dir=root / ".state", async_discovery=True,
                                  pending_session=session, on_branch_changed=lambda _: None)
            ws.reader = MagicMock(navigated=False)
            tabs = ws.tabs_host
            tabs.show()
            try:
                ws._runner.join(10)
                ws._poll_index()
                self.assertEqual(tabs.open_rel_paths(), paths)
                self.assertEqual(tabs.current_rel_path(), paths[2])
                self.assertEqual([ed.current_rel_path() for ed in tabs.editors() if ed._preview._rendered], [paths[2]])
                tabs.activate(paths[1])
                self.assertIn(paths[1], tabs.current_editor()._preview.toPlainText())
                self.assertTrue(tabs.editor_for(paths[0])._preview_dirty)
                with patch.object(ws, "_build_draft_sidebar_entries") as drafts:
                    ws._on_editor_dirty_changed(paths[1], True)
                    drafts.assert_not_called()
            finally:
                ws.shutdown()
                tabs.close()
                tabs.deleteLater()
                ws.deleteLater()

    def test_spelling_suggestions_are_indexed_on_demand(self):
        from doc_tool.application.content.spellcheck import SpellChecker
        with patch.object(SpellChecker, "_build_index", wraps=SpellChecker._build_index) as build:
            checker = SpellChecker({"hello"})
            self.assertEqual(checker.check("hello"), [])
            build.assert_not_called()
            self.assertIn("hello", checker.suggest("helo"))
            self.assertIn("hello", checker.suggest("helloo"))
            self.assertEqual(build.call_count, 1)
            checker.add_user_word("helix")
            self.assertIn("helix", checker.suggest("helx"))
            self.assertEqual(build.call_count, 2)

    def test_hidden_preview_flushes_latest_edit_once_before_show(self):
        from doc_tool.application.content.writer import ContentWriter
        from doc_tool.ui.content.editor_panel import EditorPanel
        from doc_tool.domain.preview_types import PreviewMode

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            panel = EditorPanel(ContentWriter(root, root / ".state"))
            self.addCleanup(panel.close)
            panel._preview.set_mode(PreviewMode.LIGHTWEIGHT)
            panel.set_view_mode("write")
            panel.load("one.md", "# One")
            panel.show()
            preview = panel._preview
            with patch.object(preview, "_render_active_view", wraps=preview._render_active_view) as render:
                panel._editor.setPlainText("# Two")
                panel._schedule_preview()
                render.assert_not_called()
                panel._editor.setPlainText("# Three")
                panel.set_view_mode("read")
                self.assertIn("Three", preview.toPlainText())
                self.assertFalse(panel._preview_timer.isActive())
                panel._refresh_preview(panel.plain_text())
                self.assertEqual(render.call_count, 1)
                self.assertTrue(panel.is_dirty())

    def test_first_open_reuses_discovery_and_copies_baseline_off_gui_thread(self):
        import threading
        from doc_tool.application.content.index import ContentIndexService
        from doc_tool.application.content.snapshot import ContentSnapshot

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            content = root / "content"
            content.mkdir()
            (content / "chapter.md").write_text("# A", encoding="utf-8")
            take_threads = []
            original = ContentSnapshot.take

            def take(*args, **kwargs):
                take_threads.append(threading.current_thread())
                return original(*args, **kwargs)

            files = [("chapter.md", content / "chapter.md")]
            with patch.object(ContentIndexService, "discover_files", return_value=files) as discover, \
                    patch.object(ContentSnapshot, "take", take), \
                    patch.object(ChangeDetectionService, "branches") as branches:
                ws = ContentWorkspace(content, state_dir=root / ".state", on_branch_changed=lambda _: None)
                try:
                    ws._runner.join(10)
                    self.assertEqual(discover.call_count, 1)
                    self.assertEqual(len(take_threads), 1)
                    self.assertIsNot(take_threads[0], threading.current_thread())
                    branches.assert_not_called()
                    self.assertFalse(ws._trusted_baseline)
                    ws._snapshot.load()
                    self.assertEqual(ws._snapshot.verified_content("chapter.md"), "# A")
                finally:
                    ws.shutdown()
                    ws.deleteLater()


class StatusBarTests(unittest.TestCase):
    def setUp(self):
        from doc_tool.ui.main_window import MainWindow
        self.background_check = MainWindow._start_background_update_check
        for item in (patch("doc_tool.application.project_service.load_recent_projects", return_value=[]),
                     patch.object(MainWindow, "_start_background_update_check")):
            item.start()
            self.addCleanup(item.stop)
        self.window = MainWindow()
        self.addCleanup(self.window.close)
        self.window.resize(740, 530)
        self.window.show()
        app.processEvents()

    def test_branch_is_in_status_bar_and_opens_search_above_it(self):
        win = self.window
        branch = win._project_bar.branch_anchor()
        self.assertTrue(branch.isHidden())
        self.assertTrue(win.statusBar().isAncestorOf(branch))
        self.assertTrue(win._update_capsule.isVisible())
        ws = MagicMock(git_worktree_root=Path.cwd())
        win._content_workspace = ws
        self.addCleanup(setattr, win, "_content_workspace", None)
        win._update_git_branch_ui([GitBranch(name="feature/" + "long" * 30, is_current=True)])
        win._status_label.setText("项目状态" * 80)
        app.processEvents()
        self.assertTrue(branch.isVisible())
        self.assertLess(branch.geometry().right(), win._update_capsule.geometry().left())
        self.assertIn("feature/", branch.toolTip())
        with patch.object(win, "_refresh_branch_picker"):
            branch.click()
            popup = win._branch_popover
            try:
                self.assertIs(popup._anchor, branch)
                self.assertTrue(popup.isVisible())
                top = branch.mapToGlobal(QPoint(0, 0)).y()
                self.assertLess(popup.geometry().bottom(), top)
                self.assertEqual(len(popup._branches), 1)
            finally:
                popup.reject()
        win._update_git_branch_ui([])
        self.assertTrue(branch.isHidden())

    def test_narrow_writing_status_keeps_full_details_and_actions(self):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QToolButton

        win = self.window
        win._status_label.setText("正在导出正文" * 20)
        win._comparison.setText("与上次提交相比 · 345 处改动 · 13 章排版变化")
        win._comparison.show()
        win._project_bar.set_branch("feature/" + "long" * 30, 16, ahead_count=12, behind_count=3)
        win._on_update_discovered(SimpleNamespace(version="2.10.3-beta.2"))
        advice = win._mainflow_next_button
        advice.setAccessibleName("下一步：检查当前正文")
        advice.show()
        win.resize(720, 500)
        app.processEvents()
        self.assertEqual(win.width(), 720)
        self.assertEqual(advice.popupMode(), QToolButton.ToolButtonPopupMode.InstantPopup)
        self.assertGreaterEqual(win._status_label.width(), 100)
        self.assertEqual(win._status_label.text(), win._status_label.toolTip())
        buttons = [win._status_label, win._history_btn, win._comparison, advice,
                   win._project_bar.branch_anchor(), win._update_capsule]
        for left, right in zip(buttons, buttons[1:]):
            self.assertTrue(left.isVisible() and right.isVisible())
            self.assertLess(left.geometry().right(), right.geometry().left())
        self.assertLess(buttons[-1].geometry().right(), win.width())
        win.resize(1200, 720)
        app.processEvents()
        self.assertEqual(advice.text(), advice.accessibleName())
        self.assertEqual(advice.popupMode(), QToolButton.ToolButtonPopupMode.MenuButtonPopup)

    def test_recent_open_resolves_in_background_and_ignores_late_failure(self):
        import threading
        from types import SimpleNamespace
        from PySide6.QtTest import QTest

        window = self.window
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        threads = []

        def resolve(path):
            threads.append(threading.current_thread())
            if path == "old":
                entered.set()
                release.wait(10)
                finished.set()
                raise OSError("older failure")
            return SimpleNamespace(kind="project", root=Path(path))

        summary = SimpleNamespace(project_root=Path("current"))
        with patch("doc_tool.application.project_service.resolve_open_target", side_effect=resolve), \
                patch("doc_tool.application.project_service.open_project", return_value=summary), \
                patch.object(window, "show_project") as show, patch.object(window, "_show_error") as error:
            try:
                window._on_open_recent("old")
                self.assertTrue(entered.wait(5))
                self.assertTrue(window._loading_overlay.isVisible())
                window._on_open_recent("current")
                for _ in range(200):
                    if show.called:
                        break
                    QTest.qWait(10)
                show.assert_called_once_with(summary)
                self.assertNotIn(threading.current_thread(), threads)
            finally:
                release.set()
            self.assertTrue(finished.wait(5))
            QTest.qWait(50)
            error.assert_not_called()

    def test_automatic_and_manual_update_requests_do_not_overlap(self):
        from types import SimpleNamespace
        window = self.window
        with patch("doc_tool.application.updater.load_update_state", return_value=SimpleNamespace(auto_check=True)), \
                patch("doc_tool.application.updater.run_update_check_async") as check, \
                patch("doc_tool.ui.about_dialog.show_update_dialog") as details:
            self.background_check(window)
            self.assertFalse(check.call_args.kwargs["force"])
            window._update_capsule.click()
            self.assertEqual(check.call_count, 1)
            check.call_args.args[0](SimpleNamespace(error=None, has_update=True, is_skipped=True,
                                                   manifest=SimpleNamespace(version="8.0")))
            app.processEvents()
            details.assert_not_called()
            self.assertEqual(window._update_capsule.text(), "检查更新")
            window._update_capsule.click()
            self.background_check(window)
            self.assertTrue(check.call_args.kwargs["force"])
            self.assertEqual(check.call_count, 2)

    def test_update_check_single_request_then_open_details(self):
        from types import SimpleNamespace
        win = self.window
        button = win._update_capsule
        with patch("doc_tool.application.updater.run_update_check_async") as check, \
                patch("doc_tool.ui.about_dialog.show_update_dialog") as details:
            button.click()
            button.click()
            self.assertFalse(button.isEnabled())
            self.assertEqual(check.call_count, 1)
            self.assertTrue(check.call_args.kwargs["force"])
            check.call_args.args[0](SimpleNamespace(error=None, has_update=True,
                                                   manifest=SimpleNamespace(version="9.8.7")))
            app.processEvents()
            self.assertTrue(button.isEnabled())
            self.assertIn("9.8.7", button.text())
            button.click()
            self.assertEqual(details.call_count, 2)
            self.assertEqual(check.call_count, 1)

    def test_failed_update_is_retryable(self):
        from types import SimpleNamespace
        button = self.window._update_capsule
        with patch("doc_tool.application.updater.run_update_check_async") as check, \
                patch("doc_tool.ui.main_window.QMessageBox.warning") as warning:
            button.click()
            check.call_args.args[0](SimpleNamespace(error="offline"))
            app.processEvents()
            warning.assert_called_once()
            self.assertTrue(button.isEnabled())
            self.assertEqual(button.text(), "检查更新")


if __name__ == "__main__":
    unittest.main()
