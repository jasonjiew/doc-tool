# -*- coding: utf-8 -*-
"""成果页：待刷新稿提供「更新目录与页码 (Word)」入口。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

try:
    from PySide6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    QApplication = None

from doc_tool.ui.export_rounds import ExportRoundView, RoundFormatView  # noqa: E402

ACTION_TEXT = "更新目录与页码 (Word)"


@unittest.skipIf(QApplication is None, "当前环境没有 PySide6")
class ResultsRefreshActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _round(self, status: str, docx: Path) -> ExportRoundView:
        return ExportRoundView(
            round_id="r-1",
            project_root=str(docx.parent),
            destination=str(docx.parent),
            formats=[
                RoundFormatView(
                    format="docx",
                    status=status,
                    path=str(docx),
                    usable=True,
                    formal=status != "pending-refresh",
                )
            ],
        )

    def _actions(self, view) -> list:
        return [action.text() for action in view._more_menu.actions()]

    def test_pending_round_offers_refresh_action_and_invokes_callback(self) -> None:
        from doc_tool.ui.export_results_view import ExportResultsView

        called = []
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "out.docx"
            docx.write_bytes(b"PK\x03\x04")
            view = ExportResultsView(on_refresh_fields=called.append)
            view.render([self._round("pending-refresh", docx)], "r-1")
            self.assertIn(ACTION_TEXT, self._actions(view))
            action = next(a for a in view._more_menu.actions() if a.text() == ACTION_TEXT)
            action.trigger()

        self.assertTrue(called)
        self.assertEqual(called[0].round_id, "r-1")

    def test_stale_path_result_updates_same_row_and_ignores_late_generation(self):
        from PySide6.QtTest import QTest
        from doc_tool.ui.export_results_view import ExportResultsView

        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "removed.docx"
            view = ExportResultsView()
            view.render([self._round("ready", docx)], "r-1")
            row = view._format_rows["docx"]
            previous_generation = view._path_generation
            for _ in range(50):
                if row.open.isHidden():
                    break
                QTest.qWait(20)
            self.assertTrue(row.open.isHidden())
            self.assertIn("失效", row.title.text())

            docx.write_bytes(b"PK")
            view.render([self._round("ready", docx)], "r-1", running=True)
            self.assertIs(view._format_rows["docx"], row)
            # 等后台路径探测结束，再验证同一 generation 的真实刷新结果，
            # 不依赖乐观预渲染得到的可见状态。
            for _ in range(100):
                if not view._path_probe_running:
                    break
                QTest.qWait(10)
            QTest.qWait(20)
            generation = view._path_generation
            view._apply_path_checks(generation, {str(docx): False})
            self.assertTrue(row.open.isHidden())
            self.assertTrue(row.locate.isHidden())
            view._apply_path_checks(generation, {str(docx): True})
            self.assertFalse(row.open.isHidden())
            self.assertFalse(row.locate.isHidden())
            self.assertEqual(row.open.property("btnRole"), "primary")
            # 迟到（旧 generation）的失效结果仍必须被丢弃。
            view._apply_path_checks(previous_generation, {str(docx): False})
            self.assertFalse(row.open.isHidden())

    def test_cancelled_export_keeps_stable_word_row_when_reopened(self):
        from dataclasses import replace
        from doc_tool.ui.task_dock import TaskDock

        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "out.docx"
            docx.write_bytes(b"PK")
            dock = TaskDock()
            self.addCleanup(dock.close)
            ready = self._round("ready", docx)
            running = replace(ready, formats=[
                *ready.formats, RoundFormatView(format="pdf", status="in-progress"),
            ])
            dock.begin_export()
            dock.show_results([running], ready.round_id)
            view = dock.results_view()
            word_row = view._format_rows["docx"]
            self.assertFalse(word_row.open.isHidden())
            self.assertFalse(dock._export_cancel.isHidden())
            dock.hide()
            dock.set_cancel_waiting(True)
            cancelled = replace(ready, formats=[
                *ready.formats, RoundFormatView(format="pdf", status="cancelled"),
            ])
            dock.finish_export([])
            dock.show_results([cancelled], ready.round_id)
            self.assertIs(view._format_rows["docx"], word_row)
            self.assertFalse(word_row.open.isHidden())
            self.assertIn("已取消", view._format_rows["pdf"].title.text())
            self.assertTrue(dock._export_cancel.isHidden())

    def test_refreshed_round_hides_action(self) -> None:
        from doc_tool.ui.export_results_view import ExportResultsView

        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "out.docx"
            docx.write_bytes(b"PK\x03\x04")
            view = ExportResultsView(on_refresh_fields=lambda _rv: None)
            view.render([self._round("ready", docx)], "r-1")
            self.assertNotIn(ACTION_TEXT, self._actions(view))

    def test_no_callback_hides_action(self) -> None:
        from doc_tool.ui.export_results_view import ExportResultsView

        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / "out.docx"
            docx.write_bytes(b"PK\x03\x04")
            view = ExportResultsView()
            view.render([self._round("pending-refresh", docx)], "r-1")
            self.assertNotIn(ACTION_TEXT, self._actions(view))


if __name__ == "__main__":
    unittest.main()
