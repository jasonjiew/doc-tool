# -*- coding: utf-8 -*-
"""Git UI 组件单元测试（无头模式运行）。"""

import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(SCRIPTS)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, HERE)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

# 确保 QApplication 单例存在
app = QApplication.instance()
if app is None:
    app = QApplication(["--platform", "offscreen"])

from doc_tool.application.content.changes import ChangeItem
from doc_tool.application.content.vcs_changes import GitBranch
from doc_tool.ui.content.branch_popover import BranchPopover, NewBranchDialog
from doc_tool.ui.content.searchable_picker import ENTRY_ROLE
from doc_tool.ui.content.git_commit_dialog import GitCommitDialog


class BranchUITests(unittest.TestCase):
    def test_new_branch_dialog_validation(self):
        existing = ["master", "dev", "feature/login"]
        dlg = NewBranchDialog("master", existing)

        # 初始状态
        self.assertFalse(dlg._create_btn.isEnabled())

        # 空格非法
        dlg._input.setText("feature with space")
        self.assertFalse(dlg._create_btn.isEnabled())
        self.assertIn("非法特殊字符", dlg._tip_label.text())

        # 重名校验
        dlg._input.setText("dev")
        self.assertFalse(dlg._create_btn.isEnabled())
        self.assertIn("已存在", dlg._tip_label.text())

        # 包含 .. 非法
        dlg._input.setText("feat..test")
        self.assertFalse(dlg._create_btn.isEnabled())
        self.assertIn("Git 命名规则", dlg._tip_label.text())

        # 合法分支名
        dlg._input.setText("feature/new-branch")
        self.assertTrue(dlg._create_btn.isEnabled())
        self.assertEqual(dlg._tip_label.text(), "")

    def test_branch_popover_filtering(self):
        branches = [
            GitBranch(name="master", is_current=True, uncommitted_count=3),
            GitBranch(name="feature/user-auth", is_current=False),
            GitBranch(name="bugfix/issue-42", is_current=False),
        ]
        popover = BranchPopover(branches)
        self.assertEqual(popover._proxy.rowCount(), 3)

        # 过滤
        popover._search_input.setText("user")
        self.assertEqual(popover._proxy.rowCount(), 1)
        item = popover._proxy.index(0, 0)
        b = item.data(ENTRY_ROLE).payload
        self.assertEqual(b.name, "feature/user-auth")

        # 清空过滤恢复全部
        popover._search_input.setText("")
        self.assertEqual(popover._proxy.rowCount(), 3)

    def test_refresh_keeps_search_selection_and_scroll(self):
        from PySide6.QtTest import QTest

        original = [GitBranch(name=f"origin/release/{i:02d}", is_remote=True) for i in range(30)]
        popup = BranchPopover(original)
        self.addCleanup(popup.close)
        popup.show_anchored(None)
        popup._search_input.setText("release/")
        popup._list_widget.setCurrentIndex(popup._proxy.index(20, 0))
        popup._list_widget.scrollTo(popup._proxy.index(16, 0))
        QTest.qWait(30)
        before = popup._list_widget.verticalScrollBar().value()
        self.assertGreater(before, 0)
        added = GitBranch(name="github/release/20", is_remote=True)
        popup.set_branches(original + [added])
        self.assertEqual(popup._search_input.text(), "release/")
        self.assertTrue(popup._search_input.hasFocus())
        entry = popup._list_widget.currentIndex().data(ENTRY_ROLE)
        self.assertEqual(entry.key, "refs/remotes/origin/release/20")
        self.assertGreaterEqual(popup._list_widget.verticalScrollBar().value(), before)

    def test_git_commit_dialog(self):
        items = [
            ChangeItem(rel_path="content/01.md", status="modified", baseline_rel_path="content/01.md"),
            ChangeItem(rel_path="content/02.md", status="added", baseline_rel_path="content/02.md"),
            ChangeItem(rel_path="content/03.md", status="deleted", baseline_rel_path="content/03.md"),
        ]
        dlg = GitCommitDialog(items, can_push=True)
        self.assertEqual(dlg._list_widget.count(), 3)
        self.assertTrue(dlg._commit_btn.isEnabled())
        self.assertIn("已选择 3 / 3 个改动文件", dlg._count_label.text())

        # 快捷前缀插入
        dlg._insert_prefix("docs:")
        self.assertTrue(dlg._msg_input.toPlainText().startswith("docs:"))

        # 取消全选
        dlg._select_all_cb.setChecked(False)
        self.assertFalse(dlg._commit_btn.isEnabled())
        self.assertIn("已选择 0 / 3 个改动文件", dlg._count_label.text())

        # 仅勾选一个
        dlg._list_widget.item(0).setCheckState(Qt.CheckState.Checked)
        self.assertTrue(dlg._commit_btn.isEnabled())
        self.assertIn("已选择 1 / 3 个改动文件", dlg._count_label.text())

    def test_remote_selection_retains_the_complete_ref(self):
        branches = [
            GitBranch("main", is_current=True),
            GitBranch("origin/release", is_remote=True),
            GitBranch("github/release", is_remote=True),
        ]
        popup = BranchPopover(branches)
        selected = []
        popup.branch_selected.connect(selected.append)
        popup._search_input.setText("github/release")
        popup._select(popup._proxy.index(0, 0))
        self.assertEqual(selected, ["refs/remotes/github/release"])

    def test_branch_popover_show_anchored_none(self):
        branches = [GitBranch(name="master", is_current=True)]
        popover = BranchPopover(branches)
        # 测试 anchor 为 None 或隐藏控件时的容错与居中定位
        popover.show_anchored(None)
        self.assertTrue(popover.isVisible())
        popover.close()

    def test_new_branch_dialog_html_escaping(self):
        # 分支名含 HTML 特殊字符
        dlg = NewBranchDialog("feat<custom&name>", ["master"])
        self.assertIsNotNone(dlg)

    def test_git_commit_dialog_ctrl_enter_shortcut(self):
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent

        items = [ChangeItem(rel_path="content/01.md", status="modified", baseline_rel_path="content/01.md")]
        dlg = GitCommitDialog(items)
        dlg._msg_input.setPlainText("feat: test commit")

        # 模拟在输入框中按 Ctrl+Enter
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        handled = dlg.eventFilter(dlg._msg_input, event)
        self.assertTrue(handled)
        self.assertEqual(dlg.commit_message, "feat: test commit")
        self.assertEqual(dlg.selected_paths, ["content/01.md"])

    def test_rename_branch_dialog_validation(self):
        from doc_tool.ui.content.branch_popover import RenameBranchDialog

        existing = ["main", "dev", "feature/login"]
        dlg = RenameBranchDialog("dev", existing)

        # 初始状态（名字未变）不能重命名
        self.assertFalse(dlg._confirm_btn.isEnabled())

        # 空格非法
        dlg._input.setText("dev with space")
        self.assertFalse(dlg._confirm_btn.isEnabled())

        # 重名校验
        dlg._input.setText("main")
        self.assertFalse(dlg._confirm_btn.isEnabled())
        self.assertIn("已存在", dlg._tip_label.text())

        # 合法新名字
        dlg._input.setText("dev-v2")
        self.assertTrue(dlg._confirm_btn.isEnabled())

    def test_branch_popover_tabs_and_signals(self):
        branches = [
            GitBranch(name="main", is_current=True, is_remote=False, ahead_count=1, behind_count=2),
            GitBranch(name="feature/login", is_current=False, is_remote=False),
            GitBranch(name="origin/main", is_current=False, is_remote=True),
            GitBranch(name="origin/feature/login", is_current=False, is_remote=True),
        ]
        popover = BranchPopover(branches)
        self.assertEqual(popover._proxy.rowCount(), 4)

        # 切换到「本地」Tab
        popover._on_tab_changed("local")
        self.assertEqual(popover._proxy.rowCount(), 2)
        for i in range(popover._proxy.rowCount()):
            b = popover._proxy.index(i, 0).data(ENTRY_ROLE).payload
            self.assertFalse(b.is_remote)

        # 切换到「远程」Tab
        popover._on_tab_changed("remote")
        self.assertEqual(popover._proxy.rowCount(), 2)
        for i in range(popover._proxy.rowCount()):
            b = popover._proxy.index(i, 0).data(ENTRY_ROLE).payload
            self.assertTrue(b.is_remote)

        # 切换回全部
        popover._on_tab_changed("all")
        self.assertEqual(popover._proxy.rowCount(), 4)

        # 动态更新 set_branches
        new_branches = [GitBranch(name="main", is_current=True)]
        popover.set_branches(new_branches)
        self.assertEqual(popover._proxy.rowCount(), 1)

        # 信号测试
        refreshed = []
        fetched = []
        popover.refresh_requested.connect(lambda: refreshed.append(True))
        popover.fetch_requested.connect(lambda: fetched.append(True))
        popover._refresh_btn.click()
        popover._fetch_btn.click()
        self.assertTrue(refreshed)
        self.assertTrue(fetched)

    def test_project_loading_overlay(self):
        from PySide6.QtWidgets import QWidget
        from doc_tool.ui.project_loading_overlay import ProjectLoadingOverlay

        parent = QWidget()
        parent.resize(800, 600)
        parent.show()
        overlay = ProjectLoadingOverlay(parent, dark=False)
        self.assertTrue(overlay.isHidden())

        # 启动
        overlay.start("TestProject", "正在解析配置…")
        self.assertFalse(overlay.isHidden())
        self.assertIn("TestProject", overlay._title_label.text())
        self.assertEqual(overlay._stage_label.text(), "正在解析配置…")

        # 更新阶段
        overlay.show_stage("正在构建索引…")
        self.assertEqual(overlay._stage_label.text(), "正在构建索引…")

        # 主题切换
        overlay.set_dark(True)
        self.assertTrue(overlay._dark)
        self.assertTrue(overlay._spinner._dark)

        # 父容器改变大小联动
        parent.resize(1024, 768)
        self.assertEqual(overlay.geometry().size(), parent.rect().size())

        # 结束
        finished_called = []
        overlay.finish(on_finished=lambda: finished_called.append(True))
        # 强制动画结束
        overlay._on_animation_finished()
        self.assertTrue(overlay.isHidden())
        self.assertTrue(finished_called)

    def test_remote_ref_head_filtered(self):
        import subprocess
        from pathlib import Path
        from doc_tool.application.content.vcs_changes import list_git_branches

        def mock_runner(cmd, **kwargs):
            cmd_str = " ".join(cmd)
            if "symbolic-ref" in cmd_str:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"main\n", stderr=b"")
            elif "refs/heads" in cmd_str:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"main|*|origin/main|ahead 1\n", stderr=b"")
            elif "refs/remotes" in cmd_str:
                # 模拟 Git 输出 refs/remotes/origin/HEAD 与 refs/remotes/origin/main
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=b"refs/remotes/origin/HEAD|origin\nrefs/remotes/origin/main|origin/main\n", stderr=b""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    def test_current_branch_pinned_first(self):
        branches = [
            GitBranch(name="z-feature", is_current=False),
            GitBranch(name="alpha", is_current=False),
            GitBranch(name="omega-current", is_current=True),
        ]
        popover = BranchPopover(branches)
        # 即使名称字母排在最后，当前分支应始终置顶到第 0 位
        first_item = popover._proxy.index(0, 0)
        b = first_item.data(ENTRY_ROLE).payload
        self.assertEqual(b.name, "omega-current")
        self.assertTrue(b.is_current)

    def test_search_to_create_ui_interaction(self):
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent

        branches = [GitBranch(name="main", is_current=True)]
        popover = BranchPopover(branches)

        created_branches = []
        popover.create_branch_requested.connect(lambda name: created_branches.append(name))

        # 输入不存在的分支名
        popover._search_input.setText("feature/new-card")
        self.assertIn("feature/new-card", popover._new_branch_btn.text())
        self.assertEqual(popover._proxy.rowCount(), 0)

        # 在输入框中按回车直接触发快捷创建
        enter_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        handled = popover.eventFilter(popover._search_input, enter_event)
        self.assertTrue(handled)
        self.assertEqual(created_branches, ["feature/new-card"])

    def test_new_branch_dialog_prefix_chips_and_base_branch(self):
        existing = ["main", "dev"]
        dlg = NewBranchDialog("main", existing, initial_name="my-work")
        self.assertEqual(dlg._input.text(), "my-work")
        self.assertEqual(dlg._base_combo.currentText(), "main")

        # 点击 feature/ 快捷前缀胶囊
        dlg._apply_prefix("feature/")
        self.assertEqual(dlg._input.text(), "feature/my-work")

        # 切换前缀为 fix/ 自动替换原有前缀
        dlg._apply_prefix("fix/")
        self.assertEqual(dlg._input.text(), "fix/my-work")

        # 切换基准分支
        dlg._base_combo.setCurrentText("dev")
        dlg._on_confirm()
        self.assertEqual(dlg.base_branch, "dev")
        self.assertEqual(dlg.branch_name, "fix/my-work")

    def test_project_bar_set_branch_with_sync_and_dropdown(self):
        from doc_tool.ui.project_bar import ProjectBar

        bar = ProjectBar()
        bar.set_branch("main", 3, ahead_count=2, behind_count=1)
        btn_text = bar._branch_btn.text()
        self.assertIn("main", btn_text)
        self.assertIn("↑2", btn_text)
        self.assertIn("↓1", btn_text)
        self.assertIn("(3)", btn_text)
        self.assertTrue(btn_text.endswith("▾"))




