# -*- coding: utf-8 -*-
"""多窗口项目状态隔离自动测试（Qt offscreen）。

覆盖需求第八条核心场景：
- Window A 打开 Project A，Window B 打开 Project B：状态完全隔离
- A 修改 Markdown，B 不出现 dirty / Git 变化不串窗口
- 两个项目属于同一 Git Repository / 不同 Repository / 一个 Git 一个无版本控制
- 关闭 Window A 不影响 Window B；注册表不残留已关闭窗口
- 同一项目重复打开 → 激活已有窗口（不产生第二个可写窗口）
- draft / session / watcher / timer 等 per-window 资源隔离
"""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# scripts/tests/ -> scripts/ -> doc-tool/
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(SCRIPTS)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, HERE)

# 自包含：脱离 launcher 环境也能找到 .vendor 里的 PySide6
VENDOR = Path(REPO_ROOT) / ".vendor" / "site-packages"
if VENDOR.is_dir():
    sys.path.insert(0, str(VENDOR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PySide6.QtWidgets import QApplication  # noqa: E402

from doc_tool.application.content.vcs_changes import clear_vcs_cache  # noqa: E402
from doc_tool.application.project_service import open_project  # noqa: E402
from doc_tool.ui.window_registry import WindowRegistry  # noqa: E402

PROJECT_YML = (
    "schemaVersion: 1\n"
    "documentType: general\n"
    "documentNo: TEST-001\n"
    "documentName: {name}\n"
    "documentVersion: 1.0.0\n"
    "paths:\n"
    "  contentRoot: content\n"
    "  assetRoot: assets\n"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git"] + list(args), cwd=str(repo), capture_output=True, check=True
    )


def init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")


def make_project(root: Path, name: str, files: dict) -> Path:
    """在 root 下创建文档项目，返回项目根。"""
    project = root / name
    for rel, text in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (project / "project.yml").write_text(
        PROJECT_YML.format(name=name), encoding="utf-8"
    )
    return project


def commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def wait_index(ws, timeout: float = 15.0) -> bool:
    """轮询事件循环直到内容索引就绪（索引在后台线程构建）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if ws is not None and ws.is_index_ready():
            return True
        time.sleep(0.02)
    return bool(ws is not None and ws.is_index_ready())


class BaseWindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        clear_vcs_cache()
        # Windows CI 的 TEMP 可能是 8.3 短名（如 C:\Users\RUNNER~1\...），
        # 夹具先解析为规范长路径，避免与 resolve() 后的业务路径比对失配。
        self._tmp = Path(tempfile.mkdtemp(prefix="doctool-mw-")).resolve()
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.registry = WindowRegistry()

    def _factory(self):
        from doc_tool.ui.main_window import MainWindow

        def factory():
            window = MainWindow(
                window_registry=self.registry, window_factory=factory
            )
            self.registry.register(window)
            return window

        return factory


class WindowRegistryTests(BaseWindowCase):
    def test_register_unregister_and_count(self):
        factory = self._factory()
        w1 = factory()
        w2 = factory()
        self.assertEqual(self.registry.count(), 2)
        self.registry.unregister(w1)
        self.assertEqual(self.registry.count(), 1)
        self.registry.unregister(w2)
        self.assertEqual(self.registry.count(), 0)

    def test_strong_references_prevent_gc(self):
        factory = self._factory()
        w1 = factory()
        del w1
        gc.collect()
        # 注册表持有强引用：窗口不应被 GC 回收
        self.assertEqual(self.registry.count(), 1)
        self.assertIsNotNone(self.registry.primary())

    def test_window_for_project_resolve_normalization(self):
        project = self._tmp / "proj"
        (project / "content").mkdir(parents=True)
        (project / "content" / "a.md").write_text("a", encoding="utf-8")
        (project / "project.yml").write_text(
            PROJECT_YML.format(name="P"), encoding="utf-8"
        )
        factory = self._factory()
        w = factory()
        w.show_project(open_project(str(project)))
        QApplication.processEvents()
        # str/Path 与相对路径归一化后都能命中
        self.assertIs(self.registry.window_for_project(str(project)), w)
        self.assertIs(self.registry.window_for_project(project), w)
        # 未打开的项目 → None
        other = self._tmp / "not_open"
        self.assertIsNone(self.registry.window_for_project(other))

    def test_closed_window_removed_from_registry(self):
        project = self._tmp / "proj"
        (project / "content").mkdir(parents=True)
        (project / "content" / "a.md").write_text("a", encoding="utf-8")
        (project / "project.yml").write_text(
            PROJECT_YML.format(name="P"), encoding="utf-8"
        )
        factory = self._factory()
        w = factory()
        w.show_project(open_project(str(project)))
        QApplication.processEvents()
        self.assertIs(self.registry.window_for_project(project), w)
        w.close()
        QApplication.processEvents()
        self.assertEqual(self.registry.count(), 0)
        self.assertIsNone(self.registry.window_for_project(project))


class MultiWindowIsolationTests(BaseWindowCase):
    def _open_in_window(self, window, project_root: Path):
        window.show_project(open_project(str(project_root)))
        window.show()
        QApplication.processEvents()
        workspace = window._content_workspace
        self.assertTrue(
            wait_index(workspace), "内容索引未就绪：{0}".format(project_root)
        )
        return workspace

    def test_two_windows_two_projects_same_repo_fully_isolated(self):
        """同一 Git 仓库下两个项目：A 的改动不出现在 B（status/source/chapters）。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {
            "content/3.7.28 客户管理.md": "# 3.7.28 客户管理\nok",
        })
        pb = make_project(repo, "proj_b", {
            "content/4.7.28 设备管理.md": "# 4.7.28 设备管理\nok",
        })
        commit_all(repo, "init")

        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)
        self.assertIsNot(wsA, wsB)

        # A 修改 Markdown + 新建未跟踪文件 + 修改 project.yml
        (pa / "content/3.7.28 客户管理.md").write_text(
            "# 3.7.28 客户管理\nchanged", encoding="utf-8"
        )
        (pa / "content/untracked.md").write_text("u", encoding="utf-8")
        (pa / "project.yml").write_text(
            PROJECT_YML.format(name="A改"), encoding="utf-8"
        )
        clear_vcs_cache()

        status_a = wsA._status_map()
        status_b = wsB._status_map()
        # A 看到自己的变化
        self.assertEqual(status_a["3.7.28 客户管理.md"], "modified")
        self.assertEqual(status_a["untracked.md"], "added")
        self.assertEqual(status_a["project.yml"], "modified")
        self.assertEqual(wsA.change_source(), "git")
        # B 完全不受影响
        self.assertEqual(status_b, {})
        self.assertEqual(wsB.change_source(), "git")
        # A 的 Git 变化不能出现在 B
        for rel in status_a:
            self.assertNotIn(rel, status_b)
        # 章节级输出只属于 A
        chapters_a = wsA.changed_chapters()
        self.assertEqual(
            [(c.chapter_id, c.title, c.change_type) for c in chapters_a
             if c.path != "project.yml"],
            [("3.7.28", "客户管理", "modified"), ("", "untracked", "added")],
        )
        self.assertEqual(wsB.changed_chapters(), [])

    def test_dirty_editor_state_does_not_cross_windows(self):
        """A 的编辑器脏状态不影响 B：B 没有 A 的文件标签，保存操作各写各的。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "# A\nok"})
        pb = make_project(repo, "proj_b", {"content/b.md": "# B\nok"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)

        wsA.open_file("a.md")
        editor_a = wsA.tabs_host.editor_for("a.md")
        self.assertIsNotNone(editor_a)
        editor_a._editor.setPlainText("# A\nmodified in A")
        self.assertTrue(editor_a.is_dirty())

        # B 没有 A 的文件标签，也没有 dirty
        from doc_tool.application.content.unsaved import collect_unsaved

        self.assertIsNone(wsB.tabs_host.editor_for("a.md"))
        self.assertEqual(wsB.tabs_host.open_rel_paths(), ["b.md"])
        self.assertEqual(wsB.current_editor().view_mode(), "read")
        self.assertEqual(collect_unsaved(wsB.tabs_host.editors()), [])

        # A 保存只写 A 的项目
        self.assertTrue(editor_a.save())
        self.assertEqual(
            (pa / "content/a.md").read_text(encoding="utf-8"), "# A\nmodified in A"
        )
        self.assertEqual(
            (pb / "content/b.md").read_text(encoding="utf-8"), "# B\nok"
        )

    def test_two_projects_in_different_repos(self):
        repo_a = self._tmp / "repo_a"
        repo_b = self._tmp / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        init_repo(repo_a)
        init_repo(repo_b)
        pa = make_project(repo_a, "proj_a", {"content/a.md": "a"})
        pb = make_project(repo_b, "proj_b", {"content/b.md": "b"})
        commit_all(repo_a, "init")
        commit_all(repo_b, "init")
        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)
        (pa / "content/a.md").write_text("a2", encoding="utf-8")
        (pb / "content/b.md").write_text("b2", encoding="utf-8")
        clear_vcs_cache()
        self.assertEqual(wsA._status_map(), {"a.md": "modified"})
        self.assertEqual(wsB._status_map(), {"b.md": "modified"})

    def test_git_project_and_no_vcs_project(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        commit_all(repo, "init")
        # 无版本控制项目（独立目录，无 .git/.svn）
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "b"})
        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)
        (pa / "content/a.md").write_text("a2", encoding="utf-8")
        (pb / "content/b.md").write_text("b2", encoding="utf-8")
        clear_vcs_cache()
        # A：Git 来源；B：本地快照兜底
        self.assertEqual(wsA._status_map(), {"a.md": "modified"})
        self.assertEqual(wsA.change_source(), "git")
        status_b = wsB._status_map()
        self.assertEqual(status_b, {"b.md": "modified"})
        self.assertEqual(wsB.change_source(), "local")

    def test_asset_change_marks_only_referencing_window(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {
            "content/3.7.28 客户管理.md": (
                "# 3.7.28 客户管理\nok\n\n![x](../assets/images/a.png)\n"
            ),
        })
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")
        (pa / "assets/images").mkdir(parents=True, exist_ok=True)
        (pa / "assets/images/a.png").write_bytes(b"\x89PNG")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "asset")
        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)
        (pa / "assets/images/a.png").write_bytes(b"\x89PNG2")
        clear_vcs_cache()
        status_a = wsA._status_map()
        # A：资源变化反查引用章节 → 章节标 modified
        self.assertEqual(status_a.get("3.7.28 客户管理.md"), "modified")
        # B：不受影响
        self.assertEqual(wsB._status_map(), {})

    def test_close_window_a_keeps_window_b_alive(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        wB = factory()
        self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)

        wA.close()
        QApplication.processEvents()
        self.assertEqual(self.registry.count(), 1)
        self.assertFalse(wA._closed is False)  # A 已标记关闭
        self.assertTrue(wB._closed is False)
        self.assertIsNotNone(wB._content_workspace)
        # B 仍可正常操作
        (pb / "content/b.md").write_text("b2", encoding="utf-8")
        clear_vcs_cache()
        self.assertEqual(wsB._status_map(), {"b.md": "modified"})
        wB.close()

    def test_switching_theme_updates_open_windows_and_new_chapter_previews(self):
        from doc_tool.ui.styles import apply_theme

        self.addCleanup(apply_theme, self.app, False)
        apply_theme(self.app, False)
        a = make_project(self._tmp, "theme-a", {"content/a.md": "# A"})
        b = make_project(self._tmp, "theme-b", {"content/b.md": "# B"})
        factory = self._factory()
        first, second = factory(), factory()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        wa = self._open_in_window(first, a)
        wb = self._open_in_window(second, b)
        wa.tabs_host.open_file("a.md", "# A")
        active = wa.tabs_host.current_editor()
        first._toggle_theme()
        self.assertTrue(first._dark)
        self.assertTrue(second._dark)
        self.assertTrue(active._preview._is_dark)
        wb.tabs_host.open_file("b.md", "# B")
        self.assertTrue(wb.tabs_host.current_editor()._preview._is_dark)

    def test_document_picker_discards_outdated_open_completion(self):
        from threading import Event
        from types import SimpleNamespace
        from unittest.mock import patch
        from PySide6.QtTest import QTest

        window = self._factory()()
        self.addCleanup(window.close)
        started, release = Event(), Event()
        first = self._tmp / "older"
        second = self._tmp / "latest"
        shown = []
        window.show_project = lambda summary: shown.append(summary.project_root)

        def load(path):
            root = Path(path)
            if root == first:
                started.set()
                release.wait(5)
            return SimpleNamespace(project_root=root)

        with patch("doc_tool.application.project_service.open_project", side_effect=load):
            window._open_document_choice(str(first), False)
            self.assertTrue(started.wait(2))
            window._open_document_choice(str(second), False)
            try:
                for _ in range(100):
                    if shown:
                        break
                    QTest.qWait(20)
                self.assertEqual(shown, [second])
            finally:
                release.set()
            QTest.qWait(100)
            self.assertEqual(shown, [second])

    def test_document_picker_keeps_same_titles_and_missing_recent_records(self):
        from unittest.mock import patch
        from doc_tool.application.project_service import RecentEntry
        from doc_tool.ui.content.document_picker import _scan_documents

        first = make_project(self._tmp, "same-title", {"content/general/a.md": "# A"})
        second = make_project(self._tmp / "elsewhere", "same-title", {"content/general/b.md": "# B"})
        missing = self._tmp / "offline"
        with patch(
            "doc_tool.ui.content.document_picker.load_recent_projects",
            return_value=[RecentEntry(str(first), "recent"), RecentEntry(str(missing), "offline")],
        ):
            choices = _scan_documents([str(first), str(second), str(first / ".")])
        self.assertEqual(len(choices), 3)
        self.assertEqual(sum(item.title == "same-title" for item in choices), 2)
        self.assertEqual({item.path for item in choices if item.available}, {str(first), str(second)})
        offline = next(item for item in choices if not item.available)
        self.assertEqual(offline.path, str(missing))

    def test_late_export_progress_does_not_repaint_another_project(self):
        from queue import SimpleQueue
        from types import SimpleNamespace
        from unittest.mock import Mock

        window = self._factory()()
        self.addCleanup(window.close)
        first = self._tmp / "previous"
        current = self._tmp / "current"
        window._project_summary = SimpleNamespace(project_root=current)
        window._export_progress_queue = SimpleQueue()
        window._refresh_export_results = Mock()
        window._export_progress_queue.put(SimpleNamespace(projectRoot=str(first)))
        window._drain_export_progress()
        window._refresh_export_results.assert_not_called()
        report = SimpleNamespace(projectRoot=str(current))
        window._export_progress_queue.put(report)
        window._drain_export_progress()
        window._refresh_export_results.assert_called_once_with(report)

    def test_duplicate_project_open_activates_existing_window(self):
        """同一项目重复打开：复用已有窗口，不产生第二个可写窗口。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        wB = factory()
        self._open_in_window(wA, pa)
        before = self.registry.count()  # = 2（A + B）

        # 从 A 再次「在新窗口打开」同一项目 → 激活已有窗口，窗口数不变
        wA._open_project_in_new_window(str(pa))
        QApplication.processEvents()
        self.assertEqual(self.registry.count(), before)
        # 从另一个窗口 B 打开同一项目 → 激活 A，不新建
        wB._open_project_in_new_window(str(pa))
        QApplication.processEvents()
        self.assertEqual(self.registry.count(), before)
        self.assertIsNone(wB._project_summary)  # B 未加载任何项目

    def test_open_project_in_new_window_creates_window(self):
        """新项目在新窗口打开：注册表新增窗口并加载项目。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        self._open_in_window(wA, pa)
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")

        self.addCleanup(self._close_open_windows)
        wA._open_project_in_new_window(str(pb))
        QApplication.processEvents()
        self.assertEqual(self.registry.count(), 2)
        new_windows = [w for w in self.registry.windows() if w is not wA]
        self.assertEqual(len(new_windows), 1)
        self.assertIsNotNone(new_windows[0]._project_summary)
        self.assertEqual(
            new_windows[0]._project_summary.project_root.resolve(),
            pb.resolve(),
        )

    def _close_open_windows(self):
        from doc_tool.ui.operation_loading_overlay import AsyncOperationWorker
        for window in list(self.registry.windows()):
            window.close()
        # 测试进程不进入 app.exec()，退出时不会触发 aboutToQuit 的收尾。
        for worker in self.app.findChildren(AsyncOperationWorker):
            self.assertTrue(worker.wait(10000))
        QApplication.processEvents()

    def test_on_open_recent_opens_in_new_window(self):
        """最近项目点击：在新窗口打开，不在当前窗口切换项目。

        菜单「最近打开」与空状态「最近项目」按钮都经 _on_open_recent，
        行为应与「在新窗口打开项目」一致：新项目进新窗口，当前窗口
        保留原项目；同一项目重复点击则激活已有窗口、不新建。
        """
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        self._open_in_window(wA, pa)
        self.addCleanup(self._close_open_windows)
        before = self.registry.count()  # = 1（只有 A）

        # 点击另一个项目的最近条目 → 新窗口打开，A 保留原项目
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")
        wA._on_open_recent(str(pb))
        deadline = time.monotonic() + 10
        while self.registry.count() == before and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        self.assertEqual(self.registry.count(), before + 1)
        # 当前窗口 A 的项目保持不变
        self.assertEqual(
            wA._project_summary.project_root.resolve(), pa.resolve()
        )
        new_windows = [w for w in self.registry.windows() if w is not wA]
        self.assertEqual(len(new_windows), 1)
        self.assertEqual(
            new_windows[0]._project_summary.project_root.resolve(),
            pb.resolve(),
        )

        # 重复点击当前窗口已打开的项目 → 不新建窗口
        wA._on_open_recent(str(pa))
        deadline = time.monotonic() + 10
        while wA.statusBar().currentMessage() == "正在打开文档…" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        self.assertNotEqual(wA.statusBar().currentMessage(), "正在打开文档…")
        self.assertEqual(self.registry.count(), before + 1)

    def test_session_drafts_autosave_stores_are_per_project(self):
        """draft/session/autosave 的 state_dir 按项目隔离。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "# A\nok"})
        pb = make_project(repo, "proj_b", {"content/b.md": "# B\nok"})
        commit_all(repo, "init")
        factory = self._factory()
        wA = factory()
        wB = factory()
        wsA = self._open_in_window(wA, pa)
        wsB = self._open_in_window(wB, pb)

        # A 写草稿
        wsA.tabs_host.open_file("a.md", "# A\nok")
        editor = wsA.tabs_host.editor_for("a.md")
        editor._editor.setPlainText("# A\n草稿内容")
        editor._write_draft()
        # B 不应读到 A 的草稿
        wsB.tabs_host.open_file("b.md", "# B\nok")
        self.assertIsNone(wsB._autosave.read("a.md"))
        self.assertIsNotNone(wsA._autosave.read("a.md"))
        # session store 路径不同
        self.assertNotEqual(
            str(wsA.session_store().file), str(wsB.session_store().file)
        )
        self.assertNotEqual(
            str(wsA._autosave.drafts_dir), str(wsB._autosave.drafts_dir)
        )
        # 保存全部只影响各自项目
        self.assertEqual(wsB.tabs_host.save_all(), [])
        self.assertEqual(
            (pb / "content/b.md").read_text(encoding="utf-8"), "# B\nok"
        )


