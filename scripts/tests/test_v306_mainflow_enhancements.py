# -*- coding: utf-8 -*-
"""V3.0.6 主流程增强（样式映射记忆、导出三件套、Excel TSV 粘贴、改动行竖线与样式属性）测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from doc_tool.application.content.table_format import tsv_to_markdown_table
from doc_tool.application.export_helpers import (
    append_revision_record_row,
    build_revision_suggestion,
    format_delivery_note,
    resolve_unlocked_output_path,
    suggest_next_version,
)
from doc_tool.application.review.lan_server import (
    LanReviewServer,
    parse_unified_diff_added_lines,
)
from doc_tool.application.style_mapping_memory import (
    StyleMappingMemory,
    compute_style_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestV306MainflowEnhancements(unittest.TestCase):
    def test_style_mapping_memory_roundtrip_and_order_invariance(self) -> None:
        fp1 = compute_style_fingerprint(["标题 1", "标题 2", "正文"])
        fp2 = compute_style_fingerprint(["正文", "标题 2", "标题 1", "标题 1"])
        self.assertEqual(fp1, fp2)

        with tempfile.TemporaryDirectory() as td:
            mem = StyleMappingMemory(Path(td) / "style_map.json")
            self.assertIsNone(mem.recall(["标题 1", "正文"]))
            mem.remember(["标题 1", "标题 2", "正文"], {"标题 1": 1, "标题 2": 2}, template_hint="企业底模")
            recalled = mem.recall(["正文", "标题 2", "标题 1"])
            self.assertEqual(recalled, {"标题 1": 1, "标题 2": 2})

    def test_export_helpers_revision_lock_and_delivery_note(self) -> None:
        self.assertEqual(suggest_next_version("V1.2"), "V1.3")
        self.assertEqual(suggest_next_version("1.2.9"), "1.2.10")
        self.assertEqual(suggest_next_version(""), "V1.0")

        sug = build_revision_suggestion(["design/01_arch.md", "design/02_api.md"], "V2.1")
        self.assertEqual(sug.suggested_version, "V2.2")
        self.assertIn("01_arch", sug.summary)
        self.assertEqual(sug.changed_count, 2)

        with tempfile.TemporaryDirectory() as td:
            rev = Path(td) / "_revision_record.md"
            row1 = append_revision_record_row(rev, version="V1.0", summary="首次发布", author="张三", date_str="2026-11-30")
            self.assertIn("V1.0", row1)
            row2 = append_revision_record_row(rev, version="V1.1", summary="补充接口|说明", author="李四", date_str="2026-12-01")
            self.assertIn("补充接口\\|说明", row2)
            text = rev.read_text(encoding="utf-8")
            self.assertIn("V1.0", text)
            self.assertIn("V1.1", text)

            # 文件锁防冲突改名
            locked_target = Path(td) / "设计说明书_V1.1.docx"
            locked_target.write_bytes(b"locked")
            resolved, redirected = resolve_unlocked_output_path(
                locked_target,
                is_locked=lambda p: p == locked_target,
            )
            self.assertTrue(redirected)
            self.assertEqual(resolved.name, "设计说明书_V1.1_(2).docx")

        note = format_delivery_note(
            project_name="系统详细设计说明书",
            version="V1.1",
            changed_chapters=["design/01_arch.md"],
            output_files=["系统详细设计说明书_V1.1.docx"],
            refreshed=True,
        )
        self.assertIn("【文档交付】系统详细设计说明书 V1.1", note)
        self.assertIn("已完成 Word 目录与页码刷新", note)

    def test_tsv_to_markdown_table(self) -> None:
        self.assertIsNone(tsv_to_markdown_table("普通单行文本"))
        self.assertIsNone(tsv_to_markdown_table("单列1\n单列2"))
        tsv = "字段\t类型\t说明\nuser_id\tint\t用户ID|主键\nremark\tstring\t\"第一行\n第二行\""
        md = tsv_to_markdown_table(tsv)
        self.assertIsNotNone(md)
        self.assertIn("user_id", md)
        self.assertIn("用户ID\\|主键", md)
        self.assertIn("第一行<br>第二行", md)

    def test_lan_server_changed_lines_and_web_features(self) -> None:
        diff_sample = "@@ -1,0 +3,2 @@\n+新增1\n+新增2\n@@ -10,1 +12 @@\n+修改12\n"
        self.assertEqual(parse_unified_diff_added_lines(diff_sample), [3, 4, 12])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "content" / "design").mkdir(parents=True)
            (root / "assets").mkdir(parents=True)
            (root / "content" / "design" / "01.md").write_text("# 1 概述\n\n第一段\n\n第二段\n", encoding="utf-8")
            with LanReviewServer(
                project_name="改动行实测",
                content_root=root / "content",
                assets_root=root / "assets",
                state_dir=root / ".state",
                bind_host="127.0.0.1",
                ttl_seconds=60,
                changed_lines_map={"design/01.md": [3, 5]},
            ) as srv:
                info = srv.session_info
                url = f"http://127.0.0.1:{info.port}/api/chapter?path=design/01.md&token={info.token}"
                data = json.loads(urllib.request.urlopen(url, timeout=3).read().decode("utf-8"))
                self.assertTrue(data["changed"])
                self.assertEqual(data["changed_lines"], [3, 5])

        web_html = (REPO_ROOT / "doc_tool" / "resources" / "web_preview" / "review_web.html").read_text(encoding="utf-8")
        self.assertIn("block-changed", web_html)
        self.assertIn("mermaidLightbox", web_html)
        self.assertIn("setInterval", web_html)
        self.assertIn("img[title^='w=']", web_html)

    def test_project_bar_lan_review_dynamic_qss_property(self) -> None:
        from PySide6.QtWidgets import QApplication
        from doc_tool.ui.project_bar import ProjectBar

        _app = QApplication.instance() or QApplication([])
        bar = ProjectBar()
        bar.set_lan_review_state(True, 2)
        self.assertTrue(bar._lan_review_btn.property("lanReviewActive"))
        bar.set_lan_review_state(False, 0)
        self.assertFalse(bar._lan_review_btn.property("lanReviewActive"))



    def test_convert_recursive_preserve_tree_and_parallel_offline(self) -> None:
        from doc_tool.application.convert import (
            convert_paths_batch,
            expand_sources,
            resolve_tree_output_dir,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_root = root / "in"
            out_root = root / "out"
            (src_root / "sub_a").mkdir(parents=True)
            (src_root / "sub_b").mkdir(parents=True)
            (src_root / ".hidden").mkdir(parents=True)
            (src_root / "top.md").write_text("# Top\n\nhello\n", encoding="utf-8")
            (src_root / "sub_a" / "a.md").write_text("# A\n\nalpha\n", encoding="utf-8")
            (src_root / "sub_b" / "b.md").write_text("# B\n\nbeta\n", encoding="utf-8")
            (src_root / ".hidden" / "skip.md").write_text("# Skip\n", encoding="utf-8")

            # 非递归保持仅第一层
            shallow = expand_sources([src_root], recursive=False)
            self.assertEqual([p.name for p in shallow], ["top.md"])

            # 递归收集子目录并跳过隐藏目录
            deep = expand_sources([src_root], recursive=True)
            self.assertEqual(sorted(p.name for p in deep), ["a.md", "b.md", "top.md"])

            # 保留目录层级 + 纯离线并发转 HTML
            res = convert_paths_batch(
                deep,
                output_dir=out_root,
                preserve_tree_root=src_root,
                parallel_offline=True,
                max_workers=3,
                target_format="html",
            )
            self.assertEqual(len(res.records), 3)
            self.assertTrue(all(r.ok for r in res.records))
            self.assertTrue((out_root / "top.html").is_file())
            self.assertTrue((out_root / "sub_a" / "a.html").is_file())
            self.assertTrue((out_root / "sub_b" / "b.html").is_file())
            self.assertEqual(resolve_tree_output_dir(src_root / "sub_a" / "a.md", out_root, src_root), out_root / "sub_a")



    def test_editor_paste_tsv_converts_to_markdown_table(self) -> None:
        from PySide6.QtCore import QMimeData
        from PySide6.QtWidgets import QApplication
        from doc_tool.ui.content.editor_highlight import _LineNumberedEdit

        _app = QApplication.instance() or QApplication([])
        edit = _LineNumberedEdit()
        mime = QMimeData()
        mime.setText("参数\t类型\t说明\nid\tint\t主键")
        edit.insertFromMimeData(mime)
        out = edit.toPlainText()
        self.assertIn("| 参数", out)
        self.assertIn("| id", out)
        self.assertIn("---", out)


if __name__ == "__main__":
    unittest.main()
