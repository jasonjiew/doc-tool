# -*- coding: utf-8 -*-
"""Export names and one-round Word document properties."""
from __future__ import annotations

import os
import shutil
import sys
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "scripts" / "tests")]

from lxml import etree
from scripts.tests import core_fixtures as fixtures
from doc_tool.application.export.document_properties import inspect_document_properties
from doc_tool.application.intake_contract import ExportRequest, ExportScope, FORMAT_DOCX, SOURCE_MODE_CURRENT_BUFFER, SOURCE_MODE_SAVED
from doc_tool.application.project_export import run_project_export
from doc_tool.domain.manifest import ProjectManifest

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CP = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
VT = "{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}"
DC = "{http://purl.org/dc/elements/1.1/}"


def _add_template_fields(path: Path) -> None:
    from docx import Document
    from scripts.build_docx import update_custom_properties

    doc = Document(str(path))
    paragraph = doc.sections[0].header.paragraphs[0]
    field = etree.SubElement(paragraph._p, W + "fldSimple", {W + "instr": ' DOCPROPERTY "项目" '})
    etree.SubElement(etree.SubElement(field, W + "r"), W + "t").text = "原项目"
    doc.save(str(path))
    with zipfile.ZipFile(path) as archive:
        items = {name: archive.read(name) for name in archive.namelist()}
    update_custom_properties(items, {"documentNo": "TEST-001", "documentName": "原文件", "documentVersion": "1.0"})
    custom = etree.fromstring(items["docProps/custom.xml"])
    prop = etree.SubElement(custom, CP + "property", {"fmtid": "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}", "pid": "100", "name": "项目"})
    etree.SubElement(prop, VT + "lpwstr").text = "原项目"
    prop = etree.SubElement(custom, CP + "property", {"fmtid": "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}", "pid": "101", "name": "级别"})
    etree.SubElement(prop, VT + "i4").text = "2"
    items["docProps/custom.xml"] = etree.tostring(custom, xml_declaration=True, encoding="UTF-8", standalone=True)
    core = etree.fromstring(items["docProps/core.xml"])
    category = core.find("{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}category")
    if category is not None:
        core.remove(category)
    subject = core.find(DC + "subject")
    if subject is None:
        subject = etree.SubElement(core, DC + "subject")
    subject.text = "原主题"
    items["docProps/core.xml"] = etree.tostring(core, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in items.items():
            archive.writestr(name, data)


class ExportDocumentFieldsTests(unittest.TestCase):
    def setUp(self):
        self.work = fixtures.scratch_dir("export-document-fields")
        self.addCleanup(fixtures.cleanup, self.work)
        self.project = fixtures.two_chapter_project(self.work / "project")
        self.manifest = ProjectManifest.load(self.project)
        self.manifest.documentNo = "DOC-REQ-2026-001"
        self.manifest.documentName = "通用软件需求规格说明书"
        self.manifest.documentVersion = "1.0"
        self.manifest.save(self.project)
        self.content = self.project / self.manifest.relative_content_root()
        self.revision = self.content / "_revision_record.md"
        self.revision.write_text("| 版本 | 内容 |\n| --- | --- |\n| 3.8 | 修订 |\n", encoding="utf-8")
        self.template = self.project / self.manifest.relative_template_docx()
        _add_template_fields(self.template)

    def export(self, **kwargs):
        request = ExportRequest(project_root=str(self.project), formats=[FORMAT_DOCX],
                                source_mode=SOURCE_MODE_SAVED, destination=str(self.work / "out"), **kwargs)
        return run_project_export(request, skip_word_refresh=True)

    def test_default_filename_uses_captured_revision(self):
        report = self.export()
        self.assertTrue(report.result_for(FORMAT_DOCX).usable, report.summary_lines())
        self.assertEqual(Path(report.docxPath).name, "DOC-REQ-2026-001 通用软件需求规格说明书(3.8).docx")
        self.assertEqual(report.documentVersion, "3.8")
        self.assertEqual((Path(report.snapshotWorkDir) / "content" / "_revision_record.md").read_text(encoding="utf-8"), self.revision.read_text(encoding="utf-8"))

    def test_existing_positional_request_arguments_remain_compatible(self):
        request = ExportRequest("project", [FORMAT_DOCX], ExportScope(), SOURCE_MODE_SAVED, "out", "name", "template")
        self.assertEqual(request.layout_profile, "template")
        self.assertIsNone(request.document_version)

    def test_unsaved_revision_buffer_is_captured(self):
        request = ExportRequest(project_root=str(self.project), formats=[FORMAT_DOCX], source_mode=SOURCE_MODE_CURRENT_BUFFER,
                                destination=str(self.work / "buffer"))
        buffer = "| 版本 | 内容 |\n| --- | --- |\n| 3.9 | 编辑中 |\n"
        report = run_project_export(request, buffer_texts={"_revision_record.md": buffer}, skip_word_refresh=True)
        self.assertTrue(report.result_for(FORMAT_DOCX).usable, report.summary_lines())
        self.assertIn("(3.9).docx", Path(report.docxPath).name)
        self.assertIn("3.8", self.revision.read_text(encoding="utf-8"))

    def test_custom_filename_with_docx_suffix_is_not_duplicated(self):
        report = self.export(output_name="自定义.docx")
        self.assertTrue(report.result_for(FORMAT_DOCX).usable, report.summary_lines())
        self.assertEqual(Path(report.docxPath).name, "自定义.docx")

    def test_snapshot_detects_revision_added_after_capture(self):
        from doc_tool.application.effective_snapshot import capture_snapshot, mark_source_updated

        self.revision.unlink()
        snapshot = capture_snapshot(self.project, source_mode=SOURCE_MODE_SAVED)
        self.assertFalse(mark_source_updated(snapshot))
        self.revision.write_text("| 版本 | 内容 |\n| --- | --- |\n| 4.0 | 新增 |\n", encoding="utf-8")
        self.assertTrue(mark_source_updated(snapshot))

    def test_custom_template_path_is_used_for_snapshot_and_properties(self):
        from doc_tool.application.export.document_properties import apply_document_properties

        custom_template = self.project / "custom-template" / "template.docx"
        custom_template.parent.mkdir()
        shutil.copy2(self.template, custom_template)
        apply_document_properties(custom_template, {"custom:项目": "自定义底模"})
        self.manifest.paths["templateDocx"] = "custom-template/template.docx"
        self.manifest.save(self.project)
        report = self.export()
        self.assertTrue(report.result_for(FORMAT_DOCX).usable, report.summary_lines())
        self.assertEqual(inspect_document_properties(report.docxPath)["custom:项目"]["value"], "自定义底模")

    def test_edit_fields_are_one_round_and_visible_in_word(self):
        original_template = self.template.read_bytes()
        original_manifest = (self.project / "project.yml").read_bytes()
        report = self.export(document_no="ABC-001", document_name="本次文件", document_version="4.2",
                             document_properties={"custom:项目": "本次项目", "custom:级别": "3", "core:subject": "本次主题", "core:category": "本次分类"})
        result = report.result_for(FORMAT_DOCX)
        self.assertTrue(result.usable, report.summary_lines())
        self.assertEqual(Path(result.path).name, "ABC-001 本次文件(4.2).docx")
        self.assertEqual(report.documentVersion, "4.2")
        props = inspect_document_properties(result.path)
        self.assertEqual(props["custom:项目"]["value"], "本次项目")
        self.assertEqual(props["custom:级别"]["value"], "3")
        self.assertEqual(props["core:subject"]["value"], "本次主题")
        self.assertEqual(props["core:category"]["value"], "本次分类")
        with zipfile.ZipFile(result.path) as archive:
            headers = [archive.read(n).decode("utf-8") for n in archive.namelist() if n.startswith("word/header") and n.endswith(".xml")]
        self.assertTrue(any("本次项目" in header for header in headers))
        self.assertEqual(self.template.read_bytes(), original_template)
        self.assertEqual((self.project / "project.yml").read_bytes(), original_manifest)
        self.assertIn("3.8", self.revision.read_text(encoding="utf-8"))
        self.assertIn("3.8", (Path(report.snapshotWorkDir) / "content" / "_revision_record.md").read_text(encoding="utf-8"))

    def test_invalid_typed_property_is_rejected(self):
        with self.assertRaises(ValueError):
            self.export(document_properties={"custom:级别": "not-an-integer"})

    def test_invalid_xml_character_in_text_property_is_rejected(self):
        with self.assertRaises(ValueError):
            self.export(document_properties={"custom:项目": "无效\x00文本"})

    def test_output_stem_graceful_fallback_on_manifest_error(self):
        from doc_tool.application.project_export import _output_stem
        from doc_tool.application.intake_contract import ExportRequest

        broken_manifest = ProjectManifest(
            documentType="general", documentNo="", documentName="降级文档",
            documentVersion="", sourceSha256=""
        )
        # 强制制造异常场景（例如非通用文档缺少编号）
        broken_manifest.documentType = "requirement"
        broken_manifest.documentNo = ""
        stem = _output_stem(broken_manifest, ExportRequest(), None)
        self.assertEqual(stem, "降级文档")

    def test_export_request_normalizes_none_properties(self):
        req = ExportRequest(document_properties=None)
        self.assertEqual(req.document_properties, {})

    def test_prepare_snapshot_document_handles_missing_template(self):
        from doc_tool.application.project_export import _prepare_snapshot_document
        from doc_tool.application.effective_snapshot import EffectiveSnapshot
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m = ProjectManifest(documentType="general", documentNo="G-1", documentName="测试", documentVersion="1.0", sourceSha256="")
            m.save(root)
            snap = EffectiveSnapshot(workDir=str(root))
            req = ExportRequest(document_properties={"custom:项目": "值"})
            # 没有 template.docx 时不应崩溃抛出 FileNotFoundError
            updated_m = _prepare_snapshot_document(snap, req)
            self.assertEqual(updated_m.documentNo, "G-1")

    def test_retry_uses_original_fields_after_source_changes(self):
        first = self.export(document_no="OLD-001", document_name="原轮", document_version="4.2",
                            document_properties={"custom:项目": "原轮项目"})
        self.assertTrue(first.result_for(FORMAT_DOCX).usable, first.summary_lines())
        self.revision.write_text("| 版本 | 内容 |\n| --- | --- |\n| 9.9 | 新轮 |\n", encoding="utf-8")
        changed = ExportRequest(project_root=str(self.project), formats=[FORMAT_DOCX], destination=str(self.work / "retry"),
                                document_no="NEW-001", document_name="新轮", document_version="9.9",
                                document_properties={"custom:项目": "新轮项目"})
        retry = run_project_export(changed, prior=first, only_formats=[FORMAT_DOCX], skip_word_refresh=True)
        result = retry.result_for(FORMAT_DOCX)
        self.assertTrue(result.usable, retry.summary_lines())
        self.assertEqual(Path(result.path).name, "OLD-001 原轮(4.2).docx")
        self.assertEqual(inspect_document_properties(result.path)["custom:项目"]["value"], "原轮项目")

    def test_export_retains_cover_fields_and_split_cached_results(self):
        from docx import Document

        doc = Document(str(self.template))
        table = doc.add_table(rows=3, cols=2)
        for row, label in enumerate(("文件编号", "版本号", "页数")):
            table.cell(row, 0).text = label
        number = table.cell(0, 1).paragraphs[0]
        number.add_run("〔")
        simple = etree.SubElement(number._p, W + "fldSimple", {W + "instr": ' DOCPROPERTY "文档编号" '})
        for text in ("OLD-", "001"):
            etree.SubElement(etree.SubElement(simple, W + "r"), W + "t").text = text
        number.add_run("〕")
        version = table.cell(1, 1).paragraphs[0]
        version.add_run("V")
        etree.SubElement(version.add_run()._r, W + "fldChar", {W + "fldCharType": "begin"})
        for part in (' DOCPRO', 'PERTY "版本" ', r'\* MERGEFORMAT '):
            etree.SubElement(version.add_run()._r, W + "instrText").text = part
        etree.SubElement(version.add_run()._r, W + "fldChar", {W + "fldCharType": "separate"})
        version.add_run("0.").bold = True
        version.add_run("1")
        etree.SubElement(version.add_run()._r, W + "fldChar", {W + "fldCharType": "end"})
        pages = table.cell(2, 1).paragraphs[0]
        pages.add_run("共")
        field = etree.SubElement(pages._p, W + "fldSimple", {W + "instr": r" NUMPAGES \* Arabic "})
        etree.SubElement(etree.SubElement(field, W + "r"), W + "t").text = "7"
        pages.add_run("页")
        doc.save(str(self.template))
        original = self.template.read_bytes()

        report = self.export(document_no="TEST-002", document_version="4.2")
        self.assertTrue(report.result_for(FORMAT_DOCX).usable, report.summary_lines())
        self.assertEqual(self.template.read_bytes(), original)
        with zipfile.ZipFile(report.docxPath) as archive:
            root = etree.fromstring(archive.read("word/document.xml"))
        cells = [row.findall(W + "tc")[1] for row in root.iter(W + "tr")
                 if row.find(".//" + W + "t").text in ("文件编号", "版本号", "页数")]
        self.assertEqual([n.get(W + "instr") for cell in cells for n in cell.iter(W + "fldSimple")],
                         [' DOCPROPERTY "文档编号" ', r" NUMPAGES \* Arabic "])
        self.assertEqual([n.get(W + "fldCharType") for n in cells[1].iter(W + "fldChar")],
                         ["begin", "separate", "end"])
        self.assertEqual("".join(n.text for n in cells[1].iter(W + "instrText")),
                         r' DOCPROPERTY "版本" \* MERGEFORMAT ')
        self.assertIsNotNone(cells[1].find(".//" + W + "b"))
        self.assertEqual(["".join(n.text or "" for n in cell.iter(W + "t")) for cell in cells],
                         ["〔TEST-002〕", "V4.2", "共7页"])

    def test_headers_do_not_rewrite_unrelated_numeric_fields(self):
        from scripts.build_docx import update_headers

        items = {"word/header1.xml": f"""<w:hdr xmlns:w="{W[1:-1]}"><w:p>
            <w:fldSimple w:instr=" DOCPROPERTY 参考版本 "><w:r><w:t>2.0</w:t></w:r></w:fldSimple>
            <w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> REF X </w:instrText></w:r>
            <w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>3.0</w:t></w:r>
            <w:r><w:fldChar w:fldCharType="end"/></w:r><w:r><w:t>1.0</w:t></w:r>
            </w:p></w:hdr>""".encode("utf-8")}
        update_headers(items, {"documentVersion": "4.2"})
        root = etree.fromstring(items["word/header1.xml"])
        self.assertEqual([n.text for n in root.iter(W + "t")], ["2.0", "3.0", "4.2"])

    def test_cover_page_count_accepts_only_total_page_fields(self):
        from types import SimpleNamespace
        from scripts.validate_docx import _has_page_count_field, cover_values

        document = etree.fromstring(f"""<w:document xmlns:w="{W[1:-1]}"><w:body><w:tbl>
            <w:tr><w:tc><w:p><w:r><w:t>文件编号</w:t></w:r></w:p></w:tc><w:tc/></w:tr>
            <w:tr><w:tc><w:p><w:r><w:t>版本号</w:t></w:r></w:p></w:tc><w:tc/></w:tr>
            <w:tr><w:tc><w:p><w:r><w:t>页数</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:fldSimple w:instr=" DOCPROPERTY &quot;Pages&quot; "/></w:p></w:tc></w:tr>
            </w:tbl></w:body></w:document>""".encode("utf-8"))
        _, fields = cover_values(SimpleNamespace(document=document))
        self.assertTrue(_has_page_count_field(fields["页数"]))
        self.assertTrue(_has_page_count_field(r" NUMPAGES \* MERGEFORMAT "))
        for wrong in ("PAGE", "DOCPROPERTY OtherPages", "REF NUMPAGES", ""):
            self.assertFalse(_has_page_count_field(wrong))

    def test_update_cover_preserves_related_docs_multicolumn_header_row(self):
        from scripts.build_docx import update_cover

        root = etree.fromstring(
            f'''<w:document xmlns:w="{W[1:-1]}"><w:body><w:tbl>
                <w:tr><w:tc><w:p><w:r><w:t>文件类型</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>开发文档</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>文件编号</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>OLD</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>密等级</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>机密</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>版本号</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>0.9</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>页数</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>相关文档</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>文件编号</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>文件名称</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>版本</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>YM-001</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>参考SRS</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>1.0</w:t></w:r></w:p></w:tc></w:tr>
            </w:tbl></w:body></w:document>'''.encode("utf-8")
        )
        update_cover(root, {"documentNo": "NEW-002", "documentName": "新设计说明书", "documentVersion": "2.0"})
        rows = [
            ["".join(t.text or "" for t in tc.iter(W + "t")).strip() for tc in tr.findall(W + "tc")]
            for tr in root.findall(f".//{W}tbl/{W}tr")
        ]
        self.assertEqual(rows[0], ["文件类型", "开发文档", "文件编号", "NEW-002"])
        self.assertEqual(rows[1], ["密等级", "机密", "版本号", "2.0"])
        self.assertEqual(rows[4], ["文件编号", "文件名称", "版本"])
        self.assertEqual(rows[5], ["YM-001", "参考SRS", "1.0"])

    def test_cli_inspect_and_property_uses_manifest_template_and_app_prefix(self):
        import contextlib
        import io
        import json
        from doc_tool import cli
        from doc_tool.application.export.document_properties import apply_document_properties

        custom_tpl = self.project / "custom-tpl" / "tpl.docx"
        custom_tpl.parent.mkdir()
        shutil.copy2(self.template, custom_tpl)
        apply_document_properties(custom_tpl, {"app:Company": "新测试公司", "custom:自定义项": "自定义值"})
        self.manifest.paths["templateDocx"] = "custom-tpl/tpl.docx"
        self.manifest.save(self.project)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["export", "--project", str(self.project), "--inspect-properties", "--output", "json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["properties"]["app:Company"]["value"], "新测试公司")
        self.assertEqual(payload["properties"]["custom:自定义项"]["value"], "自定义值")

        cli_out = self.work / "cli-out"
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli.main([
                "export", "--project", str(self.project),
                "--destination", str(cli_out),
                "--no-refresh",
                "--output", "json",
                "-D", "Company=命令行公司",
                "-D", "app:Manager=张经理",
            ])
        self.assertEqual(rc2, 0)
        report_json = json.loads(buf2.getvalue())
        out_docx = next(r["path"] for r in report_json["results"] if r["format"] == "docx")
        out_props = inspect_document_properties(out_docx)
        self.assertEqual(out_props["app:Company"]["value"], "命令行公司")
        self.assertEqual(out_props["app:Manager"]["value"], "张经理")


if __name__ == "__main__":
    unittest.main(verbosity=2)