class WorkspaceStateIsolationTests(BaseWindowCase):
    """两个 ContentWorkspace 实例（模拟两个窗口）的状态完全隔离。"""

    def _workspace(self, project_root: Path):
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            project_root / "content",
            project_root=project_root,
            state_dir=project_root / ".state",
        )
        self.assertTrue(wait_index(ws))
        return ws

    def test_workspaces_do_not_share_index_or_status(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")
        wsA = self._workspace(pa)
        wsB = self._workspace(pb)
        self.assertIsNot(wsA._index, wsB._index)
        self.assertIsNot(wsA._writer, wsB._writer)
        self.assertIsNot(wsA._snapshot, wsB._snapshot)
        (pa / "content/a.md").write_text("a2", encoding="utf-8")
        clear_vcs_cache()
        self.assertEqual(wsA._status_map(), {"a.md": "modified"})
        self.assertEqual(wsB._status_map(), {})

    def test_shutdown_of_one_workspace_does_not_affect_other(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a"})
        pb = make_project(repo, "proj_b", {"content/b.md": "b"})
        commit_all(repo, "init")
        wsA = self._workspace(pa)
        wsB = self._workspace(pb)
        wsA.shutdown()  # 关闭 A 释放自己的 watcher/timer/task
        QApplication.processEvents()
        (pb / "content/b.md").write_text("b2", encoding="utf-8")
        clear_vcs_cache()
        # B 继续正常工作
        self.assertEqual(wsB._status_map(), {"b.md": "modified"})
        wsB.shutdown()


class VcsBackupPolicyTests(BaseWindowCase):
    """VCS 管理的项目不再生成 .md.bak；本地项目保持原行为。"""

    def test_git_project_write_creates_no_bak(self):
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "v1"})
        commit_all(repo, "init")
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pa / "content", project_root=pa, state_dir=pa / ".state"
        )
        self.assertTrue(wait_index(ws))
        self.assertTrue(ws._vcs_managed)
        self.assertFalse(ws._writer._backup_enabled)
        result = ws._writer.write_text("a.md", "v2")
        self.assertTrue(result.written)
        self.assertIsNone(result.backup_path)
        self.assertEqual(
            list((pa / "content").rglob("*.bak")), [],
            "git 管理项目不应生成 .md.bak",
        )
        ws.shutdown()

    def test_local_project_write_still_creates_bak(self):
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "v1"})
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pb / "content", project_root=pb, state_dir=pb / ".state"
        )
        self.assertTrue(wait_index(ws))
        self.assertFalse(ws._vcs_managed)
        self.assertTrue(ws._writer._backup_enabled)
        result = ws._writer.write_text("b.md", "v2")
        self.assertTrue(result.written)
        self.assertIsNotNone(result.backup_path)
        self.assertTrue((pb / "content/b.md.bak").exists())
        ws.shutdown()

    def test_rollback_all_restores_via_git_and_preserves_user_files(self):
        """改动面板「回滚全部」在 git 项目：恢复被跟踪文件，删除本会话
        创建的文件，保留用户手动新建的未跟踪文件并提示。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "v1"})
        commit_all(repo, "init")
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pa / "content", project_root=pa, state_dir=pa / ".state"
        )
        self.assertTrue(wait_index(ws))
        # 被跟踪文件被工具改写（无 .bak）
        ws._writer.write_text("a.md", "v2")
        # 本会话工具新建文件（清单 OP_CREATE）
        ws._writer.create_file("tool_new.md", "t")
        # 用户手动新建的未跟踪文件（不在清单中）
        (pa / "content/user_new.md").write_text("u", encoding="utf-8")
        clear_vcs_cache()

        failures = ws._rollback_all_changes()
        # 用户文件被保留并提示；其余全部恢复
        self.assertEqual(len(failures), 1)
        self.assertIn("user_new.md", failures[0])
        self.assertIn("已保留", failures[0])
        self.assertEqual(
            (pa / "content/a.md").read_text(encoding="utf-8"), "v1"
        )
        self.assertFalse((pa / "content/tool_new.md").exists())
        self.assertTrue((pa / "content/user_new.md").exists())
        # 会话改动清单已清空
        ws._writer.manifest.load()
        self.assertTrue(ws._writer.manifest.empty)
        ws.shutdown()

    def test_local_rollback_all_uses_manifest(self):
        """本地（无 VCS）项目「回滚全部」仍走 .bak 清单恢复。"""
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "v1"})
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pb / "content", project_root=pb, state_dir=pb / ".state"
        )
        self.assertTrue(wait_index(ws))
        ws._writer.write_text("b.md", "v2")
        clear_vcs_cache()
        failures = ws._rollback_all_changes()
        self.assertEqual(failures, [])
        self.assertEqual(
            (pb / "content/b.md").read_text(encoding="utf-8"), "v1"
        )
        ws.shutdown()

    def _git_status(self, repo: Path) -> str:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo),
            capture_output=True,
            check=True,
        )
        text = proc.stdout.decode("utf-8", errors="replace")
        return "\n".join(line.rstrip() for line in text.splitlines())

    def test_commit_all_changes_commits_project(self):
        """改动面板「提交改动」在 git 项目：写入改动后提交，仓库干净。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "v1"})
        # .state 属应用内部状态，按项目约定不进入版本控制
        (repo / ".gitignore").write_text(".state/\n", encoding="utf-8")
        commit_all(repo, "init")
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pa / "content", project_root=pa, state_dir=pa / ".state"
        )
        self.assertTrue(wait_index(ws))
        ws._writer.write_text("a.md", "v2")
        clear_vcs_cache()

        failures = ws._commit_all_changes("feat: workspace commit")
        self.assertEqual(failures, [])
        # 仓库干净、提交信息正确、会话改动清单已清空
        self.assertEqual(self._git_status(repo), "")
        log = subprocess.run(
            ["git", "log", "-1", "--format=%s"],
            cwd=str(repo),
            capture_output=True,
            check=True,
        )
        self.assertEqual(
            log.stdout.decode("utf-8", errors="replace").strip(),
            "feat: workspace commit",
        )
        ws._writer.manifest.load()
        self.assertTrue(ws._writer.manifest.empty)
        ws.shutdown()

    def test_commit_all_changes_scoped_to_project(self):
        """同一 git 仓库两个项目：提交 A 不影响 B 的改动。"""
        repo = self._tmp / "repo"
        repo.mkdir()
        init_repo(repo)
        pa = make_project(repo, "proj_a", {"content/a.md": "a1"})
        make_project(repo, "proj_b", {"content/b.md": "b1"})
        (repo / ".gitignore").write_text(".state/\n", encoding="utf-8")
        commit_all(repo, "init")
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pa / "content", project_root=pa, state_dir=pa / ".state"
        )
        self.assertTrue(wait_index(ws))
        ws._writer.write_text("a.md", "a2")
        (repo / "proj_b/content/b.md").write_text("b2", encoding="utf-8")
        clear_vcs_cache()

        failures = ws._commit_all_changes("feat: a only")
        self.assertEqual(failures, [])
        self.assertEqual(
            self._git_status(repo), " M proj_b/content/b.md"
        )
        ws.shutdown()

    def test_commit_all_changes_local_project_rejected(self):
        """本地（无 VCS）项目「提交改动」返回说明，不产生提交。"""
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "v1"})
        from doc_tool.ui.content.workspace import ContentWorkspace

        ws = ContentWorkspace(
            pb / "content", project_root=pb, state_dir=pb / ".state"
        )
        self.assertTrue(wait_index(ws))
        ws._writer.write_text("b.md", "v2")
        clear_vcs_cache()
        failures = ws._commit_all_changes("msg")
        self.assertEqual(failures, ["当前项目不在版本控制内，无法提交"])
        # 文件保持修改后状态（未提交、未回滚）
        self.assertEqual(
            (pb / "content/b.md").read_text(encoding="utf-8"), "v2"
        )
        ws.shutdown()


