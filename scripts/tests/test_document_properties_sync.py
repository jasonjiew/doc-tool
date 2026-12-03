# -*- coding: utf-8 -*-
"""Unit tests for full document properties discovery, sync, dynamic custom properties, and UI."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "scripts" / "tests")]

from lxml import etree
from PySide6.QtWidgets import QApplication

from doc_tool.application.export.document_properties import (
    apply_document_properties,
    inspect_document_properties,
    scan_template_docproperties,
)
from doc_tool.application.intake_contract import ExportRequest, FORMAT_DOCX
from doc_tool.domain.manifest import ProjectManifest
from doc_tool.ui.export_settings_dialog import ExportSettingsDialog

app = QApplication.instance() or QApplication(sys.argv)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CUSTOM = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
VT = "{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}"
DC = "{http://purl.org/dc/elements/1.1/}"
CP = "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
EP = "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}"


class DocumentPropertiesSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp_dir.name)
        # Use design-template.docx as base template
        self.base_template = ROOT / "templates" / "design-template.docx"
        self.test_template = self.work / "template.docx"
        shutil.copyfile(self.base_template, self.test_template)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_scan_template_docproperties_finds_all_fields(self):
        fields = scan_template_docproperties(self.test_template)
        # design-template has: 文件名称, 文档编号, 版本, Pages, 知识产权
        self.assertIn("文件名称", fields)
        self.assertIn("文档编号", fields)
        self.assertIn("版本", fields)
        self.assertIn("pages", fields)
        self.assertIn("知识产权", fields)
        self.assertTrue(any("footer" in loc for loc in fields["知识产权"]["locations"]))

    def test_inspect_document_properties_includes_core_app_and_custom(self):
        props = inspect_document_properties(self.test_template)
        # core.xml properties
        self.assertIn("core:title", props)
        self.assertEqual(props["core:title"]["label"], "标题")
        self.assertIn("core:creator", props)
        self.assertEqual(props["core:creator"]["label"], "作者")
        # app.xml properties
        self.assertIn("app:Company", props)
        self.assertEqual(props["app:Company"]["label"], "单位/公司")
        # custom.xml properties
        self.assertIn("custom:项目", props)
        self.assertIn("custom:知识产权", props)
        self.assertTrue(props["custom:知识产权"]["is_active_field"])
        self.assertFalse(props["custom:项目"]["is_active_field"])

    def test_apply_document_properties_supports_dynamic_new_custom_properties(self):
        overrides = {
            "custom:新测试属性": "测试值-123",
            "custom:审核人": "张三",
            "core:title": "动态修改标题",
            "app:Company": "新单位名称",
        }
        apply_document_properties(self.test_template, overrides)
        reloaded = inspect_document_properties(self.test_template)
        self.assertIn("custom:新测试属性", reloaded)
        self.assertEqual(reloaded["custom:新测试属性"]["value"], "测试值-123")
        self.assertIn("custom:审核人", reloaded)
        self.assertEqual(reloaded["custom:审核人"]["value"], "张三")
        self.assertEqual(reloaded["core:title"]["value"], "动态修改标题")
        self.assertEqual(reloaded["app:Company"]["value"], "新单位名称")

    def test_ui_dynamic_add_and_remove_custom_property(self):
        dialog = ExportSettingsDialog(
            project_root=str(self.work),
            document_no="TEST-001",
            document_name="测试文档",
            document_version="1.0",
            document_properties={"custom:项目": {"label": "项目", "value": "原项目", "type": "lpwstr", "editable": True}},
        )
        self.assertIn("custom:项目", dialog._property_entries)
        # Simulate adding a custom property
        dialog._custom_keys_added.add("custom:密级")
        dialog._property_info["custom:密级"] = {
            "label": "密级",
            "value": "",
            "type": "lpwstr",
            "editable": True,
            "category": "custom",
        }
        dialog._rebuild_property_groups()
        self.assertIn("custom:密级", dialog._property_entries)
        dialog._property_entries["custom:密级"].setText("绝密")

        req = dialog.request()
        self.assertIn("custom:密级", req.document_properties)
        self.assertEqual(req.document_properties["custom:密级"], "绝密")

        # Simulate removing the custom property
        dialog._on_remove_custom_property("custom:密级")
        self.assertNotIn("custom:密级", dialog._property_entries)
        dialog.deleteLater()

    def test_ui_sync_from_project_and_template(self):
        # Prepare a mock project structure
        proj_dir = self.work / "mock_proj"
        proj_dir.mkdir()
        manifest = ProjectManifest(
            documentType="general",
            documentNo="PROJ-SYNC-888",
            documentName="同步工程设计书",
            documentVersion="5.0",
            sourceSha256="",
        )
        manifest.save(proj_dir)
        content_dir = proj_dir / "content"
        content_dir.mkdir()
        (content_dir / "_revision_record.md").write_text(
            "| 版本 | 日期 | 修订内容 | 编制人 |\n| --- | --- | --- | --- |\n| 5.2 | 2026-11-12 | 新增域功能 | 工程师 |\n",
            encoding="utf-8",
        )
        tpl_dir = proj_dir / "template"
        tpl_dir.mkdir()
        shutil.copyfile(self.base_template, tpl_dir / "template.docx")

        dialog = ExportSettingsDialog(
            project_root=str(proj_dir),
            document_no="",
            document_name="",
            document_version="",
            document_properties=inspect_document_properties(tpl_dir / "template.docx"),
        )
        self.assertTrue(hasattr(dialog, "_sync_template_btn"))
        self.assertTrue(hasattr(dialog, "_sync_project_btn"))

        # Trigger sync from project
        dialog._on_sync_from_project()
        self.assertEqual(dialog._document_no.text(), "PROJ-SYNC-888")
        self.assertEqual(dialog._document_name.text(), "同步工程设计书")
        self.assertEqual(dialog._document_version.text(), "5.2")
        self.assertEqual(dialog._property_entries["core:title"].text(), "同步工程设计书")
        self.assertIn("已从项目资料带入", dialog._prop_sync_status.text())

        # Trigger sync from template
        dialog._on_sync_from_template()
        self.assertIn("已重新扫描底模", dialog._prop_sync_status.text())
        dialog.deleteLater()

    def _build_template_with_props(self, path: Path, *, reserved: dict, props: dict) -> Path:
        shutil.copyfile(self.base_template, path)
        with zipfile.ZipFile(path) as archive:
            items = {name: archive.read(name) for name in archive.namelist()}
        custom_root = etree.Element(CUSTOM + "Properties", nsmap={None: CUSTOM[1:-1], "vt": VT[1:-1]})
        pid = 2
        for k, v in reserved.items():
            prop = etree.SubElement(custom_root, CUSTOM + "property", {
                "fmtid": "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}",
                "pid": str(pid),
                "name": k,
            })
            pid += 1
            etree.SubElement(prop, VT + "lpwstr").text = v
        items["docProps/custom.xml"] = etree.tostring(
            custom_root, xml_declaration=True, encoding="UTF-8", standalone=True
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in items.items():
                archive.writestr(name, data)
        if props:
            apply_document_properties(path, props)
        return path

    def test_switch_template_syncs_reserved_and_shared_properties_without_leaking_old_values(self):
        from doc_tool.application.intake_contract import TEMPLATE_KIND_PROJECT

        tpl_a = self._build_template_with_props(
            self.work / "tpl_a.docx",
            reserved={"文档编号": "OLD-001", "文件名称": "旧文档", "版本": "1.0"},
            props={
                "core:creator": "旧作者",
                "app:Company": "旧公司",
                "custom:项目": "旧项目",
                "custom:旧独有": "A",
            },
        )
        tpl_b = self._build_template_with_props(
            self.work / "tpl_b.docx",
            reserved={"文件编号": "NEW-002", "文件名称": "新模板文档", "版本": "2.0"},
            props={
                "core:creator": "新作者",
                "app:Company": "新公司",
                "custom:项目": "新项目",
                "custom:产品代码": "6633",
            },
        )
        dialog = ExportSettingsDialog(
            project_root=str(self.work),
            document_no="OLD-001",
            document_name="旧文档",
            document_version="1.0",
            document_properties=inspect_document_properties(tpl_a),
            project_template_path=str(tpl_a),
            project_template_name="tpl_a.docx",
        )
        self.assertTrue(dialog.select_existing_template(str(tpl_b)))
        self.assertEqual(dialog._document_no.text(), "NEW-002")
        self.assertEqual(dialog._document_name.text(), "新模板文档")
        self.assertEqual(dialog._document_version.text(), "2.0")
        self.assertEqual(dialog._property_entries["core:creator"].text(), "新作者")
        self.assertEqual(dialog._property_entries["app:Company"].text(), "新公司")
        self.assertEqual(dialog._property_entries["custom:项目"].text(), "新项目")
        self.assertEqual(dialog._property_entries["custom:产品代码"].text(), "6633")
        self.assertNotIn("custom:旧独有", dialog._property_entries)

        req = dialog.request()
        self.assertEqual(req.document_no, "NEW-002")
        self.assertEqual(req.document_name, "新模板文档")
        self.assertEqual(req.document_version, "2.0")
        self.assertEqual(req.document_properties, {})

        # 模拟用户手工编辑部分字段后切回项目模板：保留手工修改，未改项回退至原模板
        dialog._property_entries["custom:项目"].setText("手工项目")
        dialog._property_entries["core:creator"].setText("手工作者")
        dialog._property_entries["core:creator"].textEdited.emit("手工作者")
        idx = dialog._template_mode_combo.findData(TEMPLATE_KIND_PROJECT)
        self.assertGreaterEqual(idx, 0)
        dialog._template_mode_combo.setCurrentIndex(idx)
        self.assertEqual(dialog._property_entries["custom:项目"].text(), "手工项目")
        self.assertEqual(dialog._property_entries["core:creator"].text(), "手工作者")
        self.assertEqual(dialog._property_entries["app:Company"].text(), "旧公司")
        self.assertEqual(dialog._document_no.text(), "OLD-001")
        self.assertEqual(dialog._document_name.text(), "旧文档")
        self.assertEqual(dialog._document_version.text(), "1.0")

        # 点击「重新扫描底模」：强制重置所有项为当前模板的真实值
        dialog._on_sync_from_template()
        self.assertEqual(dialog._property_entries["custom:项目"].text(), "旧项目")
        self.assertEqual(dialog._property_entries["core:creator"].text(), "旧作者")
        self.assertEqual(dialog.request().document_properties, {})
        dialog.deleteLater()

    def test_switch_to_template_without_reserved_props_keeps_project_fields(self):
        tpl_a = self._build_template_with_props(
            self.work / "tpl_a_res.docx",
            reserved={"文档编号": "OLD-001", "文件名称": "旧文档", "版本": "1.0"},
            props={"core:creator": "旧作者"},
        )
        tpl_blank = self._build_template_with_props(
            self.work / "tpl_blank.docx",
            reserved={},
            props={"core:creator": "新作者"},
        )
        dialog = ExportSettingsDialog(
            project_root=str(self.work),
            document_no="OLD-001",
            document_name="旧文档",
            document_version="1.0",
            document_properties=inspect_document_properties(tpl_a),
            project_template_path=str(tpl_a),
            project_template_name="tpl_a_res.docx",
        )
        self.assertTrue(dialog.select_existing_template(str(tpl_blank)))
        self.assertEqual(dialog._document_no.text(), "OLD-001")
        self.assertEqual(dialog._document_name.text(), "旧文档")
        self.assertEqual(dialog._document_version.text(), "1.0")
        self.assertEqual(dialog._property_entries["core:creator"].text(), "新作者")
        dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