class WorktreeBranchProtectionTests(unittest.TestCase):
    """任务 3.2 / 3.3 / 3.4：隔离 Git 工作树的统一前检、串行保留恢复与多窗重载。"""

    def setUp(self):
        import tempfile
        self._tmp = Path(tempfile.mkdtemp(prefix="doc_tool_wt_branch_"))
        self._store_dir = self._tmp / "store"
        self._app = QApplication.instance() or QApplication([])

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _git(self, repo: Path, *args: str) -> str:
        import subprocess
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            check=True,
        )
        return proc.stdout.decode("utf-8", errors="replace").strip()

    def _init_repo_with_two_docs(self, name: str = "repo") -> tuple[Path, Path, Path]:
        repo = self._tmp / name
        repo.mkdir(parents=True, exist_ok=True)
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.name", "Tester")
        self._git(repo, "config", "user.email", "tester@example.com")
        (repo / ".gitignore").write_text(".state/\n", encoding="utf-8")

        def _make_doc(sub: str, doc_name: str, files: dict[str, str]) -> Path:
            root = repo / sub
            (root / "content").mkdir(parents=True, exist_ok=True)
            (root / "template").mkdir(parents=True, exist_ok=True)
            (root / "project.yml").write_text(
                f"schemaVersion: 2\ndocumentType: general\ndocumentName: {doc_name}\n"
                f"documentNo: DOC-{sub}\ndocumentVersion: '1.0'\n"
                f"contentRoot: content\ntemplatePath: template/template.docx\n",
                encoding="utf-8",
            )
            for rel, txt in files.items():
                fp = root / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(txt, encoding="utf-8")
            return root

        doc_a = _make_doc("req", "需求文档", {"content/1.md": "main-a-v1\n", "content/only-main.md": "main-only\n"})
        doc_b = _make_doc("design", "设计文档", {"content/d1.md": "main-b-v1\n"})
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "init main")
        self._git(repo, "checkout", "-b", "feature/v2")
        (doc_a / "content/1.md").write_text("feature-a-v2\n", encoding="utf-8")
        (doc_a / "content/only-main.md").unlink()
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "feature changes")
        self._git(repo, "checkout", "main")
        return repo, doc_a, doc_b

    def test_preflight_detects_two_docs_external_change_busy_and_invalid_or_occupied_target(self):
        from doc_tool.application.content.branch_preservation import inspect_worktree_switch

        repo, doc_a, doc_b = self._init_repo_with_two_docs()
        (doc_b / "content/d1.md").write_text("saved-change-on-b\n", encoding="utf-8")
        drafts = {str(doc_a): {"1.md": "unsaved-draft-on-a"}}
        labels = {str(doc_a.resolve()).casefold(): "需求文档", str(doc_b.resolve()).casefold(): "设计文档"}

        # 两个文档均有改动（A 草稿 + B 已保存改动）
        pf = inspect_worktree_switch(
            repo, "feature/v2", exact_local=True, drafts_by_project=drafts, project_labels=labels,
        )
        self.assertTrue(pf.can_proceed)
        self.assertEqual(pf.current_branch, "main")
        self.assertEqual(pf.draft_count, 1)
        self.assertEqual(pf.git_file_count, 1)
        self.assertIn("需求文档", pf.affected_documents)
        self.assertIn("设计文档", pf.affected_documents)

        # 任务占用阻断
        pf_busy = inspect_worktree_switch(repo, "feature/v2", exact_local=True, busy_reason="导出任务正在读取正文")
        self.assertFalse(pf_busy.can_proceed)
        self.assertIn("导出任务", pf_busy.block_reason)

        # 目标分支失效阻断
        pf_missing = inspect_worktree_switch(repo, "no-such-branch", exact_local=True)
        self.assertFalse(pf_missing.can_proceed)
        self.assertIn("已失效", pf_missing.block_reason)

        # 目标分支已被另一工作树检出阻断
        other_wt = self._tmp / "wt-other"
        self._git(repo, "worktree", "add", str(other_wt), "feature/v2")
        try:
            pf_occ = inspect_worktree_switch(repo, "feature/v2", exact_local=True)
            self.assertFalse(pf_occ.can_proceed)
            self.assertTrue(bool(pf_occ.target_occupied_by))
            self.assertIn("另一工作树", pf_occ.block_reason)
        finally:
            self._git(repo, "worktree", "remove", "--force", str(other_wt))

    def test_preserve_untracked_and_draft_then_switch_back_and_handle_restore_conflict(self):
        from doc_tool.application.content.branch_preservation import (
            BranchPreservationStore,
            preserve_and_switch_branch,
            restore_preservation_record,
        )

        repo, doc_a, doc_b = self._init_repo_with_two_docs()
        store = BranchPreservationStore(self._store_dir)
        (doc_b / "content/d1.md").write_text("main-b-edited\n", encoding="utf-8")
        untracked = doc_b / "content/new-note.md"
        untracked.write_bytes(b"untracked-note-body\n")
        drafts = {str(doc_a): {"1.md": "draft-only-on-main"}}

        res = preserve_and_switch_branch(
            repo, "feature/v2", exact_local=True, drafts_by_project=drafts, store=store,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.actual_branch, "feature/v2")
        self.assertIsNotNone(res.preserved_record)
        rec = res.preserved_record
        self.assertEqual(rec.source_branch, "main")
        self.assertIn("design/content/new-note.md", rec.untracked_files)
        self.assertFalse(untracked.exists())

        # 在错误分支上尝试恢复必须被拒绝，且保留记录不丢失
        wrong = restore_preservation_record(repo, rec.record_id, store=store)
        self.assertFalse(wrong.ok)
        self.assertIn("main", wrong.error)
        self.assertEqual(store.get_record(repo, rec.record_id).status, "preserved")

        # 切回 main 并制造冲突：恢复必须报告冲突且保留原记录不丢失
        res_back = preserve_and_switch_branch(repo, "main", exact_local=True, store=store)
        self.assertTrue(res_back.ok)
        (doc_b / "content/d1.md").write_text("conflicting-main-change\n", encoding="utf-8")
        self._git(repo, "add", "design/content/d1.md")
        self._git(repo, "commit", "-m", "conflicting commit")

        conflict = restore_preservation_record(repo, rec.record_id, store=store)
        self.assertFalse(conflict.ok)
        self.assertTrue(conflict.conflict_files)
        self.assertEqual(store.get_record(repo, rec.record_id).status, "conflict")

        # 回退冲突提交后再次按同一记录恢复：tracked、untracked 与草稿均完整恢复
        self._git(repo, "reset", "--hard", "HEAD~1")
        ok_restore = restore_preservation_record(repo, rec.record_id, store=store)
        self.assertTrue(ok_restore.ok, ok_restore.error)
        self.assertEqual((doc_b / "content/d1.md").read_text(encoding="utf-8"), "main-b-edited\n")
        self.assertEqual(untracked.read_text(encoding="utf-8"), "untracked-note-body\n")
        self.assertEqual(ok_restore.restored_drafts[str(doc_a)]["1.md"], "draft-only-on-main")
        self.assertEqual(store.get_record(repo, rec.record_id).status, "restored")

    def test_checkout_failure_keeps_preserved_record_recoverable_and_serial_lock_blocks_overlap(self):
        from doc_tool.application.content.branch_preservation import (
            BranchPreservationStore,
            get_worktree_lock,
            preserve_and_switch_branch,
        )

        repo, doc_a, doc_b = self._init_repo_with_two_docs()
        store = BranchPreservationStore(self._store_dir)
        (doc_b / "content/d1.md").write_text("before-failed-checkout\n", encoding="utf-8")

        # 模拟工作树串行锁被占用
        lock = get_worktree_lock(repo)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            busy_res = preserve_and_switch_branch(repo, "feature/v2", exact_local=True, store=store)
            self.assertFalse(busy_res.ok)
            self.assertTrue(busy_res.worktree_busy)
        finally:
            lock.release()

        from unittest.mock import patch
        # 模拟保留完成后检出失败：返回实际分支并保留对应记录可找回
        with patch(
            "doc_tool.application.content.branch_preservation.switch_git_branch",
            return_value=(False, "simulated checkout failure"),
        ):
            failed = preserve_and_switch_branch(
                repo, "feature/v2", exact_local=True,
                drafts_by_project={str(doc_a): {"1.md": "draft-kept"}},
                store=store,
            )
        self.assertFalse(failed.ok)
        self.assertEqual(failed.actual_branch, "main")
        self.assertIsNotNone(failed.preserved_record)
        saved = store.get_record(repo, failed.preserved_record.record_id)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.drafts[str(doc_a)]["1.md"], "draft-kept")

    def test_multi_window_reload_on_same_worktree_and_missing_doc_leaves_other_worktree_untouched(self):
        import time
        from doc_tool.application.project_service import open_project
        from doc_tool.ui.main_window import MainWindow
        from doc_tool.ui.window_registry import WindowRegistry
        from doc_tool.ui.workbench_context import ArchivedDocumentSession

        repo1, doc_a, doc_b = self._init_repo_with_two_docs("repo1")
        repo2, doc_other, _ = self._init_repo_with_two_docs("repo2")

        # 在 feature/v2 上移除 doc_b 清单以覆盖“目标分支缺少文档”
        self._git(repo1, "checkout", "feature/v2")
        (doc_b / "project.yml").unlink()
        self._git(repo1, "add", "-A")
        self._git(repo1, "commit", "-m", "remove design manifest on feature")
        self._git(repo1, "checkout", "main")

        registry = WindowRegistry()
        w1 = MainWindow(window_registry=registry)
        w2 = MainWindow(window_registry=registry)
        w_other = MainWindow(window_registry=registry)
        for w in (w1, w2, w_other):
            registry.register(w)

        def _wait_ready(win):
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                self._app.processEvents()
                if win._content_workspace is not None and win._content_workspace.is_index_ready():
                    return
                time.sleep(0.02)
            self.fail("workspace not ready")

        w1.show_project(open_project(str(doc_a)))
        w2.show_project(open_project(str(doc_b)))
        w_other.show_project(open_project(str(doc_other)))
        for w in (w1, w2, w_other):
            _wait_ready(w)

        w1._content_workspace.open_file("1.md")
        w1._content_workspace.open_file("only-main.md")
        w_other._content_workspace.open_file("1.md")
        other_text_before = w_other._content_workspace.tabs_host.editor_for("1.md").plain_text()

        # 同步切到 feature/v2 并触发同工作树窗口重载（跳过异步遮罩直接验证重载契约）
        self._git(repo1, "checkout", "feature/v2")
        registry.sessions.park(ArchivedDocumentSession(
            project_root=str(doc_a), git_worktree_root=repo1, branch_name="main",
        ))
        registry.sessions.mark_worktree_branch_changed(repo1, "feature/v2")
        for w in w1._worktree_windows(repo1):
            w._reload_after_worktree_branch_switch("feature/v2")
        for _ in range(10):
            self._app.processEvents()
            time.sleep(0.02)

        # w1：内容已重载为 feature-a-v2，only-main.md 缺失章节已安全关闭
        self.assertEqual(
            w1._content_workspace.tabs_host.editor_for("1.md").plain_text(),
            "feature-a-v2\n",
        )
        self.assertIsNone(w1._content_workspace.tabs_host.editor_for("only-main.md"))
        # w2：目标分支缺少文档清单，进入可导航缺失说明而不崩溃
        self.assertEqual(getattr(w2, "_document_missing_on_branch", ""), "feature/v2")
        self.assertIn("不存在", w2._status_label.text())
        # 归档会话已标待校准
        self.assertTrue(registry.sessions.get(doc_a).needs_branch_sync)
        # 不同工作树窗口 w_other 完全未受影响
        self.assertEqual(
            w_other._content_workspace.tabs_host.editor_for("1.md").plain_text(),
            other_text_before,
        )
        for w in (w1, w2, w_other):
            w.close()




