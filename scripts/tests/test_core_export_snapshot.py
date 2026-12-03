# -*- coding: utf-8 -*-
"""CORE-E/F 测试：有效快照、同源多格式出稿、同轮补格式与源码包。

对应验收 C-4/C-5/C-6/C-8 的自动部分与易用性 U-4/U-5/U-6/U-8。
Word 实机相关断言在本机有 Word 时执行，否则记录为待验收（测试内部按可用性分支）。
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.tests import core_fixtures as fixtures  # noqa: E402
from doc_tool.application.effective_snapshot import (  # noqa: E402
    capture_snapshot, count_unsaved, discover_chapters, mark_source_updated,
    snapshot_cache_key,
)
from doc_tool.application.intake_contract import (  # noqa: E402
    FORMAT_DOCX, FORMAT_HTML, FORMAT_PDF, FORMAT_SOURCE_ZIP,
    SCOPE_CHAPTERS, SCOPE_CURRENT_CHAPTER, SOURCE_MODE_CURRENT_BUFFER,
    SOURCE_MODE_SAVED, STATUS_PENDING_CONVERT, STATUS_PENDING_REFRESH, STATUS_READY,
    ExportRequest, ExportScope, sha256_file,
)
from doc_tool.application.project_export import (  # noqa: E402
    INDEX_NAME, read_export_index, report_docx_path, retry_export_formats,
    run_project_export,
)
from doc_tool.application.source_package import build_source_package  # noqa: E402


def _project_tree_state(root: Path) -> dict:
    """记录项目内 content/assets/template 的文件哈希（用于验证未被改写）。"""
    state = {}
    for folder in ("content", "assets", "template"):
        base = Path(root) / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file():
                state[path.relative_to(root).as_posix()] = sha256_file(path)
    return state


class _SharedProjectMixin:
    """真实导入夹具较慢：每个测试类只建一次，测试内复制使用。"""

    _shared_root: Path = None
    _shared_project: Path = None

    @classmethod
    def _ensure_shared(cls):
        if cls._shared_project is None or not Path(cls._shared_project).is_dir():
            cls._shared_root = fixtures.scratch_dir("shared")
            cls._shared_project = fixtures.two_chapter_project(cls._shared_root / "proj")

    def _new_project(self, name: str = "proj") -> Path:
        self._ensure_shared()
        target = self.work / name
        shutil.copytree(str(self._shared_project), str(target))
        return target

    def _chapter_rel(self, preferred: str) -> str:
        """返回项目内实际存在的章节相对路径（夹具内容随导入结果变化）。"""
        content_root = self.project / "content" / "general"
        rels = [rel for rel, _path in discover_chapters(content_root)]
        return preferred if preferred in rels else rels[0]


class SnapshotTests(_SharedProjectMixin, unittest.TestCase):
    def setUp(self):
        self.work = fixtures.scratch_dir("snap")
        self.project = self._new_project()

    def tearDown(self):
        fixtures.cleanup(self.work)

    def test_buffer_edit_is_captured_without_touching_disk(self):
        content = self.project / "content" / "general"
        before = _project_tree_state(self.project)
        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        disk_before = (content / target).read_text(encoding="utf-8")
        buffers = {target: disk_before + "\n未保存修改。\n"}
        self.assertEqual(count_unsaved(content, buffers), [target])
        snapshot = capture_snapshot(
            self.project, source_mode=SOURCE_MODE_CURRENT_BUFFER, buffer_texts=buffers,
        )
        self.assertEqual(snapshot.unsavedChapters, [target])
        self.assertIn("1 章未保存修改", snapshot.source_description())
        # 快照工作目录里是编辑后的内容；源项目磁盘内容不变
        snapshot_text = (Path(snapshot.workDir) / "content" / target).read_text(encoding="utf-8")
        self.assertIn("未保存修改", snapshot_text)
        self.assertEqual(_project_tree_state(self.project), before)
        self.assertEqual((content / target).read_text(encoding="utf-8"), disk_before)

    def test_snapshot_assets_use_manifest_resource_root(self):
        from doc_tool.domain.manifest import ProjectManifest
        manifest = ProjectManifest.load(self.project)
        image = self.project / manifest.relative_asset_root() / "images" / "review.png"
        fixtures.tiny_png(image)
        rel = self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter = self.project / manifest.relative_content_root() / rel
        chapter.write_text(chapter.read_text(encoding="utf-8") + "\n![图](images/review.png)\n", encoding="utf-8")
        table = self.project / manifest.relative_table_root() / "review.xml"
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text('<w:tbl xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>', encoding="utf-8")
        chapter.write_text(chapter.read_text(encoding="utf-8") + "\n<!-- TABLE:1:review.xml -->\n", encoding="utf-8")
        snapshot = capture_snapshot(self.project, source_mode=SOURCE_MODE_SAVED)
        self.assertEqual(snapshot.missingResources, [])
        copied = Path(snapshot.workDir) / "assets/images/review.png"
        self.assertEqual(copied.read_bytes(), image.read_bytes())
        self.assertEqual(snapshot.assetHashes["images/review.png"], sha256_file(copied))
        self.assertEqual((Path(snapshot.workDir) / "assets/tables/review.xml").read_bytes(), table.read_bytes())
        from doc_tool.application.snapshot_views import build_snapshot_views
        views = build_snapshot_views(snapshot, self.work / "preview")
        self.assertTrue(views.ok, views.warnings)
        self.assertFalse(any("图片缺失" in item.get("message", "") for item in views.previewWarnings))

    def test_snapshot_rejects_work_directory_over_source_project(self):
        before = _project_tree_state(self.project)
        with self.assertRaises(ValueError):
            capture_snapshot(self.project, work_root=self.project)
        self.assertEqual(_project_tree_state(self.project), before)

    def test_saved_mode_ignores_buffer_edits(self):
        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        buffers = {target: "只存在于缓冲。\n"}
        snapshot = capture_snapshot(
            self.project, source_mode=SOURCE_MODE_SAVED, buffer_texts=buffers,
        )
        self.assertEqual(snapshot.unsavedChapters, [])
        written = (Path(snapshot.workDir) / "content" / target).read_text(encoding="utf-8")
        self.assertNotIn("只存在于缓冲", written)
        self.assertEqual(written, (self.project / "content" / "general" / target).read_text(encoding="utf-8"))
        self.assertIn("已保存版本", snapshot.source_description())

    def test_scope_selects_chapters_in_project_order(self):
        content_root = self.project / "content" / "general"
        rels = [rel for rel, _path in discover_chapters(content_root)]
        self.assertGreaterEqual(len(rels), 2, rels)
        first, second = rels[0], rels[1]
        scope = ExportScope(kind=SCOPE_CHAPTERS, chapters=[second, first])
        snapshot = capture_snapshot(self.project, scope=scope, source_mode=SOURCE_MODE_SAVED)
        self.assertEqual(snapshot.orderedChapters, [first, second])
        files = [rel for rel, _path in discover_chapters(Path(snapshot.workDir) / "content")]
        self.assertEqual(sorted(files), sorted(snapshot.orderedChapters))
        current = capture_snapshot(
            self.project,
            scope=ExportScope(kind=SCOPE_CURRENT_CHAPTER, current=second),
            source_mode=SOURCE_MODE_SAVED,
        )
        self.assertEqual(current.orderedChapters, [second])
        self.assertEqual(len(current.omittedChapters), len(rels) - 1)

    def test_cache_key_tracks_content_and_scope(self):
        base = capture_snapshot(self.project, source_mode=SOURCE_MODE_SAVED)
        again = capture_snapshot(self.project, source_mode=SOURCE_MODE_SAVED)
        self.assertEqual(base.cacheKey, again.cacheKey)
        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        edited = capture_snapshot(
            self.project, source_mode=SOURCE_MODE_CURRENT_BUFFER,
            buffer_texts={target: "改了。\n"},
        )
        self.assertNotEqual(base.cacheKey, edited.cacheKey)
        self.assertEqual(edited.cacheKey, snapshot_cache_key(edited))

    def test_source_updated_detection(self):
        snapshot = capture_snapshot(self.project, source_mode=SOURCE_MODE_SAVED)
        self.assertFalse(mark_source_updated(snapshot))
        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter = self.project / "content" / "general" / target
        chapter.write_text("磁盘后来改了。\n", encoding="utf-8")
        self.assertTrue(mark_source_updated(snapshot))

    def test_mixed_standalone_index_and_subchapter_order_preserved_in_export(self):
        """仅含 _index.md 的独立章节与含子节章节混排时，整份导出顺序不得乱序。"""
        import re
        import xml.etree.ElementTree as ET
        from doc_tool.domain.manifest import ProjectManifest

        content = self.project / "content" / "general"
        for child in list(content.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            elif child.suffix == ".md":
                child.unlink()
        (content / "第1章 前言").mkdir(parents=True)
        (content / "第1章 前言" / "_index.md").write_text("前言正文。\n", encoding="utf-8")
        (content / "第2章 概述").mkdir(parents=True)
        (content / "第2章 概述" / "_index.md").write_text("概述引文。\n", encoding="utf-8")
        (content / "第2章 概述" / "2.1 背景.md").write_text("背景正文。\n", encoding="utf-8")
        (content / "第3章 术语").mkdir(parents=True)
        (content / "第3章 术语" / "_index.md").write_text("术语正文。\n", encoding="utf-8")
        (content / "第10章 附录").mkdir(parents=True)
        (content / "第10章 附录" / "_index.md").write_text("附录引文。\n", encoding="utf-8")
        (content / "第10章 附录" / "10.1 详表.md").write_text("详表正文。\n", encoding="utf-8")
        (content / "第11章 结语").mkdir(parents=True)
        (content / "第11章 结语" / "_index.md").write_text("结语正文。\n", encoding="utf-8")

        manifest = ProjectManifest.load(self.project)
        manifest.chapters = []
        manifest.save(self.project)

        out_dir = self.work / "mixed-order-out"
        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX, FORMAT_HTML, FORMAT_SOURCE_ZIP],
            source_mode=SOURCE_MODE_SAVED,
            destination=str(out_dir),
        )
        report = run_project_export(req, skip_word_refresh=True)
        snap_manifest = ProjectManifest.load(Path(report.snapshotWorkDir))
        self.assertEqual(snap_manifest.chapters, [])

        docx_res = report.result_for(FORMAT_DOCX)
        self.assertTrue(docx_res and docx_res.usable, docx_res)
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        h1_style = str((manifest.headingStyles or {}).get(1, "Heading1"))
        with zipfile.ZipFile(docx_res.path) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        h1_titles = []
        for p_node in root.findall(f".//{w}p"):
            ps = p_node.find(f"{w}pPr/{w}pStyle")
            if ps is not None and ps.attrib.get(f"{w}val") == h1_style:
                h1_titles.append("".join(t.text or "" for t in p_node.findall(f".//{w}t")).strip())
        self.assertEqual(h1_titles, ["前言", "概述", "术语", "附录", "结语"])

        html_res = report.result_for(FORMAT_HTML)
        self.assertTrue(html_res and html_res.usable, html_res)
        sections = re.findall(r'data-rel-path="([^"]+)"', Path(html_res.path).read_text(encoding="utf-8"))
        self.assertEqual(
            sections,
            [
                "第1章 前言/_index.md",
                "第2章 概述/_index.md",
                "第2章 概述/2.1 背景.md",
                "第3章 术语/_index.md",
                "第10章 附录/_index.md",
                "第10章 附录/10.1 详表.md",
                "第11章 结语/_index.md",
            ],
        )

        zip_res = report.result_for(FORMAT_SOURCE_ZIP)
        self.assertTrue(zip_res and zip_res.usable, zip_res)
        with zipfile.ZipFile(zip_res.path) as z:
            names = set(z.namelist())
        for expected in (
            "content/第1章 前言/_index.md",
            "content/第3章 术语/_index.md",
            "content/第11章 结语/_index.md",
        ):
            self.assertIn(expected, names)

    def test_index_only_project_current_chapter_and_retry(self):
        """全部章节均为 _index.md 时，发现、未保存统计、当前章范围与原轮补导出均正常。"""
        from doc_tool.domain.manifest import ProjectManifest

        content = self.project / "content" / "general"
        for child in list(content.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            elif child.suffix == ".md":
                child.unlink()
        (content / "第1章 前言").mkdir(parents=True)
        (content / "第1章 前言" / "_index.md").write_text("第一章唯一正文。\n", encoding="utf-8")
        (content / "第2章 简介").mkdir(parents=True)
        (content / "第2章 简介" / "_index.md").write_text("第二章唯一正文。\n", encoding="utf-8")
        manifest = ProjectManifest.load(self.project)
        manifest.chapters = []
        manifest.save(self.project)

        rels = [rel for rel, _ in discover_chapters(content)]
        self.assertEqual(rels, ["第1章 前言/_index.md", "第2章 简介/_index.md"])
        self.assertEqual(
            count_unsaved(content, {"第1章 前言/_index.md": "改写未保存\n"}),
            ["第1章 前言/_index.md"],
        )

        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX, FORMAT_PDF],
            scope=ExportScope(kind=SCOPE_CURRENT_CHAPTER, current="第1章 前言/_index.md"),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "idx-only-out"),
        )
        rep = run_project_export(req, skip_word_refresh=True)
        with zipfile.ZipFile(rep.result_for(FORMAT_DOCX).path) as z:
            doc_xml = z.read("word/document.xml").decode("utf-8", errors="replace")
        self.assertIn("第一章唯一正文", doc_xml)
        self.assertNotIn("第二章唯一正文", doc_xml)

        retried = retry_export_formats(rep, [FORMAT_HTML], skip_word_refresh=True)
        html_res = retried.result_for(FORMAT_HTML)
        self.assertTrue(html_res and html_res.usable, retried.warnings)
        self.assertIn("第一章唯一正文", Path(html_res.path).read_text(encoding="utf-8"))

    def test_custom_manifest_chapters_order_and_parent_index_current_scope(self):
        """显式 chapters 顺序在快照构建/HTML/选章列表保持一致；当前章为父 _index.md 不扩范围。"""
        import re
        import xml.etree.ElementTree as ET
        from doc_tool.application.effective_snapshot import discover_export_chapters
        from doc_tool.domain.manifest import ProjectManifest

        content = self.project / "content" / "general"
        (content / "第1章 引言" / "_index.md").write_text("引言父章节独有文本。\n", encoding="utf-8")
        (content / "第2章 设计" / "_index.md").write_text("设计父章节独有文本。\n", encoding="utf-8")
        child_text = (content / "第1章 引言" / "1.1 目的.md").read_text(encoding="utf-8").strip()
        manifest = ProjectManifest.load(self.project)
        manifest.chapters = ["第2章 设计/2.1 架构.md", "第1章 引言/1.1 目的.md"]
        manifest.save(self.project)

        selectable = [rel for rel, _ in discover_export_chapters(content, manifest=manifest)]
        self.assertEqual(
            selectable,
            [
                "第2章 设计/_index.md",
                "第2章 设计/2.1 架构.md",
                "第1章 引言/_index.md",
                "第1章 引言/1.1 目的.md",
            ],
        )

        rep = run_project_export(
            ExportRequest(
                project_root=str(self.project),
                formats=[FORMAT_DOCX, FORMAT_HTML],
                source_mode=SOURCE_MODE_SAVED,
                destination=str(self.work / "reordered-out"),
            ),
            skip_word_refresh=True,
        )
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        h1_style = str((manifest.headingStyles or {}).get(1, "Heading1"))
        with zipfile.ZipFile(rep.result_for(FORMAT_DOCX).path) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        h1_titles = [
            "".join(t.text or "" for t in p_node.findall(f".//{w}t")).strip()
            for p_node in root.findall(f".//{w}p")
            if p_node.find(f"{w}pPr/{w}pStyle") is not None
            and p_node.find(f"{w}pPr/{w}pStyle").attrib.get(f"{w}val") == h1_style
        ]
        self.assertEqual(h1_titles, ["设计", "引言"])

        sections = re.findall(
            r'data-rel-path="([^"]+)"',
            Path(rep.result_for(FORMAT_HTML).path).read_text(encoding="utf-8"),
        )
        self.assertEqual([s for s in sections if s != "_revision_record.md"], selectable)

        parent_only = run_project_export(
            ExportRequest(
                project_root=str(self.project),
                formats=[FORMAT_DOCX],
                scope=ExportScope(kind=SCOPE_CURRENT_CHAPTER, current="第1章 引言/_index.md"),
                source_mode=SOURCE_MODE_SAVED,
                destination=str(self.work / "parent-idx-out"),
            ),
            skip_word_refresh=True,
        )
        with zipfile.ZipFile(parent_only.result_for(FORMAT_DOCX).path) as z:
            body_text = z.read("word/document.xml").decode("utf-8", errors="replace")
        self.assertIn("引言父章节独有文本", body_text)
        self.assertNotIn("设计父章节独有文本", body_text)
        if child_text:
            self.assertNotIn(child_text, body_text)

    def test_capture_source_verification_on_read_bytes(self):
        """Task 12.3: 在用于导出的同一份读取字节上验证确认时来源。"""
        from doc_tool.application.effective_snapshot import sha256_text
        from doc_tool.application.intake_contract import (
            ExportRequest, FORMAT_DOCX, STATUS_FAILED,
        )
        from doc_tool.application.project_export import run_project_export

        target_rel = self._chapter_rel("1.md")
        content_root = self.project / "content" / "general"
        chapter_path = content_root / target_rel
        old_text = chapter_path.read_text(encoding="utf-8")
        old_hash = sha256_text(old_text)

        # 1. 模拟确认后到读取间被外部修改：预期摘要不符，抛出异常并带原章节与原因
        chapter_path.write_text("# 外部篡改正文\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            capture_snapshot(
                self.project,
                source_mode=SOURCE_MODE_SAVED,
                expected_hashes={target_rel: old_hash},
            )
        self.assertIn(target_rel, str(ctx.exception))
        self.assertIn("不一致", str(ctx.exception))

        # 2. 通过 run_project_export 触发：不进入构建，不伪造 captureId，保留输入准备失败阶段
        request = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            destination=str(self.project / "output"),
            source_mode=SOURCE_MODE_SAVED,
        )
        report = run_project_export(
            request,
            expected_hashes={target_rel: old_hash},
            skip_word_refresh=True,
        )
        self.assertEqual(report.captureId, "", "捕获未成功不得伪造 captureId")
        self.assertEqual(report.diagnostics.get("failedStage"), "prepare")
        self.assertEqual(report.diagnostics.get("errorCode"), "E1001")
        self.assertEqual(report.results[0].status, STATUS_FAILED)
        self.assertIn(target_rel, report.warnings[0])

        # 3. 模拟文件不可读/被删除：抛出 IOError 并指明章节
        chapter_path.unlink()
        with self.assertRaises(IOError) as ctx_io:
            capture_snapshot(
                self.project,
                source_mode=SOURCE_MODE_SAVED,
                expected_hashes={target_rel: old_hash},
            )
        self.assertIn(target_rel, str(ctx_io.exception))
        self.assertIn("不可读或已删除", str(ctx_io.exception))

        # 4. 恢复文件并成功导出后，继续修改源文件不改变已生成的快照与成果
        chapter_path.write_text(old_text, encoding="utf-8")
        succ_report = run_project_export(
            request,
            skip_word_refresh=True,
        )
        self.assertTrue(succ_report.captureId)
        old_snap_hash = succ_report.results[0].sha256

        # 编辑正文
        chapter_path.write_text("# 导出后继续编辑的内容\n", encoding="utf-8")
        self.assertEqual(succ_report.results[0].sha256, old_snap_hash, "已成功捕获后继续编辑不改变本轮产物")

        # 5. 原捕获重试不读新磁盘
        retried = run_project_export(
            request,
            prior=succ_report,
            only_formats=[FORMAT_DOCX],
            skip_word_refresh=True,
        )
        self.assertEqual(retried.captureId, succ_report.captureId, "原内容重试复用旧快照，不读新磁盘")

    def test_cross_template_snapshot_preserves_source_numbering_and_validates_padded_headings(self):
        """跨模板导出时快照保留源模板列表定义，并同步校验缺省深层标题映射。"""
        import xml.etree.ElementTree as ET
        from doc_tool.adapters.kernel import build_with_project, validate_with_project
        from doc_tool.application.intake_contract import TEMPLATE_KIND_EXISTING, TemplateSelection
        from doc_tool.domain.manifest import ProjectManifest
        from doc_tool.domain.paths import ProjectPaths

        manifest = ProjectManifest.load(self.project)
        orig_tpl = self.project / manifest.relative_template_docx()
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

        # 1. 为项目原模板注入 numId=18 列表定义（带源模板特有的 nsid/pStyle）
        patched_orig_tpl = self.work / "orig-patched.docx"
        with zipfile.ZipFile(orig_tpl, "r") as zin, zipfile.ZipFile(patched_orig_tpl, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/numbering.xml":
                    nroot = ET.fromstring(data)
                    ab = ET.Element(f"{w}abstractNum", {f"{w}abstractNumId": "39"})
                    ET.SubElement(ab, f"{w}nsid", {f"{w}val": "70A40911"})
                    lvl = ET.SubElement(ab, f"{w}lvl", {f"{w}ilvl": "0"})
                    ET.SubElement(lvl, f"{w}start", {f"{w}val": "1"})
                    ET.SubElement(lvl, f"{w}numFmt", {f"{w}val": "decimal"})
                    ET.SubElement(lvl, f"{w}pStyle", {f"{w}val": "91"})
                    ET.SubElement(lvl, f"{w}lvlText", {f"{w}val": "第%1条"})
                    first_num = nroot.find(f"{w}num")
                    if first_num is not None:
                        nroot.insert(list(nroot).index(first_num), ab)
                    else:
                        nroot.append(ab)
                    num_el = ET.SubElement(nroot, f"{w}num", {f"{w}numId": "18"})
                    ET.SubElement(num_el, f"{w}abstractNumId", {f"{w}val": "39"})
                    data = ET.tostring(nroot, xml_declaration=True, encoding="UTF-8")
                zout.writestr(item.filename, data)
        shutil.copy2(str(patched_orig_tpl), str(orig_tpl))

        # 2. 章节加入 H6 标题与引用 numId=18 的复杂表格
        table_path = self.project / manifest.relative_table_root() / "tbl_num18.xml"
        table_path.parent.mkdir(parents=True, exist_ok=True)
        table_path.write_text(
            '<w:tbl xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:tr><w:tc><w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="18"/></w:numPr></w:pPr>'
            '<w:r><w:t>复杂表格条款</w:t></w:r></w:p></w:tc></w:tr></w:tbl>',
            encoding="utf-8",
        )
        rel = self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter = self.project / manifest.relative_content_root() / rel
        chapter.write_text(
            "### 子节详情\n\n#### 布局\n\n##### 概览\n\n###### 起始页\n\n<!-- TABLE:1:tbl_num18.xml -->\n",
            encoding="utf-8",
        )

        # 3. 构造外部模板：仅定义 Heading 1..4（缺 H5/H6），且 numId=1 的 ilvl=5 为 none（且无 numId=18）
        base_ext = self.work / "ext_base.docx"
        ext_tpl = self.work / "ext_tpl.docx"
        fixtures.build_docx(base_ext, [("h1", "占位章"), ("p", "占位正文")])
        ext_styles = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '  <w:style w:type="paragraph" w:styleId="1" w:default="1"><w:name w:val="Normal"/></w:style>'
            '  <w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 1"/>'
            '    <w:pPr><w:pageBreakBefore/><w:numPr><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
            '  <w:style w:type="paragraph" w:styleId="4"><w:name w:val="heading 2"/>'
            '    <w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
            '  <w:style w:type="paragraph" w:styleId="5"><w:name w:val="heading 3"/>'
            '    <w:pPr><w:numPr><w:ilvl w:val="2"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
            '  <w:style w:type="paragraph" w:styleId="6"><w:name w:val="heading 4"/>'
            '    <w:link w:val="6Char"/><w:pPr><w:numPr><w:ilvl w:val="3"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="3"/></w:pPr></w:style>'
            '  <w:style w:type="character" w:styleId="6Char"><w:name w:val="标题 4 Char"/></w:style>'
            '</w:styles>'
        ).encode("utf-8")
        ext_numbering = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '  <w:abstractNum w:abstractNumId="0">'
            '    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:suff w:val="nothing"/><w:lvlText w:val="第%1章 "/></w:lvl>'
            '    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>'
            '    <w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3"/></w:lvl>'
            '    <w:lvl w:ilvl="3"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3.%4"/><w:pPr><w:tabs><w:tab w:val="left" w:pos="1080"/></w:tabs><w:ind w:left="0"/></w:pPr></w:lvl>'
            '    <w:lvl w:ilvl="4"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3.%4.%5"/><w:pPr><w:tabs><w:tab w:val="left" w:pos="1440"/></w:tabs><w:ind w:left="0"/></w:pPr></w:lvl>'
            '    <w:lvl w:ilvl="5"><w:start w:val="1"/><w:numFmt w:val="none"/><w:suff w:val="nothing"/><w:lvlText w:val=""/><w:pPr><w:ind w:left="0"/></w:pPr></w:lvl>'
            '  </w:abstractNum>'
            '  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            '  <w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
            '</w:numbering>'
        ).encode("utf-8")
        with zipfile.ZipFile(base_ext, "r") as zin, zipfile.ZipFile(ext_tpl, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    data = data.replace(b'w:val="Heading1"', b'w:val="2"')
                elif item.filename == "word/styles.xml":
                    data = ext_styles
                elif item.filename == "word/numbering.xml":
                    data = ext_numbering
                zout.writestr(item.filename, data)
        ext_sha_before = sha256_file(ext_tpl)

        snapshot = capture_snapshot(
            self.project,
            source_mode=SOURCE_MODE_SAVED,
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_EXISTING,
                template_path=str(ext_tpl),
                template_sha256=ext_sha_before,
                template_name=ext_tpl.name,
            ),
        )
        self.assertEqual(sha256_file(ext_tpl), ext_sha_before, "外部源模板文件不得被修改")
        snap_root = Path(snapshot.workDir)
        self.assertTrue((snap_root / ".source-numbering.xml").is_file())

        snap_manifest = ProjectManifest.load(snap_root)
        self.assertEqual(len(set(snap_manifest.headingStyles.values())), 6, snap_manifest.headingStyles)
        self.assertEqual(snap_manifest.headingStyles.get(5), "Heading5")
        self.assertEqual(snap_manifest.headingStyles.get(6), "Heading6")

        snap_paths = ProjectPaths(snap_root)
        built_docx = build_with_project(snap_manifest, snap_paths)
        report_path = snap_root / "logs" / "cross-template-pre.md"
        ok = validate_with_project(
            snap_manifest,
            snap_paths,
            output_override=built_docx,
            require_refreshed=False,
            report_override=str(report_path),
        )
        self.assertTrue(ok, report_path.read_text(encoding="utf-8"))

        with zipfile.ZipFile(built_docx) as zf:
            out_doc = ET.fromstring(zf.read("word/document.xml"))
            out_styles = ET.fromstring(zf.read("word/styles.xml"))
            out_num = ET.fromstring(zf.read("word/numbering.xml"))

        # 验证 H5/H6 段落均获得了真正独立的 Heading5 / Heading6 样式，未坍缩为 H4("6")
        p_styles_by_text = {}
        for p_node in out_doc.findall(f".//{w}body/{w}p"):
            txt = "".join(t.text or "" for t in p_node.iter(f"{w}t")).strip()
            ps = p_node.find(f"{w}pPr/{w}pStyle")
            if txt and ps is not None:
                p_styles_by_text[txt] = ps.get(f"{w}val")
        self.assertEqual(p_styles_by_text.get("概览"), "Heading5")
        self.assertEqual(p_styles_by_text.get("起始页"), "Heading6")

        # 验证 styles.xml 与 numId=1 的 ilvl=5 已启用 6 级小数编号
        st_by_id = {s.get(f"{w}styleId"): s for s in out_styles.findall(f"{w}style")}
        self.assertEqual(st_by_id["Heading5"].find(f"{w}pPr/{w}outlineLvl").get(f"{w}val"), "4")
        self.assertEqual(st_by_id["Heading6"].find(f"{w}pPr/{w}outlineLvl").get(f"{w}val"), "5")
        self.assertIsNone(st_by_id["Heading5"].find(f"{w}link"))

        num1 = next(n for n in out_num.findall(f"{w}num") if n.get(f"{w}numId") == "1")
        abs0 = next(a for a in out_num.findall(f"{w}abstractNum") if a.get(f"{w}abstractNumId") == num1.find(f"{w}abstractNumId").get(f"{w}val"))
        lvl5 = next(l for l in abs0.findall(f"{w}lvl") if l.get(f"{w}ilvl") == "5")
        self.assertEqual(lvl5.find(f"{w}numFmt").get(f"{w}val"), "decimal")
        self.assertEqual(lvl5.find(f"{w}lvlText").get(f"{w}val"), "%1.%2.%3.%4.%5.%6")
        self.assertIsNone(lvl5.find(f"{w}suff"))
        num18 = next(
            (n for n in out_num.findall(f"{w}num") if n.get(f"{w}numId") == "18"),
            None,
        )
        self.assertIsNotNone(num18)
        abs18_id = num18.find(f"{w}abstractNumId").get(f"{w}val")
        abs18 = next(
            a for a in out_num.findall(f"{w}abstractNum") if a.get(f"{w}abstractNumId") == abs18_id
        )
        self.assertEqual(abs18.find(f"{w}lvl/{w}lvlText").get(f"{w}val"), "第%1条")
        self.assertIsNone(abs18.find(f"{w}nsid"))
        self.assertIsNone(abs18.find(f"{w}lvl/{w}pStyle"))


class ExportTests(_SharedProjectMixin, unittest.TestCase):
    """多格式出稿；默认诊断构建（不依赖 Word 刷新）以保证可重复。"""

    def setUp(self):
        self.work = fixtures.scratch_dir("export")
        self.project = self._new_project()
        self.out = self.work / "out"
        self.out.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        fixtures.cleanup(self.work)

    def _request(self, **kwargs):
        payload = dict(
            project_root=str(self.project),
            formats=[FORMAT_DOCX, FORMAT_HTML, FORMAT_PDF, FORMAT_SOURCE_ZIP],
            source_mode=SOURCE_MODE_CURRENT_BUFFER,
            destination=str(self.out),
        )
        payload.update(kwargs)
        return ExportRequest(**payload)

    def test_multi_format_partial_success_keeps_usable_results(self):
        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        buffers = {target: "导出前未保存的修改。\n"}
        before = _project_tree_state(self.project)
        report = run_project_export(
            self._request(), buffer_texts=buffers, skip_word_refresh=True,
        )
        docx = report.result_for(FORMAT_DOCX)
        html = report.result_for(FORMAT_HTML)
        pdf = report.result_for(FORMAT_PDF)
        package = report.result_for(FORMAT_SOURCE_ZIP)
        self.assertEqual(docx.status, STATUS_PENDING_REFRESH)
        self.assertTrue(docx.usable and Path(docx.path).is_file())
        self.assertEqual(html.status, STATUS_READY)
        self.assertTrue(Path(html.path).is_file())
        # 有 Word 时 PDF 由本轮 DOCX 转换成功；无 Word 时明确待转换
        self.assertIn(pdf.status, (STATUS_READY, STATUS_PENDING_CONVERT))
        if pdf.status == STATUS_READY:
            self.assertTrue(Path(pdf.path).is_file())
        else:
            self.assertIn("待转换", pdf.message)
        self.assertTrue(Path(package.path).is_file())
        self.assertEqual(report.unsavedChapters, [target])
        # 源项目正文/资源/底模未被改写
        self.assertEqual(_project_tree_state(self.project), before)
        # 索引：同轮 captureId、范围与来源可查
        index = self.out / INDEX_NAME
        self.assertTrue(index.is_file())
        data = json.loads(index.read_text(encoding="utf-8"))
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(data["captureId"], report.captureId)
        self.assertEqual(data["sourceMode"], SOURCE_MODE_CURRENT_BUFFER)
        reloaded = read_export_index(self.out)
        self.assertEqual(reloaded.captureId, report.captureId)
        self.assertEqual(
            sorted(item.format for item in reloaded.results),
            sorted([FORMAT_DOCX, FORMAT_HTML, FORMAT_PDF, FORMAT_SOURCE_ZIP]),
        )

    def test_retry_only_failed_format_reuses_original_round(self):
        report = run_project_export(self._request(), skip_word_refresh=True)
        docx_before = report.result_for(FORMAT_DOCX).path
        # 源正文后来改了：补 PDF 仍必须用原轮快照，不混入新正文
        chapter = self.project / "content" / "general" / self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter.write_text("后来大改。\n", encoding="utf-8")
        retried = retry_export_formats(
            report, [FORMAT_PDF], skip_word_refresh=True,
        )
        self.assertEqual(retried.captureId, report.captureId)
        self.assertEqual(retried.result_for(FORMAT_DOCX).path, docx_before)
        self.assertEqual(retried.result_for(FORMAT_PDF).attempts >= 1, True)
        self.assertEqual(
            Path(retried.snapshotWorkDir), Path(report.snapshotWorkDir),
        )

    def test_same_name_uses_new_safe_name_instead_of_overwriting(self):
        first = run_project_export(self._request(), skip_word_refresh=True)
        second = run_project_export(self._request(), skip_word_refresh=True)
        self.assertNotEqual(
            first.result_for(FORMAT_DOCX).path, second.result_for(FORMAT_DOCX).path,
        )
        self.assertTrue(Path(first.result_for(FORMAT_DOCX).path).is_file())
        self.assertTrue(Path(second.result_for(FORMAT_DOCX).path).is_file())

    def test_invalid_destination_falls_back_and_keeps_settings(self):
        report = run_project_export(
            self._request(destination="Z:/definitely-missing/dir"),
            skip_word_refresh=True,
        )
        self.assertTrue(Path(report.destination).is_dir())
        self.assertTrue(any("已改用" in item for item in report.warnings), report.warnings)
        self.assertEqual(report.result_for(FORMAT_DOCX).status, STATUS_PENDING_REFRESH)

    def test_cancel_keeps_completed_formats(self):
        from doc_tool.domain.cancellation import CancellationToken

        token = CancellationToken()
        calls = {"count": 0}

        def progress(fmt, detail):
            calls["count"] += 1
            if calls["count"] >= 2:
                token.request_cancel()

        report = run_project_export(
            self._request(formats=[FORMAT_DOCX, FORMAT_HTML, FORMAT_PDF]),
            skip_word_refresh=True, cancel_token=token, progress=progress,
        )
        self.assertTrue(report.usable_results())
        self.assertTrue(any(
            item.status == "cancelled" for item in report.results
        ), [item.status for item in report.results])

    def test_scope_and_summary_report_actual_range(self):
        target = self._chapter_rel("第2章 设计/2.1 架构.md")
        report = run_project_export(
            self._request(
                scope=ExportScope(kind=SCOPE_CURRENT_CHAPTER, current=target),
                formats=[FORMAT_HTML],
            ),
            skip_word_refresh=True,
        )
        lines = "\n".join(report.summary_lines())
        self.assertIn("当前章", lines)
        self.assertIn("输出位置", lines)

    def test_source_package_is_portable_and_excludes_user_data(self):
        target = self.work / "pkg" / "项目源码包.zip"
        outcome = build_source_package(self.project, target, include_original=False)
        self.assertTrue(outcome.ok, outcome.message)
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
            self.assertIn("project.yml", names)
            self.assertTrue(any(name.startswith("content/") for name in names))
            self.assertTrue(any(name.startswith("template/") for name in names))
            self.assertNotIn("original/source.docx", names)
            self.assertFalse(any(".git" in name for name in names))
            self.assertFalse(any("__pycache__" in name for name in names))
            manifest = json.loads(archive.read("source-package.json").decode("utf-8"))
        self.assertTrue(manifest["selfContained"])
        # 搬到另一目录后可再次打开（清单相对路径可解析）
        moved = self.work / "moved"
        moved.mkdir()
        with zipfile.ZipFile(target) as archive:
            archive.extractall(moved)
        from doc_tool.domain.manifest import ProjectManifest

        manifest_obj = ProjectManifest.load(moved)
        self.assertEqual(manifest_obj.documentType, "general")
        self.assertTrue((moved / "project.yml").is_file())
        self.assertTrue(list((moved / "content").rglob("*.md")))

    def test_source_package_reports_missing_resource(self):
        chapter = self.project / "content" / "general" / self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter.write_text("正文。\n\n![缺图](images/none.png)\n", encoding="utf-8")
        target = self.work / "pkg2.zip"
        outcome = build_source_package(self.project, target)
        self.assertTrue(outcome.ok)
        self.assertIn("images/none.png", outcome.missing)
        with zipfile.ZipFile(target) as archive:
            manifest = json.loads(archive.read("source-package.json").decode("utf-8"))
        self.assertFalse(manifest["selfContained"])

    def test_source_package_keeps_assets_and_parent_body_when_moved(self):
        from doc_tool.domain.manifest import ProjectManifest
        manifest = ProjectManifest.load(self.project)
        image = self.project / manifest.relative_asset_root() / "images" / "review.png"
        fixtures.tiny_png(image)
        rel = self._chapter_rel("第1章 引言/1.1 目的.md")
        chapter = self.project / manifest.relative_content_root() / rel
        chapter.write_text(chapter.read_text(encoding="utf-8") + "\n![图](images/review.png)\n", encoding="utf-8")
        index = chapter.parent / "_index.md"
        index.write_text("父章节的正文。\n", encoding="utf-8")
        table = self.project / manifest.relative_table_root() / "review.xml"
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text('<w:tbl xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>', encoding="utf-8")
        chapter.write_text(chapter.read_text(encoding="utf-8") + "\n<!-- TABLE:1:review.xml -->\n", encoding="utf-8")
        outcome = build_source_package(self.project, self.work / "with-assets.zip")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(outcome.missing, [])
        with zipfile.ZipFile(outcome.path) as archive:
            self.assertEqual(archive.read("assets/images/review.png"), image.read_bytes())
            self.assertEqual(archive.read("assets/tables/review.xml"), table.read_bytes())
            self.assertEqual(archive.read("content/" + (Path(rel).parent / "_index.md").as_posix()), index.read_bytes())


class SnapshotViewTests(_SharedProjectMixin, unittest.TestCase):
    """CORE-E 5.3：预览与检查基于同一份有效快照。"""

    def setUp(self):
        self.work = fixtures.scratch_dir("views")
        self.project = self._new_project()

    def tearDown(self):
        fixtures.cleanup(self.work)

    def test_preview_uses_same_snapshot_content_as_export(self):
        from doc_tool.application.snapshot_views import build_snapshot_views

        target = self._chapter_rel("第1章 引言/1.1 目的.md")
        buffers = {target: "预览与出稿共用的内容。\n"}
        snapshot = capture_snapshot(
            self.project, source_mode=SOURCE_MODE_CURRENT_BUFFER, buffer_texts=buffers,
        )
        views = build_snapshot_views(snapshot, self.work / "views-out")
        self.assertTrue(views.ok, views.warnings)
        self.assertEqual(views.captureId, snapshot.captureId)
        preview = Path(views.previewIndex).read_text(encoding="utf-8", errors="replace")
        self.assertIn("预览与出稿共用的内容", preview)
        # 快照本身未被预览改写
        self.assertEqual(
            (Path(snapshot.workDir) / "content" / target).read_text(encoding="utf-8"),
            buffers[target],
        )
        self.assertTrue(views.summary_lines())


class ReadonlyAndActionTests(_SharedProjectMixin, unittest.TestCase):
    """C-6/U-7：只读项目外部出稿，项目内无新增写入；结果给直接动作。"""

    def setUp(self):
        self.work = fixtures.scratch_dir("readonly")
        self.project = self._new_project()

    def tearDown(self):
        fixtures.cleanup(self.work)

    def test_readonly_project_exports_to_external_dir_without_writing_inside(self):
        import yaml

        from doc_tool.domain.manifest import ProjectManifest

        manifest_file = self.project / "project.yml"
        payload = yaml.safe_load(manifest_file.read_text(encoding="utf-8"))
        payload["schemaVersion"] = int(manifest_file.read_text(encoding="utf-8").count("") or 0) and payload["schemaVersion"]
        payload["schemaVersion"] = 92  # 高于当前应用可写版本 -> 只读
        manifest_file.write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8",
        )
        self.assertFalse(ProjectManifest.load(self.project).is_writable())
        before = sorted(p.relative_to(self.project).as_posix() for p in self.project.rglob("*"))
        external = self.work / "交付目录"
        report = run_project_export(
            ExportRequest(
                project_root=str(self.project), formats=[FORMAT_DOCX, FORMAT_HTML],
                destination=str(external),
            ),
            skip_word_refresh=True,
        )
        self.assertTrue(report.usable_results())
        self.assertTrue(Path(report.destination).is_dir())
        after = sorted(p.relative_to(self.project).as_posix() for p in self.project.rglob("*"))
        self.assertEqual(before, after)
        self.assertTrue(report.readonlyProject)

    def test_action_items_are_direct_and_limited(self):
        from doc_tool.application.import_record import (
            ImportRecord, HANDLING_ORIGINAL_ONLY, HANDLING_PLACEHOLDER,
        )
        from doc_tool.application.intake_contract import PreservationFinding

        record = ImportRecord(findings=[
            PreservationFinding("image", HANDLING_PLACEHOLDER, target_chapter="第1章"),
            PreservationFinding("formula", HANDLING_ORIGINAL_ONLY, target_chapter="第1章"),
            PreservationFinding("textbox", HANDLING_ORIGINAL_ONLY, target_chapter="第2章"),
            PreservationFinding("footnote", HANDLING_ORIGINAL_ONLY, target_chapter="第2章"),
        ])
        actions = record.result_actions()
        self.assertEqual(len(actions), 3)
        kinds = {item["kind"] for item in actions}
        self.assertIn("replace-image", kinds)
        self.assertIn("view-original", kinds)
        for item in actions:
            self.assertTrue(item["action"])
            self.assertTrue(item["label"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
