# -*- coding: utf-8 -*-
"""Word can renumber styles to IDs previously used by other styles."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_word_compatibility_audit import _make_minimal_docx, W_NS
from validate_docx import DocxPackage


class RefreshedStyleMappingTests(unittest.TestCase):
    def test_renumbering_preserves_heading_levels_and_body_style(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def styles(body_id, heading_id, custom_id):
                return f'''<w:styles xmlns:w="{W_NS}">
                    <w:style w:type="paragraph" w:styleId="{body_id}"><w:name w:val="Normal"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{heading_id}"><w:name w:val="heading 1"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{custom_id}"><w:name w:val="Custom chapter"/></w:style>
                </w:styles>'''

            template = _make_minimal_docx(root / "template.docx", "", styles("1", "2", "3"))
            body = '''<w:p><w:pPr><w:pStyle w:val="1"/></w:pPr><w:r><w:t>Chapter</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="n"/></w:pPr><w:r><w:t>Body</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="2"/></w:pPr><w:r><w:t>Custom</w:t></w:r></w:p>'''
            output = _make_minimal_docx(root / "output.docx", body, styles("n", "1", "2"))
            package = DocxPackage(str(output))
            package.remap_template_styles(DocxPackage(str(template)), {1: "2", 2: "3"}, "1")
            self.assertEqual([(event.kind, event.value) for event in package.body_events()], [
                ("H", (1, "Chapter")), ("P", "Body"), ("H", (2, "Custom")),
            ])

    def test_padded_heading_styles_preserve_shallowest_level_and_pass_semantics(self):
        from validate_docx import word_semantic_preservation_errors

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def styles(body_id, h1, h2, h3, h4):
                return f'''<w:styles xmlns:w="{W_NS}">
                    <w:style w:type="paragraph" w:styleId="{body_id}"><w:name w:val="Normal"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{h1}"><w:name w:val="heading 1"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{h2}"><w:name w:val="heading 2"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{h3}"><w:name w:val="heading 3"/></w:style>
                    <w:style w:type="paragraph" w:styleId="{h4}"><w:name w:val="heading 4"/></w:style>
                </w:styles>'''

            heading_styles = {1: "2", 2: "4", 3: "5", 4: "7", 5: "7", 6: "7"}
            template = _make_minimal_docx(root / "template.docx", "", styles("1", "2", "4", "5", "7"))
            body = '''<w:p><w:pPr><w:pStyle w:val="1"/></w:pPr><w:r><w:t>H1</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="4"/></w:pPr><w:r><w:t>Subhead</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="a"/></w:pPr><w:r><w:t>Body</w:t></w:r></w:p>'''
            output = _make_minimal_docx(root / "output.docx", body, styles("a", "1", "2", "3", "4"))
            tpl_pkg = DocxPackage(str(template), heading_styles=heading_styles)
            out_pkg = DocxPackage(str(output))
            out_pkg.remap_template_styles(tpl_pkg, heading_styles, "1")
            self.assertEqual(out_pkg.heading_styles.get("4"), 4)
            self.assertEqual([(event.kind, event.value) for event in out_pkg.body_events()], [
                ("H", (1, "H1")), ("H", (4, "Subhead")), ("P", "Body"),
            ])
            for custom_template in (True, False):
                cfg = {
                    "headingStyles": heading_styles,
                    "bodyStyle": "1",
                    "customTemplate": custom_template,
                }
                errors = word_semantic_preservation_errors(tpl_pkg, out_pkg, cfg)
                self.assertEqual(errors["styles"], [], f"customTemplate={custom_template}: {errors}")

    def test_static_toc_cache_preserves_shallowest_level_for_padded_heading_styles(self):
        from lxml import etree
        from build_docx import synthesize_static_toc_cache

        doc = etree.fromstring(f'''<w:document xmlns:w="{W_NS}">
            <w:body>
                <w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="2"/></w:pPr><w:bookmarkStart w:id="1" w:name="bm_h1"/><w:r><w:t>第一章</w:t></w:r><w:bookmarkEnd w:id="1"/></w:p>
                <w:p><w:pPr><w:pStyle w:val="4"/></w:pPr><w:bookmarkStart w:id="2" w:name="bm_h2"/><w:r><w:t>小节标题</w:t></w:r><w:bookmarkEnd w:id="2"/></w:p>
            </w:body>
        </w:document>'''.encode("utf-8"))
        cfg = {
            "headingStyles": {1: "2", 2: "4", 3: "4", 4: "4", 5: "4", 6: "4"},
            "mergePolicy": {"synthesizeStaticFields": True},
        }
        synthesize_static_toc_cache(doc, cfg, [])
        texts = ["".join(t.text or "" for t in p.iter(f"{{{W_NS}}}t")) for p in doc.iter(f"{{{W_NS}}}p")]
        self.assertTrue(any("小节标题" in txt for txt in texts), f"TOC cache missed padded H2: {texts}")

    def test_effective_heading_level_handles_padded_and_fallback_maps(self):
        from validate_docx import effective_heading_level

        distinct = {1: "2", 2: "3", 3: "5", 4: "6", 5: "7", 6: "8"}
        for lvl in range(1, 7):
            self.assertEqual(effective_heading_level(lvl, distinct), lvl)

        padded_h6_to_h5 = {1: "2", 2: "3", 3: "5", 4: "6", 5: "7", 6: "7"}
        self.assertEqual(effective_heading_level(5, padded_h6_to_h5), 5)
        self.assertEqual(effective_heading_level(6, padded_h6_to_h5), 5)
        self.assertEqual(effective_heading_level(7, padded_h6_to_h5), 5)

        padded_h2 = {1: "2", 2: "4", 3: "4", 4: "4", 5: "4", 6: "4"}
        self.assertEqual(effective_heading_level(1, padded_h2), 1)
        for lvl in range(2, 7):
            self.assertEqual(effective_heading_level(lvl, padded_h2), 2)

        gapped = {1: "2", 3: "5"}
        self.assertEqual(effective_heading_level(2, gapped), 1)
        self.assertEqual(effective_heading_level(4, gapped), 3)
        self.assertEqual(effective_heading_level(1, {2: "3"}), 2)
        self.assertEqual(effective_heading_level(6, {}), 6)
        self.assertEqual(effective_heading_level(6, None), 6)

    def test_ensure_heading_styles_xml_materializes_missing_styles_and_numbering(self):
        from lxml import etree
        from doc_tool.domain.ooxml import ensure_heading_styles_xml

        w = "{" + W_NS + "}"
        styles_h1_to_h4 = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{W_NS}">'
            f'  <w:style w:type="paragraph" w:styleId="1" w:default="1"><w:name w:val="Normal"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 1"/><w:semiHidden/>'
            f'    <w:pPr><w:pageBreakBefore/><w:numPr><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="4"><w:name w:val="heading 2"/>'
            f'    <w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="5"><w:name w:val="heading 3"/>'
            f'    <w:pPr><w:numPr><w:ilvl w:val="2"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="6"><w:name w:val="heading 4"/>'
            f'    <w:link w:val="6Char"/><w:semiHidden/><w:unhideWhenUsed/>'
            f'    <w:pPr><w:numPr><w:ilvl w:val="3"/><w:numId w:val="2"/></w:numPr><w:outlineLvl w:val="3"/></w:pPr></w:style>'
            f'  <w:style w:type="character" w:styleId="6Char"><w:name w:val="标题 4 Char"/></w:style>'
            f'</w:styles>'
        ).encode("utf-8")
        numbering_disabled_h6 = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:numbering xmlns:w="{W_NS}">'
            f'  <w:abstractNum w:abstractNumId="0">'
            f'    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:suff w:val="nothing"/><w:lvlText w:val="第%1章 "/></w:lvl>'
            f'    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>'
            f'    <w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3"/></w:lvl>'
            f'    <w:lvl w:ilvl="3"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3.%4"/></w:lvl>'
            f'    <w:lvl w:ilvl="4"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3.%4.%5"/>'
            f'      <w:pPr><w:tabs><w:tab w:val="left" w:pos="1440"/></w:tabs><w:ind w:left="0"/></w:pPr></w:lvl>'
            f'    <w:lvl w:ilvl="5"><w:start w:val="1"/><w:numFmt w:val="none"/><w:suff w:val="nothing"/><w:lvlText w:val=""/>'
            f'      <w:pPr><w:ind w:left="0"/></w:pPr></w:lvl>'
            f'  </w:abstractNum>'
            f'  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            f'</w:numbering>'
        ).encode("utf-8")

        new_st, new_num, resolved, synth = ensure_heading_styles_xml(
            styles_h1_to_h4,
            {1: "2", 2: "4", 3: "5", 4: "6", 5: "6", 6: "6"},
            numbering_xml=numbering_disabled_h6,
            body_style="1",
        )
        self.assertEqual(synth, [5, 6])
        self.assertEqual(resolved, {1: "2", 2: "4", 3: "5", 4: "6", 5: "Heading5", 6: "Heading6"})

        st_root = etree.fromstring(new_st)
        by_id = {s.get(w + "styleId"): s for s in st_root.findall(w + "style")}
        for lvl, sid in ((5, "Heading5"), (6, "Heading6")):
            el = by_id[sid]
            self.assertEqual(el.find(w + "name").get(w + "val"), f"heading {lvl}")
            self.assertEqual(el.find(w + "next").get(w + "val"), "1")
            self.assertIsNotNone(el.find(w + "qFormat"))
            self.assertIsNone(el.find(w + "link"))
            self.assertIsNone(el.find(w + "semiHidden"))
            self.assertIsNone(el.find(w + "unhideWhenUsed"))
            self.assertIsNone(el.find(f"{w}pPr/{w}pageBreakBefore"))
            self.assertEqual(el.find(f"{w}pPr/{w}outlineLvl").get(w + "val"), str(lvl - 1))
            self.assertEqual(el.find(f"{w}pPr/{w}numPr/{w}ilvl").get(w + "val"), str(lvl - 1))

        num_root = etree.fromstring(new_num)
        lvl5 = next(l for l in num_root.iter(w + "lvl") if l.get(w + "ilvl") == "5")
        self.assertEqual(lvl5.find(w + "numFmt").get(w + "val"), "decimal")
        self.assertEqual(lvl5.find(w + "lvlText").get(w + "val"), "%1.%2.%3.%4.%5.%6")
        self.assertIsNone(lvl5.find(w + "suff"))
        ppr5 = lvl5.find(w + "pPr")
        ppr5_tags = [etree.QName(c).localname for c in ppr5]
        self.assertLess(ppr5_tags.index("tabs"), ppr5_tags.index("ind"))
        self.assertEqual(ppr5.find(f"{w}tabs/{w}tab").get(w + "pos"), "1800")

        # 幂等：已具备 1..6 级时不改字节
        s2, n2, r2, sy2 = ensure_heading_styles_xml(new_st, resolved, numbering_xml=new_num, body_style="1")
        self.assertEqual(sy2, [])
        self.assertEqual(s2, new_st)
        self.assertEqual(n2, new_num)
        self.assertEqual(r2, resolved)

        # 无标题样式模板原样保留
        no_h_styles = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{W_NS}"><w:style w:type="paragraph" w:styleId="1"><w:name w:val="Normal"/></w:style></w:styles>'
        ).encode("utf-8")
        s3, _, _, sy3 = ensure_heading_styles_xml(no_h_styles, {})
        self.assertEqual(sy3, [])
        self.assertEqual(s3, no_h_styles)

        # Heading5 已被非标题样式占用（大小写碰撞）时回退 DocHeading5；且项目符号 numId=1 不被误改
        colliding = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{W_NS}">'
            f'  <w:style w:type="paragraph" w:styleId="1"><w:name w:val="Normal"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 1"/><w:pPr><w:pageBreakBefore/><w:outlineLvl w:val="0"/></w:pPr></w:style>'
            f'  <w:style w:type="character" w:styleId="heading5"><w:name w:val="CustomBoxChar"/></w:style>'
            f'</w:styles>'
        ).encode("utf-8")
        bullet_num = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:numbering xmlns:w="{W_NS}">'
            f'  <w:abstractNum w:abstractNumId="0">'
            f'    <w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/></w:lvl>'
            f'    <w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/><w:lvlText w:val="o"/></w:lvl>'
            f'  </w:abstractNum>'
            f'  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            f'</w:numbering>'
        ).encode("utf-8")
        s4, n4, r4, sy4 = ensure_heading_styles_xml(colliding, numbering_xml=bullet_num)
        self.assertEqual(sy4, [2, 3, 4, 5, 6])
        self.assertEqual(r4[5], "DocHeading5")
        self.assertEqual(n4, bullet_num)
        s4_root = etree.fromstring(s4)
        h2_el = next(s for s in s4_root.findall(w + "style") if s.get(w + "styleId") == r4[2])
        self.assertIsNone(h2_el.find(f"{w}pPr/{w}pageBreakBefore"))

    def test_padded_heading_styles_build_and_validate_pre_and_post(self):
        import zipfile
        from lxml import etree
        from scripts.tests import core_fixtures as fixtures
        from build_docx import build as build_docx
        from validate_docx import validate as validate_docx

        def rewrite_zip(src_path: Path, dst_path: Path, replacements: dict, removals=()):
            with zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename in removals:
                        continue
                    data = replacements.get(item.filename, zin.read(item.filename))
                    zout.writestr(item.filename, data)

        styles_1_to_5 = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{W_NS}">'
            f'  <w:style w:type="paragraph" w:styleId="1" w:default="1"><w:name w:val="Normal"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 1"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="3"><w:name w:val="heading 2"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="5"><w:name w:val="heading 3"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="6"><w:name w:val="heading 4"/></w:style>'
            f'  <w:style w:type="paragraph" w:styleId="7"><w:name w:val="heading 5"/></w:style>'
            f'</w:styles>'
        ).encode("utf-8")

        w = "{" + W_NS + "}"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_tpl = root / "base.docx"
            tpl_path = root / "template.docx"
            fixtures.build_docx(base_tpl, [("p", "占位")])
            with zipfile.ZipFile(base_tpl, "r") as zf:
                base_doc = etree.fromstring(zf.read("word/document.xml"))
            body_el = base_doc.find(w + "body")
            for child in list(body_el):
                if child.tag != w + "sectPr":
                    body_el.remove(child)
            rewrite_zip(
                base_tpl,
                tpl_path,
                {
                    "word/document.xml": etree.tostring(base_doc, xml_declaration=True, encoding="UTF-8"),
                    "word/styles.xml": styles_1_to_5,
                },
            )

            content_root = root / "content"
            chap_dir = content_root / "第1章 概览"
            chap_dir.mkdir(parents=True)
            (chap_dir / "1.1 功能.md").write_text(
                "### 子节一\n\n"
                "#### 布局结构\n\n"
                "##### 治疗信息\n\n"
                "###### 起始页\n\n"
                "正文段落。\n",
                encoding="utf-8",
            )
            (root / "assets" / "tables").mkdir(parents=True)
            out_path = root / "out.docx"
            pre_report = root / "pre.md"
            post_report = root / "post.md"
            neg_report = root / "neg.md"

            cfg = {
                "documentType": "general",
                "documentNo": "DOC-PAD-1",
                "documentName": "PaddedHeadingTest",
                "documentVersion": "1.0",
                "headingStyles": {1: "2", 2: "3", 3: "5", 4: "6", 5: "7", 6: "7"},
                "bodyStyle": "1",
                "customTemplate": True,
                "paths": {
                    "template": str(tpl_path),
                    "content_root": str(content_root),
                    "asset_root": str(root / "assets"),
                    "table_root": str(root / "assets" / "tables"),
                    "output": str(out_path),
                },
                "_base": str(root),
            }
            build_docx(config=cfg)
            self.assertTrue(
                validate_docx(config=cfg, require_refreshed=False, report_override=str(pre_report)),
                pre_report.read_text(encoding="utf-8"),
            )

            # 模拟 Word 刷新后重新编号 styleId 并消费 settings.xml updateFields
            remap = {"1": "a", "2": "b1", "3": "b2", "5": "b3", "6": "b4", "7": "b5"}
            with zipfile.ZipFile(out_path, "r") as zf:
                doc_root = etree.fromstring(zf.read("word/document.xml"))
                styles_root = etree.fromstring(zf.read("word/styles.xml"))
                settings_root = etree.fromstring(zf.read("word/settings.xml"))
            for node in styles_root.iter(w + "style"):
                sid = node.get(w + "styleId")
                if sid in remap:
                    node.set(w + "styleId", remap[sid])
            for pstyle in doc_root.iter(w + "pStyle"):
                val = pstyle.get(w + "val")
                if val in remap:
                    pstyle.set(w + "val", remap[val])
            for uf in list(settings_root.findall(w + "updateFields")):
                settings_root.remove(uf)
            refreshed_path = root / "refreshed.docx"
            rewrite_zip(
                out_path,
                refreshed_path,
                {
                    "word/document.xml": etree.tostring(doc_root, xml_declaration=True, encoding="UTF-8"),
                    "word/styles.xml": etree.tostring(styles_root, xml_declaration=True, encoding="UTF-8"),
                    "word/settings.xml": etree.tostring(settings_root, xml_declaration=True, encoding="UTF-8"),
                },
            )
            self.assertTrue(
                validate_docx(
                    config=cfg,
                    output_override=str(refreshed_path),
                    require_refreshed=True,
                    report_override=str(post_report),
                ),
                post_report.read_text(encoding="utf-8"),
            )

            # 负向校验：把 H6 错改成 H4 样式时仍必须 FAIL
            with zipfile.ZipFile(out_path, "r") as zf:
                bad_doc = etree.fromstring(zf.read("word/document.xml"))
            for p in bad_doc.iter(w + "p"):
                txt = "".join(t.text or "" for t in p.iter(w + "t"))
                if txt.strip() == "起始页":
                    ps = p.find(f"{w}pPr/{w}pStyle")
                    ps.set(w + "val", "6")
            bad_path = root / "bad.docx"
            rewrite_zip(
                out_path,
                bad_path,
                {"word/document.xml": etree.tostring(bad_doc, xml_declaration=True, encoding="UTF-8")},
            )
            self.assertFalse(
                validate_docx(
                    config=cfg,
                    output_override=str(bad_path),
                    require_refreshed=False,
                    report_override=str(neg_report),
                )
            )


class FormalTocTests(unittest.TestCase):
    def test_formal_build_defers_cache_but_diagnostic_keeps_policy(self):
        import test_project_build as fixtures
        from doc_tool.adapters import kernel
        from doc_tool.application.pipeline import run_pipeline
        from doc_tool.domain.merge_policy import MergePolicy

        with tempfile.TemporaryDirectory() as directory:
            root = fixtures._setup_project(directory)
            manifest = fixtures._make_manifest(root)
            paths = manifest.resolve_paths(root)
            policy = MergePolicy(synthesize_static_fields=True, auto_shift_inline_headings=True)
            with mock.patch.object(kernel, "build_with_project", wraps=kernel.build_with_project) as build:
                result = run_pipeline(manifest, paths, skip_word_refresh=True, merge_policy=policy)
                self.assertTrue(result.success)
                self.assertIs(build.call_args.kwargs["merge_policy"], policy)
            with mock.patch.object(kernel, "build_with_project", wraps=kernel.build_with_project) as build:
                with mock.patch.object(kernel, "refresh_with_project", return_value=(False, "word_unavailable")):
                    result = run_pipeline(manifest, paths, word_available=True, merge_policy=policy)
                self.assertFalse(result.success)
                applied = build.call_args.kwargs["merge_policy"]
                self.assertFalse(applied.synthesize_static_fields)
                self.assertTrue(applied.auto_shift_inline_headings)
                self.assertTrue(policy.synthesize_static_fields)


if __name__ == "__main__":
    unittest.main()