class SidebarChangesAndCentralDiffTests(unittest.TestCase):
    """4.1/4.2：顶栏改动进侧栏三分组、范围切换、中央只读 Diff 标签页与拉取预检。"""

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
        return proc

    def _init_repo_with_two_docs(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.name", "Test")
        self._git(repo, "config", "user.email", "test@example.com")

        doc_a = repo / "req"
        (doc_a / "content").mkdir(parents=True)
        (doc_a / "project.yml").write_text(
            "schemaVersion: 2\ndocumentType: general\ndocumentName: 需求文档\n",
            encoding="utf-8",
        )
        (doc_a / "content" / "1.md").write_text("# 第一章\n原文A1\n", encoding="utf-8")
        (doc_a / "content" / "2.md").write_text("# 第二章\n原文A2\n", encoding="utf-8")

        doc_b = repo / "design"
        (doc_b / "content").mkdir(parents=True)
        (doc_b / "project.yml").write_text(
            "schemaVersion: 2\ndocumentType: general\ndocumentName: 详细设计\n",
            encoding="utf-8",
        )
        (doc_b / "content" / "d1.md").write_text("# 设计一\n原文B1\n", encoding="utf-8")

        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "init two docs")
        return repo, doc_a, doc_b

    def test_sidebar_three_groups_scope_toggle_and_central_diff_esc_return(self):
        import time
        from doc_tool.application.project_service import open_project
        from doc_tool.ui.content.diff_tab import DiffTabWidget
        from doc_tool.ui.main_window import MainWindow
        from doc_tool.ui.window_registry import WindowRegistry

        repo, doc_a, doc_b = self._init_repo_with_two_docs()
        # 制造 3 类改动 + .state/ 噪声
        (doc_a / "content" / "2.md").write_text("# 第二章\n已保存修改A2\n", encoding="utf-8")
        (doc_b / "content" / "d1.md").write_text("# 设计一\n其他文档修改B1\n", encoding="utf-8")
        (doc_a / ".state").mkdir(exist_ok=True)
        (doc_a / ".state" / "noise.json").write_text("{}", encoding="utf-8")

        registry = WindowRegistry()
        from doc_tool.application.content.unsaved import UnsavedChoice
        win = MainWindow(window_registry=registry, unsaved_resolver=lambda *_: UnsavedChoice.DISCARD)
        registry.register(win)
        win.show()
        win.show_project(open_project(str(doc_a)))

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            self._app.processEvents()
            if win._content_workspace is not None and win._content_workspace.is_index_ready():
                break
            time.sleep(0.02)
        self.assertTrue(win._content_workspace.is_index_ready())

        ws = win._content_workspace
        # 在编辑器打开 1.md 并写入未保存草稿
        ws.open_file("1.md")
        ed1 = ws.tabs_host.editor_for("1.md")
        self.assertIsNotNone(ed1)
        ed1._editor.setPlainText("# 第一章\n未保存草稿内容\n")
        self.assertTrue(ed1.is_dirty())

        # 点击顶栏「改动」：左侧改动侧栏展示，底部工具面板保持隐藏
        self.assertFalse(win._panels_dock.isVisible())
        win._show_document_changes()
        self._app.processEvents()
        self.assertTrue(win._changes_dock.isVisible())
        self.assertFalse(win._panels_dock.isVisible())

        panel = ws._changes_panel
        self.assertTrue(panel._sidebar_mode)
        self.assertEqual(panel.scope(), "current")

        # 核对 3 个分组清晰隔离且排除 .state/
        draft_keys = [e.key for e in panel._draft_entries]
        current_paths = [e.repo_rel_path for e in panel._current_entries]
        other_paths = [e.repo_rel_path for e in panel._other_worktree_entries]
        self.assertIn("draft:1.md", draft_keys)
        self.assertIn("req/content/2.md", current_paths)
        self.assertIn("design/content/d1.md", other_paths)
        self.assertFalse(any(".state" in p for p in current_paths + other_paths))

        # 默认当前文档范围仅勾选当前文档待提交项，不含草稿、不含其他文档
        self.assertEqual(panel.checked_commit_paths(), ["2.md"])

        # 显式切换至「整个工作树」范围并勾选其他文档文件
        panel.set_scope("worktree")
        self.assertEqual(panel.scope(), "worktree")
        self.assertEqual(panel.checked_commit_paths(), ["req/content/2.md"])
        self.assertTrue(panel.set_entry_checked("wt:design/content/d1.md", True))
        self.assertEqual(
            set(panel.checked_commit_paths()),
            {"req/content/2.md", "design/content/d1.md"},
        )

        # 单击文件在中央 TabsHost 打开只读差异对比标签页，切换 Unified / Side-by-Side，Esc 关闭回到原写作章 1.md
        self.assertTrue(panel.select_and_open_diff("doc:req/content/2.md"))
        diff_tab = ws.tabs_host.current_diff_tab()
        self.assertIsInstance(diff_tab, DiffTabWidget)
        self.assertEqual(diff_tab.mode(), "unified")
        self.assertIn("-原文A2", diff_tab.unified_text())
        self.assertIn("+已保存修改A2", diff_tab.unified_text())

        diff_tab.set_mode("side_by_side")
        self.assertEqual(diff_tab.mode(), "side_by_side")
        old_s, new_s = diff_tab.side_texts()
        self.assertIn("原文A2", old_s)
        self.assertIn("已保存修改A2", new_s)

        # 深浅主题切换透传到 DiffTabWidget
        ws.set_dark(True)
        self.assertTrue(diff_tab._dark)
        ws.set_dark(False)
        self.assertFalse(diff_tab._dark)

        # 触发 Esc 关闭信号返回原写作标签 1.md（不弹未保存提示）
        diff_tab.close_requested.emit()
        self._app.processEvents()
        self.assertIsNone(ws.tabs_host.current_diff_tab())
        self.assertEqual(ws.tabs_host.current_rel_path(), "1.md")

        # 关闭窗口后等待已发出的只读 Git 请求结束，避免 Windows 删除临时仓时仍被占用。
        from doc_tool.ui.operation_loading_overlay import AsyncOperationWorker
        self.assertTrue(win.close())
        if ws._review_worker is not None:
            ws._review_worker.shutdown(wait=True)
        for worker in self._app.findChildren(AsyncOperationWorker):
            self.assertTrue(worker.wait(10000))


if __name__ == "__main__":
    unittest.main()
