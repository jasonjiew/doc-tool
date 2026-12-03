# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest
from lxml import etree

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(SCRIPTS)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from docx_common import cleanup_element_bookmarks, is_internal_bookmark_name, _wqn
from validate_docx import DocxPackage, _expected_table_xml, validate as validate_docx
from build_docx import NumberingManager, _clone_revision_row, _render_complex_table_block, build as build_docx

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class BookmarkAndNumIdCleanupTests(unittest.TestCase):
    def test_is_internal_bookmark_name(self):
        self.assertTrue(is_internal_bookmark_name("OLE_LINK88"))
        self.assertTrue(is_internal_bookmark_name("ole_link1"))
        self.assertTrue(is_internal_bookmark_name("_Toc186596109"))
        self.assertTrue(is_internal_bookmark_name("_toc40689350"))
        self.assertTrue(is_internal_bookmark_name("_Hlt12345"))
        self.assertTrue(is_internal_bookmark_name("_GoBack"))
        self.assertFalse(is_internal_bookmark_name("doc_sec1"))
        self.assertFalse(is_internal_bookmark_name("cap_tbl_01"))
        self.assertFalse(is_internal_bookmark_name("user_anchor"))
        self.assertFalse(is_internal_bookmark_name(None))
        self.assertFalse(is_internal_bookmark_name(""))

    def test_cleanup_element_bookmarks_strips_internal_and_orphan_ends(self):
        xml_text = (
            f'<w:tbl xmlns:w="{W_NS[1:-1]}">'
            f'<w:tr>'
            f'<w:tc>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="1" w:name="OLE_LINK88"/>'
            f'<w:r><w:t>Cell 1</w:t></w:r>'
            f'<w:bookmarkEnd w:id="1"/>'
            f'<w:bookmarkStart w:id="2" w:name="_Toc186596109"/>'
            f'<w:r><w:t>Cell 2</w:t></w:r>'
            f'<w:bookmarkEnd w:id="2"/>'
            f'<w:bookmarkStart w:id="3" w:name="doc_valid_anchor"/>'
            f'<w:r><w:t>Cell 3</w:t></w:r>'
            f'<w:bookmarkEnd w:id="3"/>'
            f'<w:bookmarkEnd w:id="999"/>'
            f'</w:p>'
            f'</w:tc>'
            f'</w:tr>'
            f'</w:tbl>'
        )
        element = etree.fromstring(xml_text.encode("utf-8"))
        removed = cleanup_element_bookmarks(element)
        self.assertEqual(removed, 2)

        remaining_starts = [(node.get(W_NS + "id"), node.get(W_NS + "name")) for node in element.iter(W_NS + "bookmarkStart")]
        remaining_ends = [node.get(W_NS + "id") for node in element.iter(W_NS + "bookmarkEnd")]

        self.assertEqual(remaining_starts, [("3", "doc_valid_anchor")])
        self.assertEqual(remaining_ends, ["3"])

    def test_cleanup_element_bookmarks_strips_orphan_starts(self):
        xml_text = (
            f'<w:body xmlns:w="{W_NS[1:-1]}">'
            f'<w:p>'
            f'<w:bookmarkStart w:id="1" w:name="doc_valid_paired"/>'
            f'<w:r><w:t>Paired</w:t></w:r>'
            f'<w:bookmarkEnd w:id="1"/>'
            f'<w:bookmarkStart w:id="888" w:name="doc_orphan_start"/>'
            f'<w:r><w:t>Orphan</w:t></w:r>'
            f'</w:p>'
            f'</w:body>'
        )
        element = etree.fromstring(xml_text.encode("utf-8"))
        removed = cleanup_element_bookmarks(element)
        self.assertEqual(removed, 1)

        remaining_starts = [(node.get(W_NS + "id"), node.get(W_NS + "name")) for node in element.iter(W_NS + "bookmarkStart")]
        remaining_ends = [node.get(W_NS + "id") for node in element.iter(W_NS + "bookmarkEnd")]

        self.assertEqual(remaining_starts, [("1", "doc_valid_paired")])
        self.assertEqual(remaining_ends, ["1"])

    def test_cleanup_element_bookmarks_deduplicates(self):
        xml_text = (
            f'<w:body xmlns:w="{W_NS[1:-1]}">'
            f'<w:p>'
            f'<w:bookmarkStart w:id="10" w:name="dup_anchor"/>'
            f'<w:r><w:t>First</w:t></w:r>'
            f'<w:bookmarkEnd w:id="10"/>'
            f'</w:p>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="20" w:name="dup_anchor"/>'
            f'<w:r><w:t>Second</w:t></w:r>'
            f'<w:bookmarkEnd w:id="20"/>'
            f'</w:p>'
            f'</w:body>'
        )
        element = etree.fromstring(xml_text.encode("utf-8"))
        removed = cleanup_element_bookmarks(element, deduplicate=True)
        self.assertEqual(removed, 1)

        remaining_starts = [(node.get(W_NS + "id"), node.get(W_NS + "name")) for node in element.iter(W_NS + "bookmarkStart")]
        remaining_ends = [node.get(W_NS + "id") for node in element.iter(W_NS + "bookmarkEnd")]

        self.assertEqual(remaining_starts, [("10", "dup_anchor")])
        self.assertEqual(remaining_ends, ["10"])

    def test_cleanup_element_bookmarks_deduplicates_case_insensitive(self):
        xml_text = (
            f'<w:body xmlns:w="{W_NS[1:-1]}">'
            f'<w:p>'
            f'<w:bookmarkStart w:id="10" w:name="MyAnchor"/>'
            f'<w:r><w:t>Upper First</w:t></w:r>'
            f'<w:bookmarkEnd w:id="10"/>'
            f'</w:p>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="20" w:name="myanchor"/>'
            f'<w:r><w:t>Lower Duplicate</w:t></w:r>'
            f'<w:bookmarkEnd w:id="20"/>'
            f'</w:p>'
            f'</w:body>'
        )
        element = etree.fromstring(xml_text.encode("utf-8"))
        removed = cleanup_element_bookmarks(element, deduplicate=True)
        self.assertEqual(removed, 1)

        remaining_starts = [(node.get(W_NS + "id"), node.get(W_NS + "name")) for node in element.iter(W_NS + "bookmarkStart")]
        remaining_ends = [node.get(W_NS + "id") for node in element.iter(W_NS + "bookmarkEnd")]

        self.assertEqual(remaining_starts, [("10", "MyAnchor")])
        self.assertEqual(remaining_ends, ["10"])

    def test_cleanup_element_bookmarks_duplicate_start_ids(self):
        xml_text = (
            f'<w:body xmlns:w="{W_NS[1:-1]}">'
            f'<w:p>'
            f'<w:bookmarkStart w:id="5" w:name="bmA"/>'
            f'<w:r><w:t>First ID 5</w:t></w:r>'
            f'<w:bookmarkEnd w:id="5"/>'
            f'</w:p>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="5" w:name="bmB"/>'
            f'<w:r><w:t>Second ID 5 duplicate</w:t></w:r>'
            f'<w:bookmarkEnd w:id="5"/>'
            f'</w:p>'
            f'</w:body>'
        )
        element = etree.fromstring(xml_text.encode("utf-8"))
        removed = cleanup_element_bookmarks(element, deduplicate=True)
        self.assertEqual(removed, 1)

        remaining_starts = [(node.get(W_NS + "id"), node.get(W_NS + "name")) for node in element.iter(W_NS + "bookmarkStart")]
        remaining_ends = [node.get(W_NS + "id") for node in element.iter(W_NS + "bookmarkEnd")]

        self.assertEqual(remaining_starts, [("5", "bmA")])
        self.assertEqual(remaining_ends, ["5"])

    def test_clone_revision_row_strips_prototype_bookmarks(self):
        proto_xml = (
            f'<w:tr xmlns:w="{W_NS[1:-1]}">'
            f'<w:tc>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="5" w:name="_Toc40689350"/>'
            f'<w:r><w:t>V1.0</w:t></w:r>'
            f'<w:bookmarkEnd w:id="5"/>'
            f'</w:p>'
            f'</w:tc>'
            f'</w:tr>'
        )
        proto = etree.fromstring(proto_xml.encode("utf-8"))
        row1 = _clone_revision_row(proto, ["V1.1"])
        row2 = _clone_revision_row(proto, ["V1.2"])

        self.assertEqual(list(row1.iter(W_NS + "bookmarkStart")), [])
        self.assertEqual(list(row1.iter(W_NS + "bookmarkEnd")), [])
        self.assertEqual(list(row2.iter(W_NS + "bookmarkStart")), [])
        self.assertEqual(list(row2.iter(W_NS + "bookmarkEnd")), [])

    def test_expected_table_xml_strips_internal_bookmarks(self):
        tbl_xml = (
            f'<w:tbl xmlns:w="{W_NS[1:-1]}">'
            f'<w:tr>'
            f'<w:tc>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="101" w:name="OLE_LINK88"/>'
            f'<w:r><w:t>Complex Cell</w:t></w:r>'
            f'<w:bookmarkEnd w:id="101"/>'
            f'</w:p>'
            f'</w:tc>'
            f'</w:tr>'
            f'</w:tbl>'
        )
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tf:
            tf.write(tbl_xml.encode("utf-8"))
            tf_path = tf.name

        try:
            expected_root = _expected_table_xml(tf_path)
            starts = list(expected_root.iter(W_NS + "bookmarkStart"))
            ends = list(expected_root.iter(W_NS + "bookmarkEnd"))
            self.assertEqual(starts, [])
            self.assertEqual(ends, [])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_expected_table_xml_neutralizes_hyperlinks_pointing_to_internal_bookmarks(self):
        tbl_xml = (
            f'<w:tbl xmlns:w="{W_NS[1:-1]}">'
            f'<w:tr>'
            f'<w:tc>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="101" w:name="OLE_LINK88"/>'
            f'<w:hyperlink w:anchor="OLE_LINK88">'
            f'<w:r><w:t>Linked Text</w:t></w:r>'
            f'</w:hyperlink>'
            f'<w:bookmarkEnd w:id="101"/>'
            f'</w:p>'
            f'</w:tc>'
            f'</w:tr>'
            f'</w:tbl>'
        )
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tf:
            tf.write(tbl_xml.encode("utf-8"))
            tf_path = tf.name

        try:
            expected_root = _expected_table_xml(tf_path)
            self.assertEqual(list(expected_root.iter(W_NS + "bookmarkStart")), [])
            self.assertEqual(list(expected_root.iter(W_NS + "bookmarkEnd")), [])
            self.assertEqual(list(expected_root.iter(W_NS + "hyperlink")), [])
            t_nodes = list(expected_root.iter(W_NS + "t"))
            self.assertEqual(len(t_nodes), 1)
            self.assertEqual(t_nodes[0].text, "Linked Text")
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_render_complex_table_block_cleans_internal_bookmarks(self):
        tbl_xml = (
            f'<w:tbl xmlns:w="{W_NS[1:-1]}">'
            f'<w:tr>'
            f'<w:tc>'
            f'<w:p>'
            f'<w:bookmarkStart w:id="102" w:name="OLE_LINK89"/>'
            f'<w:r><w:t>Complex Content</w:t></w:r>'
            f'<w:bookmarkEnd w:id="102"/>'
            f'</w:p>'
            f'</w:tc>'
            f'</w:tr>'
            f'</w:tbl>'
        )
        with tempfile.TemporaryDirectory() as td:
            tbl_path = os.path.join(td, "tbl_test.xml")
            with open(tbl_path, "wb") as f:
                f.write(tbl_xml.encode("utf-8"))

            class DummyBlock:
                filename = "tbl_test.xml"
                ident = ""
                proxy_rows = None

            class DummyLoc:
                path = "dummy.md"
                start_line = 1

            parent = etree.Element(W_NS + "body")
            insert_before = etree.SubElement(parent, W_NS + "p")
            config = {"paths": {"table_root": td}}

            inserted = _render_complex_table_block(
                DummyBlock(), insert_before, {}, [], config
            )
            self.assertEqual(inserted, 1)

            tbl = parent.find(W_NS + "tbl")
            self.assertIsNotNone(tbl)
            starts = list(tbl.iter(W_NS + "bookmarkStart"))
            ends = list(tbl.iter(W_NS + "bookmarkEnd"))
            self.assertEqual(starts, [])
            self.assertEqual(ends, [])

    def test_validate_docx_numid_zero_allowed(self):
        doc_xml = (
            f'<w:document xmlns:w="{W_NS[1:-1]}">'
            f'<w:body>'
            f'<w:p>'
            f'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr></w:pPr>'
            f'<w:r><w:t>Normal paragraph with list disabled</w:t></w:r>'
            f'</w:p>'
            f'</w:body>'
            f'</w:document>'
        ).encode("utf-8")
        num_xml = (
            f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
            f'<w:num w:numId="1"><w:abstractNumId w:val="10"/></w:num>'
            f'</w:numbering>'
        ).encode("utf-8")

        pkg = DocxPackage.__new__(DocxPackage)
        pkg.items = {"word/document.xml": doc_xml, "word/numbering.xml": num_xml}
        pkg.xml_roots = {
            "word/document.xml": etree.fromstring(doc_xml),
            "word/numbering.xml": etree.fromstring(num_xml),
        }
        pkg.document = pkg.xml_roots["word/document.xml"]
        pkg.relationship_map = {}

        errors = pkg.expression_errors()
        self.assertEqual(errors, [])

    def test_validate_docx_numid_missing_nonzero_reported(self):
        doc_xml = (
            f'<w:document xmlns:w="{W_NS[1:-1]}">'
            f'<w:body>'
            f'<w:p>'
            f'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="999"/></w:numPr></w:pPr>'
            f'<w:r><w:t>Paragraph with broken list</w:t></w:r>'
            f'</w:p>'
            f'</w:body>'
            f'</w:document>'
        ).encode("utf-8")
        num_xml = (
            f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
            f'<w:num w:numId="1"><w:abstractNumId w:val="10"/></w:num>'
            f'</w:numbering>'
        ).encode("utf-8")

        pkg = DocxPackage.__new__(DocxPackage)
        pkg.items = {"word/document.xml": doc_xml, "word/numbering.xml": num_xml}
        pkg.xml_roots = {
            "word/document.xml": etree.fromstring(doc_xml),
            "word/numbering.xml": etree.fromstring(num_xml),
        }
        pkg.document = pkg.xml_roots["word/document.xml"]
        pkg.relationship_map = {}

        errors = pkg.expression_errors()
        self.assertTrue(any("999" in e and "numId" in e for e in errors), f"Expected numId 999 error, got {errors}")

    def test_numbering_manager_reserves_and_repairs_from_source_and_fallback(self):
        base_num_xml = (
            f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
            f'  <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl></w:abstractNum>'
            f'  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            f'  <w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
            f'  <w:numIdMacAtCleanup w:val="2"/>'
            f'</w:numbering>'
        ).encode("utf-8")
        mgr = NumberingManager({"word/numbering.xml": base_num_xml})
        mgr.reserve_num_ids([18])
        new_id = mgr.new_list("bullet")
        self.assertGreaterEqual(new_id, 19)

        source_numbering_root = etree.fromstring((
            f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
            f'  <w:abstractNum w:abstractNumId="39">'
            f'    <w:nsid w:val="70A40911"/>'
            f'    <w:multiLevelType w:val="singleLevel"/>'
            f'    <w:tmpl w:val="70A40911"/>'
            f'    <w:styleLink w:val="CustomListStyle"/>'
            f'    <w:lvl w:ilvl="0">'
            f'      <w:start w:val="1"/>'
            f'      <w:numFmt w:val="decimal"/>'
            f'      <w:pStyle w:val="91"/>'
            f'      <w:lvlText w:val="%1)"/>'
            f'      <w:lvlPicBulletId w:val="2"/>'
            f'    </w:lvl>'
            f'  </w:abstractNum>'
            f'  <w:abstractNum w:abstractNumId="40">'
            f'    <w:numStyleLink w:val="LinkedOnly"/>'
            f'  </w:abstractNum>'
            f'  <w:num w:numId="18">'
            f'    <w:abstractNumId w:val="39"/>'
            f'    <w:lvlOverride w:ilvl="0"><w:lvl w:ilvl="0"><w:pStyle w:val="91"/><w:lvlPicBulletId w:val="3"/></w:lvl></w:lvlOverride>'
            f'  </w:num>'
            f'  <w:num w:numId="25"><w:abstractNumId w:val="40"/></w:num>'
            f'</w:numbering>'
        ).encode("utf-8"))

        doc_root = etree.fromstring((
            f'<w:document xmlns:w="{W_NS[1:-1]}">'
            f'  <w:body>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr></w:pPr></w:p>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr></w:p>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="18"/></w:numPr></w:pPr></w:p>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="25"/></w:numPr></w:pPr></w:p>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="42"/></w:numPr></w:pPr></w:p>'
            f'  </w:body>'
            f'</w:document>'
        ).encode("utf-8"))

        repaired = mgr.ensure_document_num_ids(doc_root, source_numbering_root=source_numbering_root)
        self.assertEqual(repaired, [18, 25, 42])
        self.assertTrue(mgr.has_num(18))
        self.assertTrue(mgr.has_num(25))
        self.assertTrue(mgr.has_num(42))

        num18 = next(n for n in mgr.root.findall(W_NS + "num") if n.get(W_NS + "numId") == "18")
        abs18_id = num18.find(W_NS + "abstractNumId").get(W_NS + "val")
        abs18 = next(a for a in mgr.root.findall(W_NS + "abstractNum") if a.get(W_NS + "abstractNumId") == abs18_id)
        self.assertEqual(abs18.find(f"{W_NS}lvl/{W_NS}lvlText").get(W_NS + "val"), "%1)")
        for stripped in ("nsid", "tmpl", "styleLink", "numStyleLink"):
            self.assertIsNone(abs18.find(W_NS + stripped))
        self.assertIsNone(abs18.find(f"{W_NS}lvl/{W_NS}pStyle"))
        self.assertIsNone(abs18.find(f"{W_NS}lvl/{W_NS}lvlPicBulletId"))
        self.assertIsNone(num18.find(f"{W_NS}lvlOverride/{W_NS}lvl/{W_NS}pStyle"))
        self.assertIsNone(num18.find(f"{W_NS}lvlOverride/{W_NS}lvl/{W_NS}lvlPicBulletId"))

        for nid in ("25", "42"):
            n_el = next(n for n in mgr.root.findall(W_NS + "num") if n.get(W_NS + "numId") == nid)
            a_id = n_el.find(W_NS + "abstractNumId").get(W_NS + "val")
            a_el = next(a for a in mgr.root.findall(W_NS + "abstractNum") if a.get(W_NS + "abstractNumId") == a_id)
            self.assertIsNotNone(a_el.find(W_NS + "lvl"))

        tags = [etree.QName(child).localname for child in mgr.root]
        last_abs = max(i for i, t in enumerate(tags) if t == "abstractNum")
        first_num = min(i for i, t in enumerate(tags) if t == "num")
        last_num = max(i for i, t in enumerate(tags) if t == "num")
        cleanup_idx = tags.index("numIdMacAtCleanup")
        self.assertLess(last_abs, first_num)
        self.assertLess(last_num, cleanup_idx)

    def test_build_and_validate_complex_table_missing_numid_with_and_without_numbering_xml(self):
        import zipfile
        from pathlib import Path
        from scripts.tests import core_fixtures as fixtures

        tbl_xml = (
            f'<w:tbl xmlns:w="{W_NS[1:-1]}">'
            f'  <w:tr><w:tc>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="3"/></w:numPr></w:pPr><w:r><w:t>项目A</w:t></w:r></w:p>'
            f'    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="18"/></w:numPr></w:pPr><w:r><w:t>项目B</w:t></w:r></w:p>'
            f'  </w:tc></w:tr>'
            f'</w:tbl>'
        )
        source_numbering = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
            f'  <w:abstractNum w:abstractNumId="39">'
            f'    <w:nsid w:val="70A40911"/>'
            f'    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:pStyle w:val="91"/><w:lvlText w:val="%1."/></w:lvl>'
            f'  </w:abstractNum>'
            f'  <w:num w:numId="18"><w:abstractNumId w:val="39"/></w:num>'
            f'</w:numbering>'
        )

        for mode in ("partial_numbering", "no_numbering_part"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                base_tpl = root / "base.docx"
                tpl_path = root / "template.docx"
                fixtures.build_docx(base_tpl, [("p", "占位")])

                with zipfile.ZipFile(base_tpl, "r") as zin, zipfile.ZipFile(tpl_path, "w", zipfile.ZIP_DEFLATED) as zout:
                    for item in zin.infolist():
                        if mode == "no_numbering_part" and item.filename == "word/numbering.xml":
                            continue
                        data = zin.read(item.filename)
                        if item.filename == "word/document.xml":
                            droot = etree.fromstring(data)
                            b = droot.find(W_NS + "body")
                            for child in list(b):
                                if child.tag != W_NS + "sectPr":
                                    b.remove(child)
                            data = etree.tostring(droot, xml_declaration=True, encoding="UTF-8")
                        elif mode == "no_numbering_part" and item.filename == "word/_rels/document.xml.rels":
                            rels = etree.fromstring(data)
                            for rel in list(rels):
                                if rel.get("Target", "").endswith("numbering.xml"):
                                    rels.remove(rel)
                            data = etree.tostring(rels, xml_declaration=True, encoding="UTF-8")
                        elif mode == "no_numbering_part" and item.filename == "[Content_Types].xml":
                            ct = etree.fromstring(data)
                            for ov in list(ct):
                                if ov.get("PartName") == "/word/numbering.xml":
                                    ct.remove(ov)
                            data = etree.tostring(ct, xml_declaration=True, encoding="UTF-8")
                        elif mode == "partial_numbering" and item.filename == "word/numbering.xml":
                            data = (
                                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                f'<w:numbering xmlns:w="{W_NS[1:-1]}">'
                                f'  <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl></w:abstractNum>'
                                f'  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
                                f'  <w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
                                f'</w:numbering>'
                            ).encode("utf-8")
                        zout.writestr(item.filename, data)

                content_root = root / "content"
                chap_dir = content_root / "第1章 概览"
                chap_dir.mkdir(parents=True)
                # Markdown 列表排在复杂表格之前：验证 reserve_num_ids 防止与 numId=3 撞号
                (chap_dir / "1.1 详情.md").write_text(
                    "- 前置列表项\n\n<!-- TABLE:1:tbl_0245.xml -->\n",
                    encoding="utf-8",
                )
                table_root = root / "assets" / "tables"
                table_root.mkdir(parents=True)
                (table_root / "tbl_0245.xml").write_text(tbl_xml, encoding="utf-8")

                paths_cfg = {
                    "template": str(tpl_path),
                    "content_root": str(content_root),
                    "asset_root": str(root / "assets"),
                    "table_root": str(table_root),
                    "output": str(root / "out.docx"),
                }
                if mode == "partial_numbering":
                    src_num_path = root / ".source-numbering.xml"
                    src_num_path.write_text(source_numbering, encoding="utf-8")
                    paths_cfg["source_numbering"] = str(src_num_path)

                cfg = {
                    "documentType": "general",
                    "documentNo": "DOC-NUM-1",
                    "documentName": "NumRepairTest",
                    "documentVersion": "1.0",
                    "headingStyles": {1: "Heading1", 2: "Heading2"},
                    "bodyStyle": "Normal",
                    "paths": paths_cfg,
                    "_base": str(root),
                }
                build_docx(config=cfg)
                report_path = root / "validation.md"
                self.assertTrue(
                    validate_docx(config=cfg, require_refreshed=False, report_override=str(report_path)),
                    report_path.read_text(encoding="utf-8"),
                )
                report_text = report_path.read_text(encoding="utf-8")
                self.assertIn("[PASS] Relationship Target 与引用完整", report_text)
                self.assertIn("[PASS] 复杂表格 OOXML 一致", report_text)

                with zipfile.ZipFile(root / "out.docx") as zf:
                    out_doc = etree.fromstring(zf.read("word/document.xml"))
                    out_num = etree.fromstring(zf.read("word/numbering.xml"))
                defined_nums = {n.get(W_NS + "numId") for n in out_num.findall(W_NS + "num")}
                self.assertIn("3", defined_nums)
                self.assertIn("18", defined_nums)
                list_num_ids = [
                    n.get(W_NS + "val")
                    for p in out_doc.findall(f".//{W_NS}body/{W_NS}p")
                    if "前置列表项" in "".join(t.text or "" for t in p.iter(W_NS + "t"))
                    for n in p.iter(W_NS + "numId")
                ]
                self.assertEqual(len(list_num_ids), 1)
                self.assertNotIn(list_num_ids[0], ("3", "18"))


if __name__ == "__main__":
    unittest.main()
