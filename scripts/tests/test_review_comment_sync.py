# -*- coding: utf-8 -*-
"""V3.0.6 批注收件箱同步、行号防漂移重定位与 UX 瘦身静态契约测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from doc_tool.application.review.comment_sync import (
    InboxComment,
    compute_text_sha256,
    parse_offline_comments_json,
    sync_comments_to_store,
)
from doc_tool.application.review.review_store import ReviewStore
from doc_tool.domain.version import APP_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestReviewCommentSyncAndContracts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.content = self.root / "content"
        self.state = self.root / ".state"
        (self.content / "req").mkdir(parents=True)
        self.doc_path = self.content / "req" / "01.md"
        self.orig_text = "# 1 需求概述\n\n系统应支持离线导入。\n\n性能目标为 200ms。\n"
        self.doc_path.write_text(self.orig_text, encoding="utf-8")
        self.store = ReviewStore(self.state)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_comments_json_backward_compatible(self) -> None:
        legacy = {
            "comments": [
                {
                    "comment_id": "old-1",
                    "text": "旧台账意见",
                    "author": "李四",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "rel_path": "req/01.md",
                    "line_no": 3,
                }
            ]
        }
        self.store.comments_file.parent.mkdir(parents=True, exist_ok=True)
        self.store.comments_file.write_text(json.dumps(legacy), encoding="utf-8")
        loaded = self.store.comments()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].quote, "")
        self.assertEqual(loaded[0].source, "")

    def test_idempotent_sync_and_line_relocation(self) -> None:
        orig_hash = compute_text_sha256(self.orig_text)
        item_reloc = InboxComment(
            comment_id="c-reloc",
            author="王五",
            text="请明确离线边界",
            rel_path="req/01.md",
            line_no=3,
            quote="系统应支持离线导入。",
            content_hash=orig_hash,
            source="lan_web",
        )
        item_stale = InboxComment(
            comment_id="c-stale",
            author="赵六",
            text="指标偏高",
            rel_path="req/01.md",
            line_no=5,
            quote="已删除的旧指标段落。",
            content_hash=orig_hash,
            source="lan_web",
        )

        # 模拟评审期间正文变动：前面插入两行，旧指标行被删除
        self.doc_path.write_text(
            "# 1 需求概述\n\n新增背景说明。\n\n系统应支持离线导入。\n",
            encoding="utf-8",
        )

        res = sync_comments_to_store([item_reloc, item_stale], self.store, self.content)
        self.assertEqual(res.imported_count, 2)
        self.assertEqual(res.relocated_count, 1)
        self.assertEqual(res.stale_count, 1)

        stored = {c.comment_id: c for c in self.store.comments()}
        self.assertEqual(stored["c-reloc"].line_no, 5)
        self.assertFalse(stored["c-reloc"].association_changed)
        self.assertTrue(stored["c-stale"].association_changed)
        self.assertEqual(stored["c-stale"].lifecycle_status, "待复核")
        self.assertIn("修改或删除", stored["c-stale"].stale_reason)

        # 重复同步保持幂等
        res2 = sync_comments_to_store([item_reloc, item_stale], self.store, self.content)
        self.assertEqual(res2.imported_count, 0)
        self.assertEqual(res2.skipped_count, 2)

    def test_offline_json_parsing_and_malformed_rejection(self) -> None:
        valid_obj = json.dumps(
            {
                "session_id": "offline-demo",
                "comments": [
                    {
                        "author": "审阅人A",
                        "text": "补充异常流程图",
                        "rel_path": "req/01.md",
                        "line_no": 3,
                        "quote": "系统应支持离线导入。",
                    }
                ],
            },
            ensure_ascii=False,
        )
        parsed = parse_offline_comments_json(valid_obj)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].source, "offline_json")

        with self.assertRaises(ValueError):
            parse_offline_comments_json("{not valid json")
        with self.assertRaises(ValueError):
            parse_offline_comments_json('{"comments": "not-a-list"}')

    def test_changed_duplicate_quote_requires_manual_review(self):
        from doc_tool.application.review.comment_sync import relocate_line_no
        _, moved, stale, reason = relocate_line_no("相同文本\n相同文本", 2, "相同文本", "old")
        self.assertFalse(moved)
        self.assertTrue(stale)
        self.assertIn("人工", reason)

    def test_sync_comments_matches_utf8_bom_file_hash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "content"
            root.mkdir()
            body = "# 标题\n\n正文内容。\n"
            (root / "a.md").write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
            store = ReviewStore(Path(td) / ".state")
            item = InboxComment(
                comment_id="bom-1",
                author="审阅人",
                text="请确认",
                rel_path="a.md",
                line_no=3,
                quote="正文内容。",
                content_hash=compute_text_sha256(body),
            )
            res = sync_comments_to_store([item], store, root)
            self.assertEqual(res.imported_count, 1)
            stored = store.comments()[0]
            self.assertFalse(stored.association_changed)
            self.assertEqual(stored.lifecycle_status, "待修改")

    def test_v306_ux_slimming_and_asset_contracts(self) -> None:
        ver_parts = tuple(int(part) for part in APP_VERSION.split(".")[:3])
        self.assertGreaterEqual(ver_parts, (3, 0, 6))

        pb_src = (REPO_ROOT / "doc_tool" / "ui" / "project_bar.py").read_text(encoding="utf-8")
        self.assertNotIn("【开发诊断】", pb_src)
        self.assertIn("barLanReviewBtn", pb_src)
        self.assertIn("set_lan_review_state", pb_src)

        ws_src = (REPO_ROOT / "doc_tool" / "ui" / "content" / "workspace.py").read_text(encoding="utf-8")
        self.assertIn("搜索与替换", ws_src)
        self.assertIn("问题与检查", ws_src)

        web_html = (REPO_ROOT / "doc_tool" / "resources" / "web_preview" / "review_web.html").read_text(encoding="utf-8")
        self.assertIn("/static/markdown-it.min.js", web_html)
        self.assertIn("/static/reading.js", web_html)
        reading = REPO_ROOT / "doc_tool" / "resources" / "web_preview" / "reading.js"
        self.assertIn("data-line-start", reading.read_text(encoding="utf-8"))
        self.assertIn("exportJsonBtn", web_html)




class TestV306GuiOffscreen(unittest.TestCase):
    """V3.0.6 PySide6 离屏 GUI 实测：ProjectBar 胶囊、LanReviewDialog 起停同步、MainWindow 模式切换。"""

    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication
        cls._app = QApplication.instance() or QApplication([])

    def test_project_bar_lan_review_pill_and_dialog_e2e(self) -> None:
        import urllib.request
        from doc_tool.application.review.lan_server import LanReviewServer
        from doc_tool.ui.content.lan_review_dialog import LanReviewDialog
        from doc_tool.ui.project_bar import ProjectBar

        bar = ProjectBar()
        self.assertEqual(bar._lan_review_btn.text(), "网页评审")
        bar.set_lan_review_state(True, 3)
        self.assertEqual(bar._lan_review_btn.text(), "● 评审中 (3)")
        bar.set_lan_review_state(False, 0)
        self.assertEqual(bar._lan_review_btn.text(), "网页评审")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "content" / "design").mkdir(parents=True)
            (root / "assets").mkdir(parents=True)
            (root / "content" / "design" / "01.md").write_text("# 1 概述\n\n测试正文。\n", encoding="utf-8")
            holder = {"srv": None}

            def start_srv(ttl: int):
                srv = LanReviewServer(
                    project_name="离屏实测",
                    content_root=root / "content",
                    assets_root=root / "assets",
                    state_dir=root / ".state",
                    bind_host="127.0.0.1",
                    ttl_seconds=ttl,
                )
                srv.start()
                holder["srv"] = srv
                return srv

            def stop_srv():
                if holder["srv"] is not None:
                    holder["srv"].stop()
                    holder["srv"] = None

            dlg = LanReviewDialog(
                get_server=lambda: holder["srv"],
                on_start=start_srv,
                on_stop=stop_srv,
                on_sync=lambda: holder["srv"].sync_to_workspace() if holder["srv"] else None,
            )
            try:
                dlg._handle_start()
                self.assertIsNotNone(holder["srv"])
                info = holder["srv"].session_info
                self.assertIn(info.token, dlg._url_edit.text())

                req = urllib.request.Request(
                    f"http://127.0.0.1:{info.port}/api/comments?token={info.token}",
                    data=json.dumps({
                        "author": "UI实测员",
                        "text": "离屏联调批注",
                        "rel_path": "design/01.md",
                        "line_no": 3,
                        "quote": "测试正文。",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 201)

                dlg.refresh_state()
                self.assertIn("1 条待入库", dlg._inbox_label.text())
                sync_res = holder["srv"].sync_to_workspace()
                self.assertEqual(sync_res.imported_count, 1)
                dlg.refresh_state()
                self.assertIn("已全部入库", dlg._inbox_label.text())
            finally:
                dlg.close()
                stop_srv()

    def test_main_window_workbench_mode_toggle(self) -> None:
        from doc_tool.ui.main_window import MainWindow

        win = MainWindow()
        try:
            self.assertEqual(win.set_workbench_mode("standard"), "standard")
            self.assertEqual(win.set_workbench_mode("controlled"), "controlled")
        finally:
            win.close()



    def test_main_window_lan_review_e2e_with_real_project_summary(self) -> None:
        import time
        import urllib.request
        from urllib.error import HTTPError
        from unittest.mock import patch
        from functools import partial
        from dataclasses import replace
        from scripts.tests.fixture_factory import create_project
        from doc_tool.application.content.snapshot import ContentSnapshot
        from doc_tool.application.review.lan_server import LanReviewServer
        from doc_tool.ui.main_window import MainWindow
        from doc_tool.application.content.unsaved import UnsavedChoice

        with tempfile.TemporaryDirectory() as td, patch(
            "doc_tool.application.project_service.add_recent_project"
        ), patch("doc_tool.application.project_service.save_window_geometry"), patch(
            "doc_tool.application.review.lan_server.LanReviewServer", partial(LanReviewServer, bind_host="127.0.0.1")
        ):
            root = create_project(Path(td) / "project", "general")
            content_root = root / "content"
            state_dir = root / ".state"
            rel = "general/第2章 设计/2.1 架构.md"
            path = content_root / rel
            path.parent.mkdir()
            path.write_text("# 1 架构\n\n旧版私有文字。\n", encoding="utf-8")
            snap = ContentSnapshot(state_dir)
            snap.take(content_root)
            snap.save()
            win = MainWindow(unsaved_resolver=lambda *_: UnsavedChoice.DISCARD)
            try:
                win._open_project_path(str(root))
                deadline = time.monotonic() + 60
                while not win._content_index_ready and time.monotonic() < deadline:
                    self._app.processEvents()
                    time.sleep(0.04)
                self.assertTrue(win._content_index_ready)
                ws = win._content_workspace
                ws.open_file(rel)
                editor = ws.current_editor()
                editor.apply_buffer_text("# 1 架构\n\n核心服务说明。\n")
                srv = win._start_lan_review_server(ttl_seconds=60)
                self.assertEqual(srv.review.drafts, (rel,))
                self.assertEqual(srv.review.changes[0].path, rel)
                self.assertNotIn("旧版私有文字", str(srv.review.public()))
                self.assertTrue(srv.is_running)
                self.assertIn("评审中", win._project_bar._lan_review_btn.text())

                info = srv.session_info
                req = urllib.request.Request(
                    f"http://127.0.0.1:{info.port}/api/comments?token={info.token}",
                    data=json.dumps({
                        "author": "主窗实测",
                        "text": "主窗口联调批注",
                        "rel_path": rel,
                        "line_no": 3,
                        "quote": "核心服务说明。",
                        "snapshot_version": info.snapshot_version,
                        "content_hash": compute_text_sha256(editor.plain_text()),
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 201)

                res = win._sync_lan_review_comments()
                self.assertEqual(res.imported_count, 1)
                self.assertEqual(len(ReviewStore(state_dir).comments()), 1)
                with patch.object(ws, "freeze_review", return_value=replace(srv.review, error="检测失败")):
                    with self.assertRaises(RuntimeError):
                        win._refresh_lan_review_snapshot()
                    self.assertEqual(srv.session_info.snapshot_version, info.snapshot_version)
                editor.apply_buffer_text("# 1 架构\n\n再次修改。")
                win._refresh_lan_review_snapshot()
                self.assertGreater(srv.session_info.snapshot_version, info.snapshot_version)
                self.assertEqual(ReviewStore(state_dir).comments()[0].lifecycle_status, "待复核")
                with self.assertRaises(HTTPError) as error:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(error.exception.code, 409)
                self.assertEqual(srv._public_comments()[1][0]["quote"], "")
                self.assertEqual(len(srv.inbox.list_comments()), 1)
                self.assertIn("旧版私有文字", path.read_text(encoding="utf-8"))
                ws.tabs_host.close_file(rel)
                path.unlink()
                win._refresh_lan_review_snapshot()
                base = f"http://127.0.0.1:{info.port}/api/"
                with urllib.request.urlopen(f"{base}manifest?token={info.token}", timeout=3) as resp:
                    payload = json.load(resp)
                self.assertNotIn(rel, str(payload))
                self.assertNotIn("旧版私有文字", str(payload))
                self.assertEqual(payload["review"]["positions"], [])
                self.assertEqual(payload["review"]["deleted"], 1)
                self.assertFalse(srv._public_comments()[1])
                win._stop_lan_review_server()
                with patch.object(ws, "freeze_review", return_value=replace(srv.review, error="检测失败")):
                    failed = win._start_lan_review_server(ttl_seconds=60)
                    self.assertIn("暂无法比较", failed.review.summary)
                    self.assertTrue(failed.review.texts)

                win._stop_lan_review_server()
                self.assertIsNone(win._lan_review_server)
                self.assertEqual(win._project_bar._lan_review_btn.text(), "网页评审")
            finally:
                win._stop_lan_review_server()
                win.close()


if __name__ == "__main__":
    unittest.main()
