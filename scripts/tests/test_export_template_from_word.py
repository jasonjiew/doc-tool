# -*- coding: utf-8 -*-
"""OpenSpec 变更 export-template-from-word 端到端与回归测试。

覆盖核心需求（REQ-TPL-01 ~ REQ-TPL-12）：
1. 输入格式与安全校验（拒绝 .doc、伪装扩展名、损坏包），源文件保持只读不变；
2. 预览与实际清理共享统一标准化节点坐标系（展开非目录 w:sdt、跳过目录域/跨段 TOC）；
3. 无 Heading 1 / 引言前导段落与手动边界微调、预览后源文件修改拦截；
4. 多节文档分节属性（sectPr）保留、页眉/页脚/图片清理、旧目录缓存清除、仅清除区批注/脚注/尾注/修订及跨区标记清理；
5. 生成模板自动选中、另存为独立 DOCX（重名冲突/不可写处理）、模板库与已有模板复用；
6. 样式与文档属性切换并隔离到本轮快照、部分章节独立勾选（含 _index.md）、项目顺序与父级合成；
7. 跨搜索保留勾选与筛选批处理、零勾选提示、范围外引用告警、当前未保存缓冲冻结；
8. 同轮重试校验冻结快照模板与 _index.md、源变化隔离、缺失模板快照不可伪造（export-origin-unavailable）；
9. 遗留 ExportRequest / EffectiveSnapshot / export-result.json 向后兼容；
10. 桌面设置对话框 + MainWindow + 成果视图完整交互与输出 DOCX 内容核验。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from lxml import etree
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.tests import core_fixtures as fixtures  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QScrollArea, QSplitter  # noqa: E402

from doc_tool.adapters.importer import generate_template  # noqa: E402
from doc_tool.application.effective_snapshot import (  # noqa: E402
    EffectiveSnapshot,
    capture_snapshot,
    discover_export_chapters,
)
from doc_tool.application.export_template import (  # noqa: E402
    ExportTemplateError,
    SourceFileChangedError,
    cleanup_template_staging_dir,
    create_template_staging_dir,
    generate_derived_template,
    inspect_word_template_source,
    save_derived_template,
    update_boundary_plan,
    verify_generated_template,
)
from doc_tool.application.intake_contract import (  # noqa: E402
    FORMAT_DOCX,
    FORMAT_HTML,
    FORMAT_PDF,
    SCOPE_CHAPTERS,
    SCOPE_CURRENT_CHAPTER,
    SCOPE_PROJECT,
    SOURCE_MODE_CURRENT_BUFFER,
    SOURCE_MODE_SAVED,
    STATUS_PENDING_CONVERT,
    TEMPLATE_KIND_EXISTING,
    TEMPLATE_KIND_GENERATED,
    TEMPLATE_KIND_PROJECT,
    ExportRequest,
    ExportScope,
    TemplateSelection,
    sha256_file,
)
from doc_tool.application.project_export import (  # noqa: E402
    read_export_index,
    retry_export_formats,
    run_project_export,
    write_export_index,
)
from doc_tool.domain.manifest import ProjectManifest  # noqa: E402
from doc_tool.ui.export_settings_dialog import ExportSettingsDialog  # noqa: E402
from doc_tool.ui.main_window import MainWindow  # noqa: E402
from doc_tool.ui.styles import apply_theme  # noqa: E402

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
PR_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
DC_NS = "http://purl.org/dc/elements/1.1/"
W = "{" + W_NS + "}"
R = "{" + R_NS + "}"


def _png_bytes(color=(32, 96, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


def _styles_custom() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="{w}">'
        '<w:style w:type="paragraph" w:default="1" w:styleId="BodyText">'
        '<w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:customStyle="1" w:styleId="TitleLv1">'
        '<w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:customStyle="1" w:styleId="TitleLv2">'
        '<w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:customStyle="1" w:styleId="TitleLv3">'
        '<w:name w:val="heading 3"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="TOC1"><w:name w:val="toc 1"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="TOCHeading"><w:name w:val="TOC Heading"/></w:style>'
        '</w:styles>'
    ).format(w=W_NS).encode("utf-8")


def _settings_xml() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:settings xmlns:w="{w}"/>'
    ).format(w=W_NS).encode("utf-8")


def _numbering_xml() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:numbering xmlns:w="{w}"/>'
    ).format(w=W_NS).encode("utf-8")


def _img_p(rid: str, label: str = "img") -> str:
    return (
        '<w:p><w:r><w:drawing><wp:inline xmlns:wp="{wp}">'
        '<wp:extent cx="9525" cy="9525"/>'
        '<wp:docPr id="1" name="{lbl}"/>'
        '<a:graphic xmlns:a="{a}"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="{pic}"><pic:nvPicPr><pic:cNvPr id="1" name="{lbl}"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="{rid}" xmlns:r="{r}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="9525" cy="9525"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
        '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
    ).format(wp=WP_NS, a=A_NS, pic=PIC_NS, r=R_NS, rid=rid, lbl=label)


def _write_rich_word_docx(path: Path) -> Path:
    """构造多节、含封面/修订表/TOC/页眉页脚/批注/脚注/尾注/修订/媒体的完整合成 DOCX。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    body_xml = (
        # idx 0: 封面标题段落（含保留区图片 rIdCover + 保留区批注 id="1" + 保留区配对书签 id="10"）
        '<w:p>'
        '<w:bookmarkStart w:id="10" w:name="FixedBookmark"/>'
        '<w:commentRangeStart w:id="1"/>'
        '<w:r><w:t>项目方案说明书</w:t></w:r>'
        '<w:commentRangeEnd w:id="1"/><w:r><w:commentReference w:id="1"/></w:r>'
        '<w:bookmarkEnd w:id="10"/>'
        '</w:p>'
        + _img_p("rIdCover", "cover.png")  # idx 1
        # idx 2: 封面脚注 id="1" + 跨区批注起点 id="2" + 跨区断裂书签起点 id="11" + 封面 section break (竖向 11906x16838)
        + '<w:p>'
        '<w:pPr><w:sectPr>'
        '<w:headerReference w:type="default" r:id="rIdHdr1"/>'
        '<w:footerReference w:type="default" r:id="rIdFtr1"/>'
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        '</w:sectPr></w:pPr>'
        '<w:bookmarkStart w:id="11" w:name="BrokenSpanBm"/>'
        '<w:commentRangeStart w:id="2"/>'
        '<w:r><w:t>封面备注</w:t></w:r>'
        '<w:r><w:footnoteReference w:id="1"/></w:r>'
        '</w:p>'
        # idx 3: 修订记录表（含保留区修订 w:ins + 尾注 id="1"）
        + '<w:tbl><w:tr><w:tc><w:p>'
        '<w:ins w:id="1" w:author="Editor" w:date="2026-01-01T00:00:00Z"><w:r><w:t>V1.0</w:t></w:r></w:ins>'
        '<w:r><w:endnoteReference w:id="1"/></w:r>'
        '</w:p></w:tc></w:tr></w:tbl>'
        # idx 4: w:sdt 目录控件（内含 TOC Heading、TOC1 错用 TitleLv1 的假标题、PAGEREF 与 _Toc 书签）
        + '<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj></w:sdtPr>'
        '<w:sdtContent>'
        '<w:p><w:pPr><w:pStyle w:val="TOCHeading"/></w:pPr><w:r><w:t>目 录</w:t></w:r></w:p>'
        '<w:p>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '</w:p>'
        '<w:p><w:pPr><w:pStyle w:val="TitleLv1"/></w:pPr>'
        '<w:bookmarkStart w:id="99" w:name="_Toc0001"/>'
        '<w:hyperlink w:anchor="_TocOld"><w:r><w:t>1 旧章目录</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGEREF _TocOld \\h </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:t>5</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:hyperlink>'
        '<w:bookmarkEnd w:id="99"/>'
        '</w:p>'
        '<w:p><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        '</w:sdtContent></w:sdt>'
        # idx 5..7: 跨段落裸 TOC 复杂域（再测试非 sdt 目录域跳过）
        + '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> TOC \\o "1-2" </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="TitleLv1"/></w:pPr><w:r><w:t>旧裸目录伪一级标题</w:t></w:r></w:p>'
        '<w:p><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        # idx 8: 由块级非目录 w:sdt 包裹的正文首个真正一级标题（unwrap 后暴露！）
        + '<w:sdt><w:sdtContent>'
        '<w:p><w:pPr><w:pStyle w:val="TitleLv1"/></w:pPr><w:r><w:t>1 系统概述</w:t></w:r></w:p>'
        # idx 9: 清除区段落（含仅清除区批注 3、脚注 2、尾注 2、修订 w:del，及跨区批注2与书签11闭合）
        '<w:p>'
        '<w:commentRangeEnd w:id="2"/><w:r><w:commentReference w:id="2"/></w:r>'
        '<w:bookmarkEnd w:id="11"/>'
        '<w:commentRangeStart w:id="3"/><w:r><w:t>旧正文内容</w:t></w:r><w:commentRangeEnd w:id="3"/><w:r><w:commentReference w:id="3"/></w:r>'
        '<w:del w:id="2" w:author="Editor" w:date="2026-01-01T00:00:00Z"><w:r><w:delText>待删旧文</w:delText></w:r></w:del>'
        '<w:r><w:footnoteReference w:id="2"/></w:r>'
        '<w:r><w:endnoteReference w:id="2"/></w:r>'
        '</w:p>'
        # idx 10: 清除区图片（rIdBody）
        + _img_p("rIdBody", "body_only.png")
        # idx 11: 正文节结束 sectPr（挂在段落 pPr 中：带正文页眉 rIdHdr1，纵向 11906x16838，必须升级保留为新 body/sectPr！）
        + '<w:p><w:pPr><w:sectPr>'
        '<w:headerReference w:type="default" r:id="rIdHdr1"/>'
        '<w:footerReference w:type="default" r:id="rIdFtr1"/>'
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1800" w:right="1800" w:bottom="1800" w:left="1800" w:header="851" w:footer="992" w:gutter="0"/>'
        '</w:sectPr></w:pPr><w:r><w:t>正文节结尾</w:t></w:r></w:p>'
        # idx 12: 附录一级标题（位于最后横向节）
        + '<w:p><w:pPr><w:pStyle w:val="TitleLv1"/></w:pPr><w:r><w:t>附录 横向章节</w:t></w:r></w:p>'
        '</w:sdtContent></w:sdt>'
        # body 末尾直属 sectPr（属于附录横向节 rIdHdr2：应当在清除附录后由正文节 sectPr 取代，不得把横向带进正文模板！）
        + '<w:sectPr>'
        '<w:headerReference w:type="default" r:id="rIdHdr2"/>'
        '<w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>'
        '<w:pgMar w:top="1000" w:right="1000" w:bottom="1000" w:left="1000" w:header="500" w:footer="500" w:gutter="0"/>'
        '</w:sectPr>'
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="{w}" xmlns:r="{r}"><w:body>{body}</w:body></w:document>'
    ).format(w=W_NS, r=R_NS, body=body_xml).encode("utf-8")

    hdr1 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="{w}" xmlns:r="{r}"><w:p><w:r><w:t>Custom Header Logo</w:t></w:r></w:p>'
        + _img_p("rIdLogo", "logo.png")
        + '</w:hdr>'
    ).format(w=W_NS, r=R_NS).encode("utf-8")
    ftr1 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:ftr xmlns:w="{w}"><w:p><w:r><w:t>Custom Footer Page</w:t></w:r></w:p></w:ftr>'
    ).format(w=W_NS).encode("utf-8")
    hdr2 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:hdr xmlns:w="{w}" xmlns:r="{r}"><w:p><w:r><w:t>Appendix Landscape Header</w:t></w:r></w:p>'
        + _img_p("rIdAppImg", "appendix.png")
        + '</w:hdr>'
    ).format(w=W_NS, r=R_NS).encode("utf-8")

    comments = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:comments xmlns:w="{w}">'
        '<w:comment w:id="1" w:author="A"><w:p><w:r><w:t>保留区批注</w:t></w:r></w:p></w:comment>'
        '<w:comment w:id="2" w:author="A"><w:p><w:r><w:t>跨区批注应清除</w:t></w:r></w:p></w:comment>'
        '<w:comment w:id="3" w:author="A"><w:p><w:r><w:t>清除区批注应清除</w:t></w:r></w:p></w:comment>'
        '</w:comments>'
    ).format(w=W_NS).encode("utf-8")

    footnotes = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:footnotes xmlns:w="{w}">'
        '<w:footnote w:type="separator" w:id="-1"><w:p/></w:footnote>'
        '<w:footnote w:type="continuationSeparator" w:id="0"><w:p/></w:footnote>'
        '<w:footnote w:id="1"><w:p><w:r><w:t>保留区脚注</w:t></w:r></w:p></w:footnote>'
        '<w:footnote w:id="2"><w:p><w:r><w:t>清除区脚注</w:t></w:r></w:p></w:footnote>'
        '</w:footnotes>'
    ).format(w=W_NS).encode("utf-8")

    endnotes = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:endnotes xmlns:w="{w}">'
        '<w:endnote w:type="separator" w:id="-1"><w:p/></w:endnote>'
        '<w:endnote w:type="continuationSeparator" w:id="0"><w:p/></w:endnote>'
        '<w:endnote w:id="1"><w:p><w:r><w:t>保留区尾注</w:t></w:r></w:p></w:endnote>'
        '<w:endnote w:id="2"><w:p><w:r><w:t>清除区尾注</w:t></w:r></w:p></w:endnote>'
        '</w:endnotes>'
    ).format(w=W_NS).encode("utf-8")

    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="{pr}">'
        '<Relationship Id="rIdSt" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rIdSet" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>'
        '<Relationship Id="rIdNum" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
        '<Relationship Id="rIdCmt" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>'
        '<Relationship Id="rIdFn" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>'
        '<Relationship Id="rIdEn" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>'
        '<Relationship Id="rIdHdr1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        '<Relationship Id="rIdFtr1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        '<Relationship Id="rIdHdr2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header2.xml"/>'
        '<Relationship Id="rIdCover" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/cover.png"/>'
        '<Relationship Id="rIdBody" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/body_only.png"/>'
        '</Relationships>'
    ).format(pr=PR_NS).encode("utf-8")

    hdr1_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="{pr}">'
        '<Relationship Id="rIdLogo" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/logo.png"/>'
        '</Relationships>'
    ).format(pr=PR_NS).encode("utf-8")

    hdr2_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="{pr}">'
        '<Relationship Id="rIdAppImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/appendix.png"/>'
        '</Relationships>'
    ).format(pr=PR_NS).encode("utf-8")

    pkg_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="{pr}">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rIdCore" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '</Relationships>'
    ).format(pr=PR_NS).encode("utf-8")

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="{cp}" xmlns:dc="{dc}">'
        '<dc:title>原始方案模板标题</dc:title>'
        '<dc:subject>Generic Subject</dc:subject>'
        '</cp:coreProperties>'
    ).format(cp=CP_NS, dc=DC_NS).encode("utf-8")

    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="{ct}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>'
        '<Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>'
        '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        '<Override PartName="/word/header2.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '</Types>'
    ).format(ct=CT_NS).encode("utf-8")

    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct_xml)
        z.writestr("_rels/.rels", pkg_rels)
        z.writestr("docProps/core.xml", core_xml)
        z.writestr("word/document.xml", doc_xml)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
        z.writestr("word/styles.xml", _styles_custom())
        z.writestr("word/settings.xml", _settings_xml())
        z.writestr("word/numbering.xml", _numbering_xml())
        z.writestr("word/comments.xml", comments)
        z.writestr("word/footnotes.xml", footnotes)
        z.writestr("word/endnotes.xml", endnotes)
        z.writestr("word/header1.xml", hdr1)
        z.writestr("word/_rels/header1.xml.rels", hdr1_rels)
        z.writestr("word/footer1.xml", ftr1)
        z.writestr("word/header2.xml", hdr2)
        z.writestr("word/_rels/header2.xml.rels", hdr2_rels)
        z.writestr("word/media/cover.png", _png_bytes((10, 20, 30)))
        z.writestr("word/media/logo.png", _png_bytes((40, 50, 60)))
        z.writestr("word/media/body_only.png", _png_bytes((70, 80, 90)))
        z.writestr("word/media/appendix.png", _png_bytes((100, 110, 120)))
    return path