class SessionHubHotSwitchTests(unittest.TestCase):
    """任务 2.3：应用级 SessionRegistry + TaskHub 同窗热切换与后台导出归属。"""

    def setUp(self):
        # 同样统一规范长路径，匹配 SessionRegistry/WindowRegistry 的 resolve() 语义。
        self._tmp = Path(tempfile.mkdtemp(prefix="doc_tool_hot_switch_")).resolve()
        from PySide6.QtWidgets import QApplication
        self._app = QApplication.instance() or QApplication([])

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _wait_project_ready(self, window, target_root: Path, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        target_key = str(target_root.resolve()).casefold()
        while time.monotonic() < deadline:
            self._app.processEvents()
            summary = getattr(window, "_project_summary", None)
            ws = getattr(window, "_content_workspace", None)
            if (
                summary is not None
                and str(Path(summary.project_root).resolve()).casefold() == target_key
                and ws is not None
                and ws.is_index_ready()
            ):
                self._app.processEvents()
                return
            time.sleep(0.02)
        self.fail(f"项目未在 {timeout}s 内就绪：{target_root}")

    def test_same_window_hot_switch_preserves_tabs_draft_cursor_scroll_without_writing_disk(self):
        from doc_tool.application.project_service import open_project
        from doc_tool.ui.main_window import MainWindow
        from doc_tool.ui.window_registry import WindowRegistry

        pa = make_project(
            self._tmp,
            "proj_a",
            {
                "content/1.md": "行1\n行2\n行3\n" + "\n".join(f"内容行 {i}" for i in range(4, 120)),
                "content/2.md": "第二章初始内容\n",
            },
        )
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "文档 B 初始内容\n"})
        disk_before = (pa / "content/1.md").read_text(encoding="utf-8")

        registry = WindowRegistry()
        created = []

        def factory():
            w = MainWindow(window_registry=registry, window_factory=factory)
            registry.register(w)
            created.append(w)
            return w

        win = factory()
        win.show_project(open_project(str(pa)))
        self._wait_project_ready(win, pa)
        ws_a = win._content_workspace
        ws_a.open_file("1.md")
        ws_a.open_file("2.md")
        ws_a.tabs_host.activate("1.md")
        ed1 = ws_a.tabs_host.editor_for("1.md")
        ed1._editor.setPlainText(disk_before + "\n未保存的热切换草稿标记")
        ed1.set_cursor_position(12)
        ed1.set_scroll_position(20)
        saved_scroll = ed1.scroll_position()
        self.assertTrue(ed1.is_dirty())

        # 同窗热切至 B（不弹保存提示、不新建第二窗口、不写正式磁盘文件）
        win._open_document_choice(str(pb), False)
        self._wait_project_ready(win, pb)
        self.assertEqual(len(created), 1)
        self.assertEqual((pa / "content/1.md").read_text(encoding="utf-8"), disk_before)

        # 同窗热切回 A：页签、活跃章、草稿、光标、滚动均保留
        win._open_document_choice(str(pa), False)
        self._wait_project_ready(win, pa)
        self.assertEqual(len(created), 1)
        ws_a2 = win._content_workspace
        self.assertEqual(ws_a2.tabs_host.open_rel_paths(), ["1.md", "2.md"])
        self.assertEqual(ws_a2.tabs_host.current_rel_path(), "1.md")
        ed1_restored = ws_a2.tabs_host.editor_for("1.md")
        self.assertTrue(ed1_restored.is_dirty())
        self.assertIn("未保存的热切换草稿标记", ed1_restored.plain_text())
        self.assertEqual(ed1_restored.cursor_position(), 12)
        self.assertEqual(ed1_restored.scroll_position(), saved_scroll)
        self.assertEqual((pa / "content/1.md").read_text(encoding="utf-8"), disk_before)

        for ed in ws_a2.tabs_host.editors():
            ed._dirty = False
        win.close()

    def test_background_export_survives_hot_switch_and_records_only_to_origin_project(self):
        import threading
        from doc_tool.application.intake_contract import (
            FORMAT_DOCX,
            FormatResult,
            STATUS_READY,
        )
        from doc_tool.application.project_export import ExportReport
        from doc_tool.application.project_service import open_project
        from doc_tool.ui.main_window import MainWindow
        from doc_tool.ui.window_registry import WindowRegistry

        pa = make_project(self._tmp, "proj_a", {"content/a.md": "A 正文\n"})
        pb = make_project(self._tmp, "proj_b", {"content/b.md": "B 正文\n"})
        fake_docx = pa / "output" / "a-out.docx"
        fake_docx.parent.mkdir(parents=True, exist_ok=True)
        fake_docx.write_bytes(b"PK\x03\x04")

        registry = WindowRegistry()
        win = MainWindow(window_registry=registry)
        registry.register(win)
        win.show_project(open_project(str(pa)))
        self._wait_project_ready(win, pa)

        started = threading.Event()
        release = threading.Event()

        def slow_export(*_args, **_kwargs):
            started.set()
            release.wait(timeout=5.0)
            return ExportReport(
                roundId="round-a-detached",
                captureId="cap-a-detached",
                createdAt="2026-11-27T19:40:00",
                projectRoot=str(pa),
                destination=str(fake_docx.parent),
                docxPath=str(fake_docx),
                results=[FormatResult(format=FORMAT_DOCX, status=STATUS_READY, path=str(fake_docx))],
            )

        win._run_export_task(
            name="project-export",
            target=slow_export,
            args=(),
            kwargs={},
            message="正在导出 A…",
        )
        self.assertTrue(started.wait(timeout=3.0))

        # A 正在后台导出时，同窗热切到 B
        win._open_document_choice(str(pb), False)
        self._wait_project_ready(win, pb)
        self.assertFalse(win.runner.is_running)

        # 放行 A 的后台导出完成
        release.set()
        deadline = time.monotonic() + 5.0
        while registry.tasks.is_project_running(pa) and time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.02)
        self._app.processEvents()

        # 当前在 B：B 成果不应被 A 污染
        self.assertIsNone(win._task_dock.results_view().current_round())
        self.assertEqual(registry.rounds.for_project(str(pb)), [])
        self.assertEqual(len(registry.rounds.for_project(str(pa))), 1)

        # 切回 A：立即可见 A 的新成果轮次
        win._open_document_choice(str(pa), False)
        self._wait_project_ready(win, pa)
        cur = win._task_dock.results_view().current_round()
        self.assertIsNotNone(cur)
        self.assertEqual(cur.round_id, "round-a-detached")
        win.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