def _build_general_project_with_indexes(project_root: Path) -> Path:
    """构建带父章节 _index.md、子节、跨章引用与项目模板的标准测试项目。"""
    from doc_tool.domain.paths import ProjectPaths

    project_root = fixtures.two_chapter_project(project_root)
    manifest = ProjectManifest.load(project_root)
    content = ProjectPaths(project_root).resolve(manifest.relative_content_root())
    for p in list(content.iterdir()):
        if p.is_dir():
            shutil.rmtree(str(p), ignore_errors=True)
        elif p.suffix == ".md":
            p.unlink()
    ch1 = content / "1 功能"
    ch1.mkdir(parents=True, exist_ok=True)
    (ch1 / "_index.md").write_text("父章节前言正文。\n", encoding="utf-8")
    (ch1 / "1.1 登录.md").write_text("登录节磁盘正文。\n", encoding="utf-8")
    (ch1 / "1.2 登出.md").write_text(
        "登出节参考[架构接口](../2 架构/2.1 接口.md)。\n", encoding="utf-8"
    )
    ch2 = content / "2 架构"
    ch2.mkdir(parents=True, exist_ok=True)
    (ch2 / "_index.md").write_text("架构父章节正文。\n", encoding="utf-8")
    (ch2 / "2.1 接口.md").write_text("接口磁盘正文。\n", encoding="utf-8")
    return project_root


class WordTemplateServiceTests(unittest.TestCase):
    def setUp(self):
        self.work = fixtures.scratch_dir("tpl-svc")
        self.addCleanup(lambda: fixtures.cleanup(self.work))
        self.staging = create_template_staging_dir(self.work / "staging")

    def test_rejects_doc_missing_and_corrupt_files(self):
        doc_path = self.work / "legacy.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1fake-doc")
        with self.assertRaises(ExportTemplateError):
            inspect_word_template_source(doc_path)

        disguised = self.work / "disguised.docx"
        disguised.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1fake-doc")
        with self.assertRaises(ExportTemplateError):
            inspect_word_template_source(disguised)

        corrupt = self.work / "corrupt.docx"
        corrupt.write_bytes(b"not-a-zip")
        with self.assertRaises(ExportTemplateError):
            inspect_word_template_source(corrupt)

        with self.assertRaises(ExportTemplateError):
            inspect_word_template_source(self.work / "missing.docx")

    def test_preview_clean_multipage_section_toc_and_auxiliary_cleanup(self):
        src = _write_rich_word_docx(self.work / "rich.docx")
        orig_sha = sha256_file(src)

        plan = inspect_word_template_source(src)
        self.assertEqual(plan.start_reason, "first_heading1")
        # idx 0..7 分别为：0标题段 1封面图 2封面sect 3修订表 4目录sdt 5..7跨段裸TOC域，8 为展开 w:sdt 后的首个正文 Heading1！
        self.assertEqual(plan.default_cut_index, 8)
        self.assertEqual(plan.cut_start_index, 8)
        self.assertEqual(plan.blocks[plan.cut_start_index].label, "[标题1] 1 系统概述")
        self.assertEqual(sha256_file(src), orig_sha, "只读扫描不得改写源 Word")

        derived = generate_derived_template(plan, staging_dir=self.staging)
        self.assertEqual(sha256_file(src), orig_sha, "生成副本不得改写源 Word")

        with zipfile.ZipFile(derived.template_path, "r") as z:
            names = set(z.namelist())
            doc_root = etree.fromstring(z.read("word/document.xml"))
            cmt_root = etree.fromstring(z.read("word/comments.xml"))
            fn_root = etree.fromstring(z.read("word/footnotes.xml"))
            en_root = etree.fromstring(z.read("word/endnotes.xml"))
            rels_root = etree.fromstring(z.read("word/_rels/document.xml.rels"))

        body_text = "".join(doc_root.itertext())
        self.assertIn("项目方案说明书", body_text)
        self.assertIn("V1.0", body_text)
        self.assertNotIn("1 系统概述", body_text)
        self.assertNotIn("旧正文内容", body_text)
        self.assertNotIn("待删旧文", body_text)
        self.assertNotIn("附录 横向章节", body_text)
        self.assertNotIn("1 旧章目录", body_text, "TOC 旧缓存条目应已清除")
        self.assertNotIn("PAGEREF", body_text)

        # 验证目录域 dirty="true" 与保留目录标题
        self.assertIn("目 录", body_text)
        begins = [n for n in doc_root.iter(W + "fldChar") if n.get(W + "fldCharType") == "begin"]
        self.assertTrue(any(b.get(W + "dirty") == "true" for b in begins))

        # 验证截断点所属正文章节 sectPr 升级为主体末尾 sectPr（纵向 11906x16838，非附录横向！）
        body = doc_root.find(W + "body")
        self.assertEqual(body[-1].tag, W + "sectPr")
        pg_sz = body[-1].find(W + "pgSz")
        self.assertEqual(pg_sz.get(W + "w"), "11906")
        self.assertIsNone(pg_sz.get(W + "orient"))
        pg_mar = body[-1].find(W + "pgMar")
        self.assertEqual(pg_mar.get(W + "top"), "1800")

        # 批注：仅保留 id=1，清除 id=2(跨区) 和 id=3(清除区)
        cmt_ids = {c.get(W + "id") for c in cmt_root.findall(W + "comment")}
        self.assertEqual(cmt_ids, {"1"})
        # 文档中不应遗留失联的 commentRangeStart id=2 或 断裂书签 11；保留书签 10 完好
        surviving_bm = {b.get(W + "id") for b in doc_root.iter(W + "bookmarkStart")}
        self.assertIn("10", surviving_bm)
        self.assertNotIn("11", surviving_bm)
        self.assertNotIn("99", surviving_bm)

        # 脚注/尾注：保留 separator/continuation (-1, 0) 与保留区 1，清除 2
        self.assertEqual({n.get(W + "id") for n in fn_root.findall(W + "footnote")}, {"-1", "0", "1"})
        self.assertEqual({n.get(W + "id") for n in en_root.findall(W + "endnote")}, {"-1", "0", "1"})

        # 媒体与页眉页脚：保留 cover.png、logo.png、header1、footer1；清理 body_only.png、header2、appendix.png
        self.assertIn("word/header1.xml", names)
        self.assertIn("word/footer1.xml", names)
        self.assertNotIn("word/header2.xml", names)
        self.assertIn("word/media/cover.png", names)
        self.assertIn("word/media/logo.png", names)
        self.assertNotIn("word/media/body_only.png", names)
        self.assertNotIn("word/media/appendix.png", names)
        rel_ids = {r.get("Id") for r in rels_root}
        self.assertIn("rIdCover", rel_ids)
        self.assertIn("rIdHdr1", rel_ids)
        self.assertNotIn("rIdBody", rel_ids)
        self.assertNotIn("rIdHdr2", rel_ids)

    def test_missing_heading_and_pre_heading_intro_manual_adjust(self):
        # 1. 无一级标题 -> 回退低级标题与正文首块
        no_h1 = fixtures.build_docx(self.work / "only_h2.docx", [
            ("p", "封面信息"),
            ("h2", "二级章标题"),
            ("p", "二级正文"),
        ])
        plan_h2 = inspect_word_template_source(no_h1)
        self.assertEqual(plan_h2.start_reason, "fallback_heading")
        self.assertEqual(plan_h2.cut_start_index, 1)

        no_any = fixtures.build_docx(self.work / "no_heading.docx", [
            ("p", "第一段前文"),
            ("p", "第二段正文"),
        ])
        plan_any = inspect_word_template_source(no_any)
        self.assertEqual(plan_any.start_reason, "fallback_content")
        self.assertEqual(plan_any.cut_start_index, 0)

        # 2. 一级标题前有引言正文：手动调整起点，预览与清除一致
        intro_doc = fixtures.build_docx(self.work / "intro.docx", [
            ("p", "封面名称"),
            ("p", "引言段落保留"),
            ("h1", "第一章 开始"),
            ("p", "清除正文段落"),
        ])
        plan = inspect_word_template_source(intro_doc)
        self.assertEqual(plan.default_cut_index, 2)
        adjusted = update_boundary_plan(plan, 1)
        self.assertEqual(adjusted.kept_block_count, 1)
        self.assertEqual(adjusted.removed_block_count, 3)

        derived = generate_derived_template(adjusted, staging_dir=self.staging)
        with zipfile.ZipFile(derived.template_path, "r") as z:
            text = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertIn("封面名称", text)
        self.assertNotIn("引言段落保留", text)
        self.assertNotIn("第一章 开始", text)

    def test_source_changed_after_preview_is_blocked(self):
        src = fixtures.build_docx(self.work / "src.docx", [("p", "封面"), ("h1", "一"), ("p", "文")])
        plan = inspect_word_template_source(src)
        fixtures.build_docx(src, [("p", "改动后的封面"), ("h1", "一"), ("p", "文")])
        with self.assertRaises(SourceFileChangedError):
            generate_derived_template(plan, staging_dir=self.staging)

    def test_save_as_collision_unwritable_and_legacy_importer_compat(self):
        src = fixtures.build_docx(self.work / "src2.docx", [("p", "封面"), ("h1", "第一章"), ("p", "正文")])
        plan = inspect_word_template_source(src)
        derived = generate_derived_template(plan, staging_dir=self.staging)

        dest = self.work / "saved" / "my-tpl.docx"
        saved = save_derived_template(derived.template_path, dest)
        self.assertTrue(saved.is_file())
        styles, _ = verify_generated_template(saved)
        self.assertIn(1, styles.heading_styles)

        with self.assertRaises(FileExistsError):
            save_derived_template(derived.template_path, dest, overwrite=False)
        saved2 = save_derived_template(derived.template_path, dest, overwrite=True)
        self.assertEqual(saved2, saved)

        # 验证既有的四参调用 generate_template 完全向后兼容
        compat_out = self.work / "compat-tpl.docx"
        meta = generate_template(src, compat_out)
        self.assertGreaterEqual(meta.body_start_index, 1)

        # 验证取消令牌在扫描与生成阶段边界均能安全中断且不污染目标
        from doc_tool.domain.cancellation import CancellationToken
        from doc_tool.domain.errors import CancelledError

        cancelled = CancellationToken()
        cancelled.request_cancel()
        with self.assertRaises(CancelledError):
            inspect_word_template_source(src, cancel_token=cancelled)
        cancelled_out = self.work / "cancel-staging"
        with self.assertRaises(CancelledError):
            generate_derived_template(plan, staging_dir=cancelled_out, cancel_token=cancelled)
        self.assertFalse((cancelled_out / "derived-template.docx").exists())

    def test_verify_toc_allows_trailing_text_after_field_end_only(self):
        # 回归：复杂 TOC 域 end 所在段落若末尾附带正常说明文字，不应误报残留目录缓存；
        # 但 separate..end 之间若仍含缓存文本则必须拦截。
        src = _write_rich_word_docx(self.work / "trailing-after-end.docx")
        plan = inspect_word_template_source(src)
        derived = generate_derived_template(plan, staging_dir=self.staging)
        tpl = Path(derived.template_path)

        # 在复杂 TOC 域 end run 之后附加一段合法说明 run：应通过校验
        edited_ok = self.work / "trailing-ok.docx"
        with zipfile.ZipFile(str(tpl), "r") as zin, zipfile.ZipFile(str(edited_ok), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    root = etree.fromstring(data)
                    for fc in root.iter(W + "fldChar"):
                        if fc.get(W + "fldCharType") == "end":
                            run = fc.getparent()
                            p = run.getparent() if run is not None else None
                            if p is not None:
                                trailing_r = etree.SubElement(p, W + "r")
                                trailing_t = etree.SubElement(trailing_r, W + "t")
                                trailing_t.text = "表注"
                                break
                    data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                zout.writestr(item, data)
        verify_generated_template(edited_ok)

        # 若在 separate 与 end 之间插入伪残留目录文字，则必须被拦截
        edited_bad = self.work / "trailing-bad.docx"
        with zipfile.ZipFile(str(tpl), "r") as zin, zipfile.ZipFile(str(edited_bad), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    root = etree.fromstring(data)
                    for fc in root.iter(W + "fldChar"):
                        if fc.get(W + "fldCharType") == "separate":
                            run = fc.getparent()
                            p = run.getparent() if run is not None else None
                            if p is not None:
                                idx = list(p).index(run)
                                bad_r = etree.Element(W + "r")
                                bad_t = etree.SubElement(bad_r, W + "t")
                                bad_t.text = "残留目录项"
                                p.insert(idx + 1, bad_r)
                                break
                    data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                zout.writestr(item, data)
        with self.assertRaises(ExportTemplateError):
            verify_generated_template(edited_bad)


class ExportPipelineTemplateAndScopeTests(unittest.TestCase):
    def setUp(self):
        self.work = fixtures.scratch_dir("tpl-pipe")
        self.addCleanup(lambda: fixtures.cleanup(self.work))
        self.project = _build_general_project_with_indexes(self.work / "proj")
        self.staging = create_template_staging_dir(self.work / "staging")

    def test_custom_template_style_and_property_switch_isolated_from_project(self):
        rich_src = _write_rich_word_docx(self.work / "brand-word.docx")
        plan = inspect_word_template_source(rich_src)
        derived = generate_derived_template(plan, staging_dir=self.staging)

        proj_manifest_before = (self.project / "project.yml").read_bytes()
        proj_tpl_before = (self.project / "template" / "template.docx").read_bytes()

        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_PROJECT),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-custom"),
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_GENERATED,
                template_path=derived.template_path,
                template_sha256=derived.template_sha256,
                source_docx=derived.source_docx,
                source_sha256=derived.source_sha256,
                cut_start_index=derived.cut_start_index,
                start_reason=derived.start_reason,
                heading_styles=derived.template_styles.heading_styles,
                body_style=derived.template_styles.body_style,
            ),
        )
        report = run_project_export(req, skip_word_refresh=True)
        docx_res = report.result_for(FORMAT_DOCX)
        self.assertTrue(docx_res.usable, docx_res.message)
        self.assertEqual(report.templateSelection.kind, TEMPLATE_KIND_GENERATED)
        self.assertEqual(report.templateSelection.template_sha256, derived.template_sha256)

        # 验证最终生成 DOCX 实际采用了衍生模板的页眉/封面/TitleLv1 自定义样式/正文内容！
        with zipfile.ZipFile(docx_res.path, "r") as z:
            doc_xml = etree.fromstring(z.read("word/document.xml"))
            hdr_text = "".join(etree.fromstring(z.read("word/header1.xml")).itertext())
        body_text = "".join(doc_xml.itertext())
        styles_used = {
            pstyle.get(W + "val")
            for pstyle in doc_xml.iter(W + "pStyle")
            if pstyle.get(W + "val")
        }
        self.assertIn("Custom Header Logo", hdr_text)
        self.assertIn("项目方案说明书", body_text)
        self.assertIn("登录节磁盘正文", body_text)
        self.assertNotIn("旧正文内容", body_text)
        self.assertIn("TitleLv1", styles_used, "输出应使用新模板的 TitleLv1 样式")

        # 确认项目自身清单、底模及源 Word 完全未被改写
        self.assertEqual((self.project / "project.yml").read_bytes(), proj_manifest_before)
        self.assertEqual((self.project / "template" / "template.docx").read_bytes(), proj_tpl_before)

        # 聚合索引与诊断记录真实模板信息
        loaded = read_export_index(report.indexPath)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.templateSelection.kind, TEMPLATE_KIND_GENERATED)
        self.assertTrue(
            any("template:" in str(item.get("source_kind", "")) for item in (report.diagnostics or {}).get("resources", []))
        )

    def test_scoped_chapters_independent_index_order_buffer_and_omitted_ref_warning(self):
        from doc_tool.domain.paths import ProjectPaths

        content_dir = ProjectPaths(self.project).resolve(
            ProjectManifest.load(self.project).relative_content_root()
        )
        # 1. 不勾选 _index.md，仅以逆序传入 [1.2 登出, 1.1 登录]，且 1.2 使用当前缓冲未保存正文
        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_CHAPTERS, chapters=["1 功能/1.2 登出.md", "1 功能/1.1 登录.md"]),
            source_mode=SOURCE_MODE_CURRENT_BUFFER,
            destination=str(self.work / "out-scoped"),
        )
        disk_12 = (content_dir / "1 功能" / "1.2 登出.md").read_bytes()
        buffers = {
            "1 功能/1.2 登出.md": "未保存缓冲登出正文；参见[架构接口](../2 架构/2.1 接口.md)。\n",
            "1 功能/_index.md": "未勾中父正文不应泄露\n",
        }
        report = run_project_export(req, buffer_texts=buffers, skip_word_refresh=True)
        docx_res = report.result_for(FORMAT_DOCX)
        self.assertTrue(docx_res.usable, docx_res.message)

        # 原盘未写入脏缓冲
        self.assertEqual((content_dir / "1 功能" / "1.2 登出.md").read_bytes(), disk_12)
        with zipfile.ZipFile(docx_res.path, "r") as z:
            text = "".join(etree.fromstring(z.read("word/document.xml")).itertext())

        self.assertIn("未保存缓冲登出正文", text)
        self.assertIn("登录节磁盘正文", text)
        self.assertNotIn("父章节前言正文", text, "未勾选 _index.md 时不得带出父章节正文")
        self.assertNotIn("未勾中父正文不应泄露", text)
        self.assertNotIn("接口磁盘正文", text)
        self.assertIn("功能", text, "应自动合成必需祖先标题")
        self.assertLess(text.find("登录节磁盘正文"), text.find("未保存缓冲登出正文"), "必须按项目顺序而非勾选点击顺序输出")
        self.assertTrue(
            any("跨章引用" in w for w in report.warnings),
            "引用未选章节时应有明确警告：{0}".format(report.warnings),
        )
        self.assertFalse(
            any("资源缺失" in w for w in report.warnings),
            "含空格的跨章 .md 引用不得误报资源缺失：{0}".format(report.warnings),
        )

        # 2. 同时勾选 _index.md（放在列表后半段）+ 1.1 登录，输出中 _index.md 必须在 1.1 之前
        req_with_idx = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_CHAPTERS, chapters=["1 功能/1.1 登录.md", "1 功能/_index.md"]),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-with-idx"),
        )
        rep_idx = run_project_export(req_with_idx, skip_word_refresh=True)
        with zipfile.ZipFile(rep_idx.result_for(FORMAT_DOCX).path, "r") as z:
            t_idx = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertIn("父章节前言正文", t_idx)
        self.assertLess(t_idx.find("父章节前言正文"), t_idx.find("登录节磁盘正文"))

    def test_retry_uses_frozen_snapshot_template_and_blocks_missing_snapshot_template(self):
        # 仅选中 1 功能/_index.md + 自定义模板，先 Word 成功 + PDF 待转换
        rich_src = _write_rich_word_docx(self.work / "retry-word.docx")
        plan = inspect_word_template_source(rich_src)
        derived = generate_derived_template(plan, staging_dir=self.staging)
        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX, FORMAT_PDF],
            scope=ExportScope(kind=SCOPE_CHAPTERS, chapters=["1 功能/_index.md"]),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-retry"),
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_GENERATED,
                template_path=derived.template_path,
                template_sha256=derived.template_sha256,
                source_docx=derived.source_docx,
                source_sha256=derived.source_sha256,
            ),
        )
        with patch("doc_tool.application.project_export._word_available", return_value=False):
            first = run_project_export(req, skip_word_refresh=False, word_available=False)
        self.assertEqual(first.result_for(FORMAT_PDF).status, STATUS_PENDING_CONVERT)
        self.assertTrue((Path(first.snapshotWorkDir) / "template" / "template.docx").is_file())

        # 删除源 Word 与 staging 模板目录后再重试（纯原轮复建），仍能按冻结快照恢复 _index.md 与冻结模板
        rich_src.unlink()
        cleanup_template_staging_dir(self.staging)
        retry_docx = retry_export_formats(first, [FORMAT_DOCX], skip_word_refresh=True)
        self.assertEqual(retry_docx.captureId, first.captureId)
        self.assertEqual(retry_docx.roundId, first.roundId)
        self.assertTrue(retry_docx.result_for(FORMAT_DOCX).usable)
        with zipfile.ZipFile(retry_docx.result_for(FORMAT_DOCX).path, "r") as z:
            t_retry = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertIn("项目方案说明书", t_retry)
        self.assertIn("父章节前言正文", t_retry)

        # 删除快照冻结的 template.docx -> 重试 DOCX 不得静默回退到当前项目模板
        (Path(first.snapshotWorkDir) / "template" / "template.docx").unlink()
        failed_retry = retry_export_formats(first, [FORMAT_DOCX], skip_word_refresh=True)
        # 既保留原结果（或标注 export-origin-unavailable），绝不用当前项目模板覆盖写出！
        self.assertTrue(
            any("原轮捕获不可用" in w for w in failed_retry.warnings)
            or failed_retry.result_for(FORMAT_DOCX).error_code == "export-origin-unavailable"
            or "本次补格式未完成" in failed_retry.result_for(FORMAT_DOCX).message
        )

    def test_legacy_request_snapshot_and_index_backward_compatible(self):
        legacy_req = ExportRequest.from_dict({
            "project_root": str(self.project),
            "formats": ["docx"],
            "scope": {"kind": "project"},
            "source_mode": "saved",
        })
        self.assertEqual(legacy_req.effective_template_selection().kind, TEMPLATE_KIND_PROJECT)

        legacy_snap = EffectiveSnapshot.from_dict({
            "captureId": "cap-old",
            "projectRoot": str(self.project),
        })
        self.assertEqual(legacy_snap.templateSelection.kind, TEMPLATE_KIND_PROJECT)

        idx_file = self.work / "legacy-result.json"
        idx_file.write_text(json.dumps({
            "schemaVersion": 1,
            "roundId": "r-legacy",
            "captureId": "c-legacy",
            "scope": {"kind": "project", "chapters": [], "current": ""},
            "sourceMode": "saved",
            "results": [],
        }), encoding="utf-8")
        rep = read_export_index(idx_file)
        self.assertIsNotNone(rep)
        self.assertEqual(rep.templateSelection.kind, TEMPLATE_KIND_PROJECT)

    def test_existing_template_with_body_content_auto_stripped_and_pure_template_untouched(self):
        """已有模板入口同时兼容「带完整正文的成品文档」与「已清正文的纯模板」。"""
        rich_src = _write_rich_word_docx(self.work / "full-doc-as-existing-tpl.docx")
        rich_sha_before = sha256_file(rich_src)
        proj_tpl_before = (self.project / "template" / "template.docx").read_bytes()

        # 1. 直接选用带完整正文/旧目录/旧图片的 Word 作为「已有模板」：应自动剥离旧正文并导出成功
        req_full = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_PROJECT),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-existing-full"),
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_EXISTING,
                template_path=str(rich_src),
                template_sha256=rich_sha_before,
                template_name=rich_src.name,
            ),
        )
        report = run_project_export(req_full, skip_word_refresh=True)
        docx_res = report.result_for(FORMAT_DOCX)
        self.assertTrue(docx_res.usable, docx_res.message)
        self.assertEqual(report.templateSelection.kind, TEMPLATE_KIND_EXISTING)
        self.assertEqual(report.templateSelection.template_sha256, rich_sha_before)
        self.assertEqual(sha256_file(rich_src), rich_sha_before, "原文件不得被改写")
        self.assertTrue(
            any("自动清除旧正文" in w for w in report.warnings),
            f"应提示自动清除了旧正文: {report.warnings}",
        )

        with zipfile.ZipFile(docx_res.path, "r") as z:
            doc_xml = etree.fromstring(z.read("word/document.xml"))
            hdr_text = "".join(etree.fromstring(z.read("word/header1.xml")).itertext())
        body_text = "".join(doc_xml.itertext())
        self.assertIn("Custom Header Logo", hdr_text)
        self.assertIn("项目方案说明书", body_text)
        self.assertIn("登录节磁盘正文", body_text)
        self.assertNotIn("旧正文内容", body_text)
        self.assertNotIn("待删旧文", body_text)
        self.assertNotIn("附录 横向章节", body_text)
        self.assertEqual((self.project / "template" / "template.docx").read_bytes(), proj_tpl_before)

        # 冻结快照内的 template.docx 已清理且 templateHash 与之匹配，补格式重试仍成功
        retry_rep = retry_export_formats(report, [FORMAT_DOCX], skip_word_refresh=True)
        self.assertTrue(retry_rep.result_for(FORMAT_DOCX).usable)

        # 2. 选用已清除正文的纯模板：不触发误清除、无多余清除提醒、封面/目录完整保留
        plan = inspect_word_template_source(rich_src)
        derived = generate_derived_template(plan, staging_dir=self.staging)
        pure_tpl = self.work / "pure-existing-tpl.docx"
        shutil.copy2(derived.template_path, pure_tpl)
        pure_sha = sha256_file(pure_tpl)
        req_pure = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_PROJECT),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-existing-pure"),
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_EXISTING,
                template_path=str(pure_tpl),
                template_sha256=pure_sha,
                template_name=pure_tpl.name,
            ),
        )
        pure_rep = run_project_export(req_pure, skip_word_refresh=True)
        self.assertTrue(pure_rep.result_for(FORMAT_DOCX).usable)
        self.assertFalse(any("自动清除旧正文" in w for w in pure_rep.warnings))

        # 3. 含目录且正文未套用 Heading 样式（纯文本编号章节）的文档同样可自动识别并剥离
        unstyled_doc = self.work / "unstyled-post-toc.docx"
        body_xml = (
            "<w:p><w:r><w:t>无样式封面标题</w:t></w:r></w:p>"
            "<w:sdt><w:sdtContent>"
            '<w:p><w:fldSimple w:instr="TOC \\o &quot;1-3&quot;"><w:r><w:t>1 旧章</w:t></w:r></w:fldSimple></w:p>'
            "</w:sdtContent></w:sdt>"
            "<w:p><w:r><w:t>第1章 旧章节标题</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>应当被清除的纯文本旧正文</w:t></w:r></w:p>"
            "<w:sectPr/>"
        )
        with zipfile.ZipFile(str(rich_src), "r") as zin, zipfile.ZipFile(str(unstyled_doc), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    data = (
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<w:document xmlns:w="' + W_NS + '"><w:body>' + body_xml + "</w:body></w:document>"
                    ).encode("utf-8")
                zout.writestr(item, data)
        req_unstyled = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_PROJECT),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-existing-unstyled"),
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_EXISTING,
                template_path=str(unstyled_doc),
                template_sha256=sha256_file(unstyled_doc),
            ),
        )
        unstyled_rep = run_project_export(req_unstyled, skip_word_refresh=True)
        self.assertTrue(unstyled_rep.result_for(FORMAT_DOCX).usable)
        with zipfile.ZipFile(unstyled_rep.result_for(FORMAT_DOCX).path, "r") as z:
            u_text = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertIn("无样式封面标题", u_text)
        self.assertNotIn("应当被清除的纯文本旧正文", u_text)

    def test_validate_pre_failure_surfaces_details_locations_and_report_ref(self):
        """前校验失败时诊断报告必须透出具体失败项、定位与校验报告引用。"""
        from unittest.mock import patch
        from doc_tool.adapters import kernel as kernel_mod

        def _fake_validate(manifest, paths, **kwargs):
            report_override = Path(kwargs["report_override"])
            report_override.parent.mkdir(parents=True, exist_ok=True)
            md_target = paths.content_root / "1 功能" / "1.1 登录.md"
            report_override.write_text(
                "# general 严格校验报告\n\n"
                "- [FAIL] 目录/Markdown 与 Word 元素顺序、上下文严格一致 — 元素数量不一致: expected=5, actual=9；"
                "#1 内容/位置不一致: expected P='登录' ({0}:1); actual H=(1, '错位') (body[2])\n".format(md_target),
                encoding="utf-8",
            )
            return False

        req = ExportRequest(
            project_root=str(self.project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_PROJECT),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "out-val-fail"),
        )
        with patch.object(kernel_mod, "validate_with_project", side_effect=_fake_validate):
            rep = run_project_export(req, skip_word_refresh=True)
        docx_res = rep.result_for(FORMAT_DOCX)
        self.assertFalse(docx_res.usable)
        self.assertEqual(docx_res.error_code, "E2002")
        self.assertEqual(docx_res.failed_stage, "validate_pre")
        self.assertIn("元素数量不一致", docx_res.message)
        self.assertTrue(docx_res.locations, "应提取 Markdown 问题位置")
        self.assertEqual(docx_res.locations[0].get("line"), 1)
        diag_md = Path(rep.diagnosticsMdPath).read_text(encoding="utf-8")
        self.assertIn("general-validation-pre.md", diag_md)
        self.assertIn("1.1 登录.md:1", diag_md)


class DesktopExportTemplateUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.work = fixtures.scratch_dir("tpl-ui")
        self.addCleanup(lambda: fixtures.cleanup(self.work))
        self.project = _build_general_project_with_indexes(self.work / "proj")
        self.window = MainWindow()
        self.window._word_available = False
        self.addCleanup(self._close_window)

    def _close_window(self):
        try:
            if self.window.runner.is_running:
                self.window.runner.cancel()
            deadline = time.monotonic() + 10.0
            while self.window.runner.is_running and time.monotonic() < deadline:
                self._app.processEvents()
                time.sleep(0.01)
            self.window._cleanup_export_template_staging()
            self.window.close()
            self._app.processEvents()
        except Exception:
            pass

    def _pump_until(self, predicate, timeout: float = 15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self._app.processEvents()
        return bool(predicate())

    def test_dialog_preview_adjust_cancel_generate_saveas_and_search_filter(self):
        rich_src = _write_rich_word_docx(self.work / "ui-source.docx")
        bad_doc = self.work / "bad.doc"
        bad_doc.write_bytes(b"\xd0\xcf\x11\xe0legacy")

        from doc_tool.domain.paths import ProjectPaths

        manifest = ProjectManifest.load(self.project)
        content_dir = ProjectPaths(self.project).resolve(manifest.relative_content_root())
        selectable = [rel for rel, _ in discover_export_chapters(content_dir, manifest=manifest)]
        dlg = ExportSettingsDialog(
            project_root=str(self.project),
            destination=str(self.work / "ui-out"),
            chapters=selectable,
            selectable_chapters=selectable,
            project_template_path=str(self.project / "template" / "template.docx"),
            project_template_name="template.docx",
            project_heading_styles=dict(manifest.headingStyles),
            project_body_style=manifest.bodyStyle,
            document_no="DEMO-001",
            document_name="测试系统手册",
            document_version="1.0",
            document_type="general",
        )
        try:
            # 1. 非 .docx 错误拦截，不覆盖原有效模板（项目模板）
            self.assertFalse(dlg.select_existing_template(bad_doc, show_errors=True))
            self.assertEqual(dlg._active_template.kind, TEMPLATE_KIND_PROJECT)

            # 1b. 「已有模板」选用含正文的 Word 文档应允许直接选中并提示导出时自动清除旧正文
            self.assertTrue(dlg.select_existing_template(rich_src, show_errors=True))
            self.assertEqual(dlg.template_kind(), TEMPLATE_KIND_EXISTING)
            self.assertIn("自动清除旧正文", dlg._template_status_label.text())
            dlg._template_mode_buttons[TEMPLATE_KIND_PROJECT].click()
            self._app.processEvents()

            # 2. 异步预览 -> 手动调整起点 -> 生成并自动选中 -> 另存为独立模板
            dlg.start_preview_source(rich_src)
            ok = self._pump_until(
                lambda: dlg._word_plan is not None and not dlg._template_runner.is_running
            )
            self.assertTrue(ok, "异步预览应在超时内完成")
            self.assertEqual(dlg._word_plan.default_cut_index, 8)
            dlg.set_boundary_index(7)
            self.assertEqual(dlg._word_plan.cut_start_index, 7)

            dlg.start_generate_template()
            ok2 = self._pump_until(
                lambda: dlg._active_template is not None
                and dlg._active_template.kind == TEMPLATE_KIND_GENERATED
                and not dlg._template_runner.is_running
            )
            self.assertTrue(ok2, "生成并自动选中模板应完成")

            saved_dest = self.work / "saved_tpl" / "reusable.docx"
            saved_res = dlg.save_current_generated_template(saved_dest)
            self.assertIsNotNone(saved_res)
            self.assertTrue(saved_res.is_file())

            # 3. 选章搜索 + 筛选批处理 + 跨搜索保留勾选 + 零勾选提示
            dlg._scope_combo.setCurrentIndex(dlg._scope_combo.findData(SCOPE_CHAPTERS))
            self.assertTrue(
                str(dlg._chapter_list.item(0).data(Qt.ItemDataRole.UserRole)).endswith("_index.md"),
                "父章节 _index.md 应排在同级子节之前",
            )
            dlg._chapter_search.setText("1.2 登出")
            dlg._check_filtered_btn.click()
            dlg._chapter_search.setText("架构/_index")
            dlg._check_filtered_btn.click()
            dlg._chapter_search.clear()
            selected = dlg.selected_chapters()
            self.assertEqual(selected, ["1 功能/1.2 登出.md", "2 架构/_index.md"])
            self.assertIn("已选 2 /", dlg._chapter_hint.text())

            dlg._uncheck_filtered_btn.click()
            self.assertEqual(dlg.selected_chapters(), [])
            self.assertIn("已选 0 /", dlg._chapter_hint.text())
            self.assertIn("整份文档回退", dlg._chapter_hint.text())

            # 再勾选其中 1 章验证提交请求携带生成模板和勾选范围
            dlg._chapter_search.setText("1 功能/_index")
            dlg._check_filtered_btn.click()
            dlg._on_submit()
            req = dlg.submitted_request()
            self.assertIsNotNone(req)
            self.assertEqual(req.template_selection.kind, TEMPLATE_KIND_GENERATED)
            self.assertEqual(req.scope.chapters, ["1 功能/_index.md"])

            # 4. 通过「从模板库选择」与「选择已有模板」复用独立保存后的 .docx
            from doc_tool.ui.template_library_dialog import TemplateLibraryDialog

            lib_dir = self.work / "lib_templates"
            lib_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(saved_res), str(lib_dir / saved_res.name))
            lib_dlg = TemplateLibraryDialog(
                templates_root=lib_dir,
                state_dir=self.work / "lib_state",
                roots=[],
                project_root=str(self.project),
                selection_mode=True,
                parent=dlg,
            )
            try:
                self._pump_until(lambda: lib_dlg.entry_list.count() > 0, timeout=5.0)
                lib_dlg.entry_list.setCurrentRow(0)
                self.assertEqual(lib_dlg.primary_btn.text(), "选用此模板")
                lib_dlg._on_primary()
                self.assertEqual(lib_dlg.result(), QDialog.DialogCode.Accepted)
                picked_path = lib_dlg.selected_template_path()
                self.assertIsNotNone(picked_path)
                self.assertTrue(dlg.select_existing_template(picked_path))
                self.assertEqual(dlg.template_kind(), TEMPLATE_KIND_EXISTING)
            finally:
                lib_dlg.deleteLater()
        finally:
            cleanup_template_staging_dir(dlg.take_staging_dir())
            dlg.deleteLater()

    def test_async_cancel_staging_cleanup_and_missing_existing_request_blocked(self):
        slow_src = _write_rich_word_docx(self.work / "slow-src.docx")
        fast_src = _write_rich_word_docx(self.work / "fast-src.docx")
        ctx = self.window._export_settings_context_for(self.project) if hasattr(self.window, "_export_settings_context_for") else None
        del ctx
        from doc_tool.ui.controllers.export_orchestrator import collect_export_settings_context

        self.window._open_project_path(str(self.project))
        self._app.processEvents()
        context = collect_export_settings_context(self.window._project_summary, buffers={})
        dlg = ExportSettingsDialog(
            project_root=context["project_root"],
            destination=context["destination"],
            chapters=context["chapters"],
            selectable_chapters=context.get("selectable_chapters"),
            project_template_path=context.get("project_template_path", ""),
            project_template_name=context.get("project_template_name", ""),
            project_heading_styles=context.get("project_heading_styles"),
            project_body_style=context.get("project_body_style", ""),
        )
        try:
            # 1. 启动后台预览后立即取消，保留上一次有效模板（项目模板）
            dlg.start_preview_source(slow_src)
            dlg._cancel_running_template_task(quiet=False)
            self.assertEqual(dlg._active_template.kind, TEMPLATE_KIND_PROJECT)
            self.assertIn("已取消模板处理", dlg._template_status_label.text())

            # 2. 快速连续触发两次预览，旧任务回调必须因序号失效被丢弃
            old_seq = dlg.start_preview_source(slow_src)
            new_seq = dlg.start_preview_source(fast_src)
            self.assertGreater(new_seq, old_seq)
            ok = self._pump_until(
                lambda: dlg._word_plan is not None and (dlg._template_runner is None or not dlg._template_runner.is_running)
            )
            self.assertTrue(ok)
            self.assertEqual(Path(dlg._word_plan.source_docx).resolve(), fast_src.resolve())

            # 3. 暂存目录在生成后拒绝/关闭对话框时必须自动清理
            dlg.start_generate_template()
            ok2 = self._pump_until(
                lambda: dlg._active_template is not None
                and dlg._active_template.kind == TEMPLATE_KIND_GENERATED
                and (dlg._template_runner is None or not dlg._template_runner.is_running)
            )
            self.assertTrue(ok2)
            staging_path = Path(dlg._active_template.template_path).parent
            self.assertTrue(staging_path.exists())
            dlg.reject()
            self.assertFalse(staging_path.exists(), "取消对话框后临时 staging 目录应已清理")
        finally:
            cleanup_template_staging_dir(dlg.take_staging_dir())
            dlg.deleteLater()

        # 4. 恢复原轮时若已有模板文件已丢失，必须报错阻断而不得静默回退到项目模板
        dlg2 = ExportSettingsDialog(
            project_root=context["project_root"],
            destination=context["destination"],
            chapters=context["chapters"],
            selectable_chapters=context.get("selectable_chapters"),
            project_template_path=context.get("project_template_path", ""),
            project_template_name=context.get("project_template_name", ""),
        )
        try:
            missing_tpl = self.work / "gone" / "missing-tpl.docx"
            stale_req = ExportRequest(
                project_root=str(self.project),
                formats=[FORMAT_DOCX],
                destination=context["destination"],
                template_selection=TemplateSelection(
                    kind=TEMPLATE_KIND_EXISTING,
                    template_path=str(missing_tpl),
                    template_name="missing-tpl.docx",
                ),
            )
            dlg2.apply_request(stale_req)
            self.assertEqual(dlg2.template_kind(), TEMPLATE_KIND_EXISTING)
            self.assertIn("不存在", dlg2._template_status_label.text())
            dlg2._on_submit()
            self.assertIsNone(dlg2.submitted_request(), "缺失已有模板时不得静默放行提交")
            self.assertFalse(dlg2._error_label.isHidden())
            self.assertIn("已有模板", dlg2._error_label.text())
        finally:
            cleanup_template_staging_dir(dlg2.take_staging_dir())
            dlg2.deleteLater()

    def test_mainwindow_desktop_entry_export_end_to_end_and_result_view(self):
        rich_src = _write_rich_word_docx(self.work / "mw-source.docx")
        self.window._open_project_path(str(self.project))
        self._app.processEvents()
        # 桌面端主流程 UI 回归走快速离线生成，避免受 _open_project_path 重置探测影响而并发抢占 Word COM
        self.window._word_available = False

        # 注入未保存正文（1.1 登录）
        self.window._collect_buffer_texts = lambda: {
            "1 功能/1.1 登录.md": "桌面端未保存编辑内容\n"
        }

        out_dir = self.work / "mw-desktop-out"

        def _drive_dialog(dlg):
            dlg._destination_entry.setText(str(out_dir))
            if hasattr(dlg, "_refresh_box"):
                dlg._refresh_box.setChecked(False)
            dlg.start_preview_source(rich_src)
            self._pump_until(
                lambda: dlg._word_plan is not None and not dlg._template_runner.is_running
            )
            dlg.start_generate_template()
            self._pump_until(
                lambda: dlg._active_template is not None
                and dlg._active_template.kind == TEMPLATE_KIND_GENERATED
                and not dlg._template_runner.is_running
            )
            dlg._scope_combo.setCurrentIndex(dlg._scope_combo.findData(SCOPE_CHAPTERS))
            dlg._chapter_search.setText("1.1 登录")
            dlg._check_filtered_btn.click()
            dlg._on_submit()
            return dlg.result()

        with patch.object(ExportSettingsDialog, "exec", _drive_dialog):
            self.window._on_export_settings()

        done = self._pump_until(
            lambda: (not self.window.runner.is_running)
            and (self.window._export_rounds.latest(str(self.project)) is not None),
            timeout=30.0,
        )
        self.assertTrue(done, "桌面端后台导出应完成并记录成果轮次")
        # 后台完成后主窗口应已清理临时模板 staging 目录
        self.assertEqual(getattr(self.window, "_export_template_staging_dirs", []), [])

        view = self.window._export_rounds.latest(str(self.project))
        self.assertIn("从 Word 生成", view.template_label)
        docx_item = next(f for f in view.formats if f.format == FORMAT_DOCX)
        self.assertTrue(Path(docx_item.path).is_file())
        with zipfile.ZipFile(docx_item.path, "r") as z:
            text = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertIn("项目方案说明书", text)
        self.assertIn("桌面端未保存编辑内容", text)
        self.assertNotIn("父章节前言正文", text)

        # 验证从成果视图重建新轮请求时完整保留模板与范围
        round_req = self.window._round_request(view)
        self.assertIsNotNone(round_req.template_selection)
        self.assertEqual(round_req.template_selection.kind, TEMPLATE_KIND_GENERATED)
        self.assertEqual(round_req.scope.chapters, ["1 功能/1.1 登录.md"])



    def test_two_column_workspace_segmented_controls_and_narrow_responsive(self):
        from doc_tool.domain.paths import ProjectPaths

        rich_src = _write_rich_word_docx(self.work / "ui-plan-a.docx")
        manifest = ProjectManifest.load(self.project)
        content_dir = ProjectPaths(self.project).resolve(manifest.relative_content_root())
        selectable = [rel for rel, _ in discover_export_chapters(content_dir, manifest=manifest)]

        dlg = ExportSettingsDialog(
            project_root=str(self.project),
            destination=str(self.work / "plan-a-out"),
            chapters=selectable,
            selectable_chapters=selectable,
            current_chapter="1 功能/1.1 登录.md",
            unsaved_count=1,
            project_template_path=str(self.project / "template" / "template.docx"),
            project_template_name="template.docx",
            project_heading_styles=dict(manifest.headingStyles),
            project_body_style=manifest.bodyStyle,
            document_no="DEMO-001",
            document_name="方案A布局测试",
            document_version="1.0",
            document_type="general",
            document_properties={
                "custom:阶段": {
                    "label": "阶段",
                    "value": "试产",
                    "type": "lpwstr",
                    "editable": True,
                }
            },
        )
        try:
            self.addCleanup(lambda: apply_theme(self._app, dark=False))
            self.assertEqual(dlg.layout().contentsMargins().left(), 12)
            splitter = dlg.findChild(QSplitter, "exportSettingsSplitter")
            self.assertIsNotNone(splitter)
            self.assertEqual(splitter.count(), 2)
            self.assertFalse(dlg._scope_overview_panel.isHidden())
            self.assertEqual(dlg._scope_overview_list.count(), len(selectable))

            # 分段按钮与隐藏 ComboBox 双向同步（模板模式 + 范围模式）
            dlg._template_mode_buttons[TEMPLATE_KIND_GENERATED].click()
            self._app.processEvents()
            self.assertEqual(dlg.template_kind(), TEMPLATE_KIND_GENERATED)
            self.assertFalse(dlg._word_preview_panel.isHidden())

            dlg.start_preview_source(rich_src)
            ok = self._pump_until(
                lambda: dlg._word_plan is not None and not dlg._template_runner.is_running
            )
            self.assertTrue(ok)
            self.assertEqual(dlg._generate_template_btn.property("btnRole"), "primary")
            preview_lines = [
                dlg._boundary_list.item(i).text() for i in range(dlg._boundary_list.count())
            ]
            self.assertTrue(any(line.startswith("✓ 保留") for line in preview_lines))
            self.assertTrue(any(line.startswith("▸ 清除起点") for line in preview_lines))
            self.assertTrue(any(line.startswith("✕ 清除") for line in preview_lines))

            dlg.start_generate_template()
            ok2 = self._pump_until(
                lambda: dlg._active_template is not None
                and dlg._active_template.kind == TEMPLATE_KIND_GENERATED
                and not dlg._template_runner.is_running
            )
            self.assertTrue(ok2)
            self.assertEqual(dlg._generate_template_btn.property("btnRole"), "secondary")
            self.assertEqual(dlg._template_current_label.property("pillTone"), "success")

            dlg._scope_mode_buttons[SCOPE_CURRENT_CHAPTER].click()
            self._app.processEvents()
            self.assertEqual(dlg.scope_kind(), SCOPE_CURRENT_CHAPTER)
            self.assertEqual(dlg._scope_count_pill.text(), "当前章节")
            self.assertEqual(dlg._scope_overview_list.count(), 1)

            dlg._scope_mode_buttons[SCOPE_CHAPTERS].click()
            self._app.processEvents()
            self.assertEqual(dlg.scope_kind(), SCOPE_CHAPTERS)
            self.assertTrue(dlg._scope_overview_panel.isHidden())
            self.assertEqual(dlg._chapter_hint.property("statusTone"), "warning")

            # 勾选 2 项后测试「仅看已选」与「清空」
            dlg._chapter_list.item(0).setCheckState(Qt.CheckState.Checked)
            dlg._chapter_list.item(2).setCheckState(Qt.CheckState.Checked)
            self._app.processEvents()
            self.assertEqual(dlg._chapter_hint.property("statusTone"), "neutral")
            self.assertEqual(
                dlg._scope_count_pill.text(),
                "已选 2 / {0} 章".format(len(selectable)),
            )

            dlg._only_checked_btn.click()
            self._app.processEvents()
            visible_rows = [
                r for r in range(dlg._chapter_list.count())
                if not dlg._chapter_list.item(r).isHidden()
            ]
            self.assertEqual(len(visible_rows), 2)

            dlg._only_checked_btn.click()
            dlg._clear_chapters_btn.click()
            self._app.processEvents()
            self.assertEqual(dlg.selected_chapters(), [])
            self.assertEqual(dlg._chapter_hint.property("statusTone"), "warning")

            # apply_request 编程式回填也必须同步分段按钮
            dlg.apply_request(
                ExportRequest(
                    project_root=str(self.project),
                    formats=[FORMAT_DOCX],
                    scope=ExportScope(kind=SCOPE_PROJECT),
                    template_selection=TemplateSelection(kind=TEMPLATE_KIND_PROJECT),
                )
            )
            self._app.processEvents()
            self.assertTrue(dlg._template_mode_buttons[TEMPLATE_KIND_PROJECT].isChecked())
            self.assertTrue(dlg._scope_mode_buttons[SCOPE_PROJECT].isChecked())

            # 宽/窄窗口与浅/深色主题下展开高级区检查：无横向溢出、文字不裁切
            dlg._advanced_box.setChecked(True)
            dlg._template_mode_buttons[TEMPLATE_KIND_GENERATED].click()
            dlg._scope_mode_buttons[SCOPE_CHAPTERS].click()
            left_scroll = dlg.findChild(QScrollArea, "exportLeftScrollArea")
            self.assertIsNotNone(left_scroll)
            for dark in (False, True):
                apply_theme(self._app, dark=dark)
                for width, height in ((960, 680), (620, 520)):
                    dlg.resize(width, height)
                    dlg.show()
                    self._app.processEvents()
                    self.assertEqual(left_scroll.horizontalScrollBar().maximum(), 0)
                    for btn in list(dlg._template_mode_buttons.values()) + list(dlg._scope_mode_buttons.values()):
                        self.assertGreaterEqual(btn.width(), btn.fontMetrics().horizontalAdvance(btn.text()) + 8)
        finally:
            cleanup_template_staging_dir(dlg.take_staging_dir())
            dlg.close()
            dlg.deleteLater()


class RealWordComTemplateVerificationTests(unittest.TestCase):
    """可选真实 Microsoft Word COM 端到端验证（无 Word 时明确跳过并报告）。"""

    @classmethod
    def _word_ok(cls) -> bool:
        try:
            from doc_tool.application.word_check import check_word_available

            rep = check_word_available(dispatch_check=True)
            return bool(rep.available and not rep.wps_replacing_word)
        except Exception:
            return False

    def setUp(self):
        self.work = fixtures.scratch_dir("tpl-realword")
        self.addCleanup(lambda: fixtures.cleanup(self.work))
        self.staging = create_template_staging_dir(self.work / "staging")

    def test_real_word_refresh_and_pdf_with_derived_template(self):
        if not self._word_ok():
            self.skipTest("本机 Microsoft Word COM 不可用，跳过真实 Word 刷新/PDF 验收")
        project = _build_general_project_with_indexes(self.work / "proj")
        rich_src = _write_rich_word_docx(self.work / "realword-src.docx")
        plan = inspect_word_template_source(rich_src)
        derived = generate_derived_template(plan, staging_dir=self.staging)
        req = ExportRequest(
            project_root=str(project),
            formats=[FORMAT_DOCX, FORMAT_PDF],
            scope=ExportScope(kind=SCOPE_CHAPTERS, chapters=["1 功能/1.1 登录.md"]),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "real-out"),
            refresh=True,
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_GENERATED,
                template_path=derived.template_path,
                template_sha256=derived.template_sha256,
                source_docx=derived.source_docx,
                source_sha256=derived.source_sha256,
                heading_styles=derived.template_styles.heading_styles,
                body_style=derived.template_styles.body_style,
            ),
        )
        rep = run_project_export(req, skip_word_refresh=False, word_available=True)
        docx_res = rep.result_for(FORMAT_DOCX)
        pdf_res = rep.result_for(FORMAT_PDF)
        self.assertTrue(docx_res.usable, docx_res.message)
        self.assertTrue(Path(docx_res.path).is_file())
        self.assertTrue(pdf_res.usable, pdf_res.message)
        self.assertTrue(Path(pdf_res.path).is_file())

    def test_real_word_refresh_clean_template_populates_toc_with_zero_warnings(self):
        if not self._word_ok():
            self.skipTest("本机 Microsoft Word COM 不可用，跳过真实 Word 清单零告警验收")
        import validate_docx as vd

        # 基于标准 Word 项目底模生成含旧正文与旧目录缓存的源 .docx
        project = _build_general_project_with_indexes(self.work / "proj-clean")
        proj_tpl = project / "template" / "template.docx"
        word_src = self.work / "clean-word-source.docx"
        with zipfile.ZipFile(str(proj_tpl), "r") as zin, zipfile.ZipFile(str(word_src), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    root = etree.fromstring(data)
                    body = root.find(W + "body")
                    sect = body.find(W + "sectPr")
                    insert_at = list(body).index(sect) if sect is not None else len(list(body))
                    # 若源底模暂无 TOC 域，则注入标准 TOC 复杂域与旧正文标题
                    toc_p = etree.fromstring(
                        '<w:p xmlns:w="{w}">'
                        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                        '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u </w:instrText></w:r>'
                        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                        '<w:r><w:t>1 旧目录缓存项</w:t></w:r>'
                        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                        '</w:p>'.format(w=W_NS)
                    )
                    old_h1 = etree.fromstring(
                        '<w:p xmlns:w="{w}"><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
                        '<w:r><w:t>1 源文档旧正文章节</w:t></w:r></w:p>'.format(w=W_NS)
                    )
                    old_body = etree.fromstring(
                        '<w:p xmlns:w="{w}"><w:r><w:t>应当被清除的旧正文文字</w:t></w:r></w:p>'.format(w=W_NS)
                    )
                    for offset, node in enumerate((toc_p, old_h1, old_body)):
                        body.insert(insert_at + offset, node)
                    data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                zout.writestr(item, data)

        plan = inspect_word_template_source(word_src)
        derived = generate_derived_template(plan, staging_dir=self.staging)
        with zipfile.ZipFile(derived.template_path, "r") as z:
            tpl_txt = "".join(etree.fromstring(z.read("word/document.xml")).itertext())
        self.assertNotIn("应当被清除的旧正文文字", tpl_txt)
        self.assertNotIn("1 旧目录缓存项", tpl_txt)

        req = ExportRequest(
            project_root=str(project),
            formats=[FORMAT_DOCX],
            scope=ExportScope(kind=SCOPE_CHAPTERS, chapters=["1 功能/1.1 登录.md", "2 架构/2.1 接口.md"]),
            source_mode=SOURCE_MODE_SAVED,
            destination=str(self.work / "clean-real-out"),
            refresh=True,
            template_selection=TemplateSelection(
                kind=TEMPLATE_KIND_GENERATED,
                template_path=derived.template_path,
                template_sha256=derived.template_sha256,
                source_docx=derived.source_docx,
                source_sha256=derived.source_sha256,
                heading_styles=derived.template_styles.heading_styles,
                body_style=derived.template_styles.body_style,
            ),
        )
        rep = run_project_export(req, skip_word_refresh=False, word_available=True)
        docx_res = rep.result_for(FORMAT_DOCX)
        self.assertTrue(docx_res.usable, docx_res.message)
        out_pkg = vd.DocxPackage(Path(docx_res.path))
        toc_cached = out_pkg.toc_cached_paragraphs()
        self.assertTrue(any("登录" in item for item in toc_cached), f"Word 刷新后应生成新目录缓存: {toc_cached}")
        self.assertFalse(any("旧目录缓存项" in item for item in toc_cached))

        val_reports = sorted(Path(rep.snapshotWorkDir).glob("logs/*-validation.md"))
        self.assertTrue(val_reports, "应生成 Word 刷新后校验报告")
        report_md = val_reports[-1].read_text(encoding="utf-8")
        self.assertIn("WARN: 0", report_md, report_md)
        self.assertIn("FAIL: 0", report_md, report_md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
