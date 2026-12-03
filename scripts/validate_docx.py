# -*- coding: utf-8 -*-
"""Strict validator for generated company DOCX files.

Daily validation compares the generated Word against the current directory
tree/Markdown/resources.  ``--baseline`` additionally compares the generated
business body with the immutable migration source Word; it is intended for
migration acceptance, not future intentional content revisions.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import os
import posixpath
import re
import sys
import zipfile
from collections import Counter
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from lxml import etree

from docx_common import (
    resolve_image_resource,
    remap_parsed_document_locations,
    is_baseline_error_blocking,
    AutomationError,
    OOXMLSecurityError,
    _is_event_text_equivalent,
    _is_matrix_equivalent,
    _strip_manual_prefix,
    discover_document_types,
    iter_chapter_entries,
    load_config,
    cleanup_element_bookmarks,
    neutralize_dangling_hyperlinks,
    neutralize_hyperlink_fields,
    normalize_business_text,
    parse_image_reference,
    parse_markdown_table,
    parse_xml_safe,
    read_docx_package,
    resolve_resource,
    validate_content_tree,
)
from doc_tool.domain.ooxml import heading_style_candidates  # noqa: E402
from doc_tool.domain.blocks import (  # noqa: E402
    KIND_CODE,
    KIND_COMPLEX_TABLE,
    KIND_EMPTY_PARAGRAPH,
    KIND_FOOTNOTE_DEF,
    KIND_HEADING,
    KIND_IMAGE,
    KIND_LIST_ITEM,
    KIND_PAGEBREAK,
    KIND_SECTION,
    KIND_TABLE,
    parse_blocks,
)
from doc_tool.kernel_shared.code_marker import (  # noqa: E402
    code_container_lines,
    is_code_container,
)


W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
#: 横向页面方向值（与生成侧 docx_blocks 一致）。
ORIENT_LANDSCAPE = "landscape"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
RP_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

IMAGE_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


def qn(tag: str) -> str:
    return W_NS + tag


def owner_part_for_rels(rels_name: str) -> str:
    if rels_name == "_rels/.rels":
        return ""
    directory, filename = posixpath.split(rels_name)
    if not directory.endswith("/_rels") or not filename.endswith(".rels"):
        return ""
    return posixpath.join(directory[: -len("/_rels")], filename[:-5])


def resolve_relationship_target(owner_part: str, target: str) -> str:
    if target.startswith("/"):
        return posixpath.normpath(target).lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(owner_part), target)).lstrip("/")


def paragraph_text(paragraph) -> str:
    """段落可见文本：跳过域指令，保留域缓存值（Word 刷新前的可读结果）。

    模拟 Word 的域状态机：``begin`` 进入指令区，``separate`` 或指令后的
    第一个 ``w:t``（Word 常把缓存值写在 begin 运行的嵌套运行里）切到
    结果区，``end`` 结束当前域。只有结果区的文本是可见文本。
    """
    parts: List[str] = []
    in_instruction = False
    saw_instruction = False
    for node in paragraph.iter():
        if node.tag == qn("fldChar"):
            kind = node.get(qn("fldCharType"))
            if kind == "begin":
                in_instruction = True
                saw_instruction = False
            elif kind == "separate":
                in_instruction = False
            elif kind == "end":
                in_instruction = False
                saw_instruction = False
            continue
        if node.tag == qn("instrText"):
            saw_instruction = True
            continue
        if node.tag == qn("t"):
            if in_instruction:
                if saw_instruction:
                    # 指令已结束，这是域缓存结果（可见）。
                    in_instruction = False
                    saw_instruction = False
                else:
                    continue
            parts.append(node.text or "")
        elif node.tag in (qn("br"), qn("cr")):
            if not in_instruction:
                parts.append("\n")
        elif node.tag == qn("tab"):
            if not in_instruction:
                parts.append("\t")
    return "".join(parts).strip()


def table_matrix(table) -> Tuple[Tuple[str, ...], ...]:
    rows: List[Tuple[str, ...]] = []
    for row in table.findall(qn("tr")):
        cells = []
        for cell in row.findall(qn("tc")):
            cells.append(" ".join(paragraph_text(p) for p in cell.findall(qn("p"))).strip())
        rows.append(tuple(cells))
    return tuple(rows)


def canonical_xml(element) -> bytes:
    node = copy.deepcopy(element)
    for item in node.iter():
        for attribute in list(item.attrib):
            if etree.QName(attribute).localname.startswith("rsid"):
                del item.attrib[attribute]
    return etree.tostring(node, method="c14n", exclusive=True, with_comments=True)


def normalize_matrix(matrix: Tuple[Tuple[str, ...], ...]) -> Tuple[Tuple[str, ...], ...]:
    return tuple(tuple(normalize_business_text(cell) for cell in row) for row in matrix)


@dataclass
class Event:
    kind: str
    value: object
    source: str
    xml: Optional[bytes] = None


def _map_package_error(exc: OOXMLSecurityError) -> AutomationError:
    """将统一安全入口的中性解析异常映射为校验侧错误，保留既有消息语义。

    CRC 失败报告损坏条目名，非 ZIP 报告底层异常文本，其余（上限/加密/
    缺失核心部件/扩展名）直接透出中性消息。
    """
    if exc.reason == "crc":
        return AutomationError("DOCX ZIP CRC 失败: {0}".format(exc.part_name))
    if exc.reason == "zip":
        return AutomationError("DOCX 不是有效 ZIP: {0}".format(exc.cause or exc))
    return AutomationError(str(exc))


class DocxPackage:
    def __init__(self, path: str, heading_styles: Optional[Dict[int, str]] = None):
        self.path = os.path.abspath(path)
        if not os.path.isfile(self.path):
            raise AutomationError("DOCX 不存在: {0}".format(self.path))
        try:
            package = read_docx_package(self.path)
        except OOXMLSecurityError as exc:
            raise _map_package_error(exc)
        try:
            self.items = package.read_all()
        except OOXMLSecurityError as exc:
            raise _map_package_error(exc)
        finally:
            package.close()
        self.xml_roots: Dict[str, object] = {}
        for name, data in self.items.items():
            if name.endswith(".xml") or name.endswith(".rels"):
                try:
                    self.xml_roots[name] = parse_xml_safe(data, name)
                except OOXMLSecurityError as exc:
                    raise AutomationError("XML 无法解析 {0}: {1}".format(name, exc))
        required = (
            "[Content_Types].xml",
            "word/document.xml",
            "word/settings.xml",
            "word/styles.xml",
            "word/_rels/document.xml.rels",
        )
        missing = [name for name in required if name not in self.items]
        if missing:
            raise AutomationError("DOCX 缺少必需部件: {0}".format(", ".join(missing)))
        self.document = self.xml_roots["word/document.xml"]
        self.styles = self.xml_roots["word/styles.xml"]
        self.settings = self.xml_roots["word/settings.xml"]
        self.relationships = self.xml_roots["word/_rels/document.xml.rels"]
        # 未刷新文档可按清单 ID 补充名称启发式。Word 刷新后 ID 可能被
        # 重新分配给其他样式，调用方须通过模板名称重新映射，不能叠加旧 ID。
        self.heading_styles = self._heading_style_map()
        self.heading_style_names: Dict[str, int] = self._heading_style_name_map()
        #: 项目配置的正文样式（不参与标题识别）。
        self.body_style_id = ""
        if heading_styles:
            for level in sorted(heading_styles.keys(), key=lambda k: int(k), reverse=True):
                style_id = heading_styles[level]
                self.heading_styles[str(style_id)] = int(level)
        self.relationship_map = {relationship.get("Id"): relationship for relationship in self.relationships}

    def _heading_style_map(self) -> Dict[str, int]:
        """名称启发式 styleId -> 级别（1~6）识别映射（保留同级全部候选）。"""
        return {
            candidate.style_id: candidate.level
            for candidate in heading_style_candidates(self.styles)
        }
    def _style_name(self, style_id: str) -> str:
        """返回 ``styleId`` 对应的样式名称（未知返回空串）。"""
        if not style_id:
            return ""
        for style in self.styles.findall(qn("style")):
            if (style.get(qn("styleId")) or "") != style_id:
                continue
            name = style.find(qn("name"))
            return (name.get(qn("val")) or "").strip() if name is not None else ""
        return ""

    def remap_template_styles(self, template, heading_styles, body_style_id: str) -> None:
        """Resolve configured template styles by name after Word renumbers IDs."""
        by_name: Dict[str, List[str]] = {}
        for style in self.styles.findall(qn("style")):
            if style.get(qn("type")) != "paragraph":
                continue
            name = style.find(qn("name"))
            style_id = style.get(qn("styleId")) or ""
            if name is not None and style_id:
                by_name.setdefault((name.get(qn("val")) or "").strip().casefold(), []).append(style_id)

        def mapped_ids(template_id):
            name = template._style_name(str(template_id)).casefold()
            return by_name.get(name, []) if name else []

        # Rebuild rather than overlay: old IDs can now identify unrelated styles.
        self.heading_styles = self._heading_style_map()
        for level in sorted(heading_styles.keys(), key=lambda k: int(k), reverse=True):
            template_id = heading_styles[level]
            for style_id in mapped_ids(template_id):
                self.heading_styles[style_id] = int(level)
        body_ids = mapped_ids(body_style_id)
        self.body_style_id = body_ids[0] if len(body_ids) == 1 else ""
        self.heading_style_names = self._heading_style_name_map()

    def _heading_style_name_map(self) -> Dict[str, int]:
        """样式**名称** -> 级别映射。

        Word 刷新后会重新分配 ``styleId``（实测：段落引用从 ``3`` 变为 ``a6``），
        但样式**名称**保持不变。因此当 ID 查不到级别时，回退到名称匹配，
        避免把带编号的标题误判为列表项。
        """
        result: Dict[str, int] = {}
        for style in self.styles.findall(qn("style")):
            name = style.find(qn("name"))
            if name is None:
                continue
            value = (name.get(qn("val")) or "").strip()
            if not value:
                continue
            level = self.heading_styles.get(style.get(qn("styleId")) or "")
            if level:
                result[value.casefold()] = level
        return result

    def paragraph_level(self, paragraph) -> Optional[int]:
        properties = paragraph.find(qn("pPr"))
        style = properties.find(qn("pStyle")) if properties is not None else None
        st = style.get(qn("val")) if style is not None else ""
        # 正文样式不能被名称启发式误认为标题：部分模板（如设计模板）
        # 的正文样式名恰好命中 Heading 命名规则，让正文段落被当成 H2，
        # 从而与预期事件对不上。
        if st and st == self.body_style_id:
            return None
        lvl = self.heading_styles.get(st) if st else None
        if lvl is None and st:
            from doc_tool.domain.ooxml import infer_heading_level_from_style_id
            lvl = infer_heading_level_from_style_id(st)
        if lvl is None and st:
            # Word 刷新后可能重新分配 styleId：回退到样式名称匹配。
            lvl = self.heading_style_names.get(self._style_name(st).casefold())
        if lvl is None and properties is not None:
            otl = properties.find(qn("outlineLvl"))
            if otl is not None:
                try:
                    val = int(otl.get(qn("val"), "-1"))
                    if 0 <= val <= 5:
                        lvl = val + 1
                except (ValueError, TypeError):
                    pass
        return lvl

    def image_hashes(self, element) -> Tuple[str, ...]:
        hashes: List[str] = []
        for blip in element.iter(A_NS + "blip"):
            rid = blip.get(R_NS + "embed") or blip.get(R_NS + "link")
            relationship = self.relationship_map.get(rid)
            if relationship is None:
                hashes.append("MISSING_REL:" + str(rid))
                continue
            target = resolve_relationship_target("word/document.xml", relationship.get("Target", ""))
            data = self.items.get(target)
            hashes.append(hashlib.sha256(data).hexdigest() if data is not None else "MISSING_PART:" + target)
        for node in element.iter():
            if etree.QName(node).localname == "imagedata":
                rid = node.get(R_NS + "id")
                if rid:
                    relationship = self.relationship_map.get(rid)
                    if relationship is None:
                        hashes.append("MISSING_REL:" + str(rid))
                        continue
                    target = resolve_relationship_target("word/document.xml", relationship.get("Target", ""))
                    data = self.items.get(target)
                    hashes.append(hashlib.sha256(data).hexdigest() if data is not None else "MISSING_PART:" + target)
        return tuple(hashes)

    def body_events(self, allow_missing_headings: bool = False) -> List[Event]:
        body = self.document.find(qn("body"))
        if body is None:
            raise AutomationError("word/document.xml 缺少 w:body")
        events: List[Event] = []
        def _is_effective_heading(el, target_lvl=None):
            if etree.QName(el).localname != "p":
                return False
            lvl = self.paragraph_level(el)
            if lvl is None:
                return False
            if target_lvl is not None and lvl != target_lvl:
                return False
            norm_txt = normalize_business_text(paragraph_text(el))
            return bool(norm_txt) or bool(self.image_hashes(el))

        has_h1 = any(_is_effective_heading(el, target_lvl=1) for el in body)
        has_any_heading = any(_is_effective_heading(el) for el in body)
        if not has_any_heading:
            started = True
        else:
            started = False
        offset = 0
        if allow_missing_headings and not has_h1 and has_any_heading:
            for el in body:
                if _is_effective_heading(el):
                    lvl = self.paragraph_level(el)
                    if lvl and lvl > 1:
                        offset = lvl - 1
                    break
        for index, element in enumerate(body):
            local_name = etree.QName(element).localname
            if local_name == "p":
                level = self.paragraph_level(element)
                text = paragraph_text(element)
                if not started:
                    norm_text = normalize_business_text(text)
                    has_content = bool(norm_text) or bool(self.image_hashes(element))
                    if (level == 1 or (allow_missing_headings and level is not None)) and has_content:
                        started = True
                if not started:
                    continue
                image_hashes = self.image_hashes(element)
                hyperlinks = tuple(
                    node.get(qn("anchor")) or node.get(R_NS + "id") or ""
                    for node in element.iter(qn("hyperlink"))
                )
                num_pr = element.find(".//" + qn("numPr"))
                footnotes = tuple(
                    node.get(qn("id")) or "" for node in element.iter(qn("footnoteReference"))
                )
                norm_text = normalize_business_text(text)
                if level:
                    eff_lvl = max(1, level - offset) if offset else level
                    if norm_text:
                        events.append(Event("H", (eff_lvl, norm_text), "body[{0}]".format(index)))
                elif num_pr is not None:
                    if norm_text:
                        ilvl = num_pr.find(qn("ilvl"))
                        num_id = num_pr.find(qn("numId"))
                        events.append(
                            Event(
                                "L",
                                (
                                    norm_text,
                                    ilvl.get(qn("val")) if ilvl is not None else "0",
                                    num_id.get(qn("val")) if num_id is not None else "",
                                ),
                                "body[{0}]".format(index),
                            )
                        )
                elif hyperlinks or footnotes:
                    if norm_text:
                        events.append(
                            Event(
                                "X",
                                norm_text,
                                "body[{0}]".format(index),
                            )
                        )
                elif norm_text:
                    events.append(Event("P", norm_text, "body[{0}]".format(index)))

                if image_hashes:
                    events.append(Event("I", image_hashes, "body[{0}]".format(index)))
            elif local_name == "tbl" and started:
                if is_code_container(element):
                    # 代码容器在事件层等价于表格，但比较内容必须是代码文本，
                    # 不能与用户表格矩阵混用（否则代码示例会被误判为表格差异）。
                    lines = code_container_lines(element) or [""]
                    events.append(
                        Event(
                            "T",
                            normalize_matrix((("\n".join(lines),),)),
                            "body[{0}]".format(index),
                        )
                    )
                    continue
                events.append(
                    Event(
                        "T",
                        normalize_matrix(table_matrix(element)),
                        "body[{0}]".format(index),
                        canonical_xml(element),
                    )
                )
        return events

    def expression_errors(self) -> List[str]:
        """校验书签唯一性、内部链接、列表实例与脚注目标。"""
        errors: List[str] = []
        names = [node.get(qn("name")) for node in self.document.iter(qn("bookmarkStart"))]
        duplicates = [name for name, count in Counter(names).items() if name and count > 1]
        for name in sorted(duplicates):
            errors.append("书签名称重复：{0}".format(name))
        available = set(names)
        for node in self.document.iter(qn("hyperlink")):
            anchor = node.get(qn("anchor"))
            rid = node.get(R_NS + "id")
            if anchor and not rid and anchor not in available:
                errors.append("超链接书签目标不存在：{0}".format(anchor))
            if rid and rid not in self.relationship_map:
                errors.append("超链接 relationship 不存在：{0}".format(rid))
        numbering = self.xml_roots.get("word/numbering.xml")
        num_ids = {
            node.get(qn("numId")) for node in numbering.findall(qn("num"))
        } if numbering is not None else set()
        for node in self.document.iter(qn("numId")):
            value = node.get(qn("val"))
            if value and value != "0" and value not in num_ids:
                errors.append("列表 numId 不存在：{0}".format(value))
        footnotes = self.xml_roots.get("word/footnotes.xml")
        defined = {
            node.get(qn("id")) for node in footnotes.findall(qn("footnote"))
        } if footnotes is not None else set()
        for node in self.document.iter(qn("footnoteReference")):
            value = node.get(qn("id"))
            if value not in defined:
                errors.append("脚注目标不存在：{0}".format(value))
        return errors

    def relationship_errors(self) -> List[str]:
        errors: List[str] = []
        for rels_name, relationship_root in self.xml_roots.items():
            if not rels_name.endswith(".rels"):
                continue
            owner = owner_part_for_rels(rels_name)
            owner_root = self.xml_roots.get(owner)
            referenced_ids = set()
            if owner_root is not None:
                for node in owner_root.iter():
                    for attribute, value in node.attrib.items():
                        if attribute.startswith(R_NS):
                            referenced_ids.add(value)
            relationship_ids = {relationship.get("Id") for relationship in relationship_root}
            for rid in sorted(referenced_ids - relationship_ids):
                errors.append("{0} 引用了不存在的 relationship: {1}".format(owner, rid))
            for relationship in relationship_root:
                if relationship.get("TargetMode") == "External":
                    continue
                target = resolve_relationship_target(owner, relationship.get("Target", ""))
                if target not in self.items:
                    errors.append("{0}:{1} 的 Target 不存在: {2}".format(rels_name, relationship.get("Id"), target))
                if relationship.get("Type") == IMAGE_REL_TYPE and owner_root is not None:
                    if relationship.get("Id") not in referenced_ids:
                        errors.append("孤立图片 relationship: {0}:{1}".format(rels_name, relationship.get("Id")))
        return errors

    def media_metrics(self) -> Tuple[int, int, int]:
        media = [name for name in self.items if name.startswith("word/media/")]
        hashes = [hashlib.sha256(self.items[name]).hexdigest() for name in media]
        duplicate_files = len(hashes) - len(set(hashes))
        duplicate_bytes = 0
        seen = set()
        for name, digest in zip(media, hashes):
            if digest in seen:
                duplicate_bytes += len(self.items[name])
            else:
                seen.add(digest)
        return len(media), duplicate_files, duplicate_bytes

    def section_signatures(self) -> List[bytes]:
        return [canonical_xml(node) for node in self.document.iter(qn("sectPr"))]

    def toc_cached_paragraphs(self) -> List[str]:
        for sdt in self.document.iter(qn("sdt")):
            instruction = "".join(node.text or "" for node in sdt.iter(qn("instrText")))
            if "TOC" not in instruction.upper():
                continue
            result = []
            for paragraph in sdt.iter(qn("p")):
                paragraph_instruction = "".join(node.text or "" for node in paragraph.iter(qn("instrText")))
                if "PAGEREF" in paragraph_instruction.upper():
                    result.append(paragraph_text(paragraph))
            return result
        # Some company templates store the TOC as a plain complex field rather
        # than a content control (w:sdt).  Its cached entry paragraphs still
        # contain PAGEREF fields and are equally verifiable.
        result = []
        for paragraph in self.document.iter(qn("p")):
            instruction = "".join(node.text or "" for node in paragraph.iter(qn("instrText")))
            if "PAGEREF" in instruction.upper():
                result.append(paragraph_text(paragraph))
        return result


def _expected_table_xml(path: str, available_bookmarks: Optional[Iterable[str]] = None):
    try:
        with open(path, "rb") as xml_file:
            root = parse_xml_safe(xml_file.read(), os.path.basename(path))
    except (OOXMLSecurityError, OSError) as exc:
        raise AutomationError("复杂表格 XML 无法解析 {0}: {1}".format(path, exc))
    if root.tag != qn("tbl"):
        raise AutomationError("复杂表格 XML 根节点不是 w:tbl: {0}".format(path))
    # 与 build_docx._render_complex_table_block 对复杂表格应用同一变换，
    # 先清洗内部临时书签，再解除悬空超链接，保证「复杂表格 OOXML 一致」在刷新前严格比对中不误报。
    cleanup_element_bookmarks(root)
    neutralize_hyperlink_fields(root)
    neutralize_dangling_hyperlinks(root, available_bookmarks=available_bookmarks)
    return root


def effective_heading_level(level: int, heading_styles: Optional[Dict]) -> int:
    """将 Markdown/目录原始标题级别映射到输出 DOCX 实际可识别的标题级别。

    当模板缺失深层标题样式、由 ``headingStyles`` 共享浅层 ``styleId``（如
    H5/H6 共用 ``styleId="7"``）或触发 ``make_heading`` 回退时，构建侧只写出
    共享的 ``pStyle``；``DocxPackage`` 按浅层优先识别其级别（与 Word 刷新后
    样式语义一致）。预期事件侧使用同一映射，避免误报「层级不一致」。
    """
    lvl = int(level)
    if not heading_styles:
        return lvl
    normalized: Dict[int, str] = {}
    for raw_lvl, raw_sid in heading_styles.items():
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        try:
            normalized[int(raw_lvl)] = sid
        except (TypeError, ValueError):
            continue
    if not normalized:
        return lvl
    style_id = normalized.get(lvl)
    if not style_id:
        shallower = [k for k in normalized if k <= lvl]
        if shallower:
            style_id = normalized[max(shallower)]
        else:
            style_id = normalized[min(normalized)]
    canonical: Dict[str, int] = {}
    for k in sorted(normalized.keys(), reverse=True):
        canonical[normalized[k]] = k
    return canonical.get(style_id, lvl)


def _expected_text(value: str, registry) -> str:
    """预期可见文本：与构建侧共享同一份交叉引用解析（编号/占位一致）。"""
    from doc_tool.domain.captions import resolve_inline_references

    return markdown_visible_text(resolve_inline_references(value, registry))


def expected_markdown_events(
    path: str, config: Dict, available_bookmarks: Optional[Iterable[str]] = None
) -> List[Event]:
    """从 Markdown 推导预期事件序列。

    使用 ``doc_tool.domain.blocks`` 的共享块解析（与构建内核同源），
    因此代码块、题注、横向节与分页在预期侧与实际侧语义一致。
    """
    document = _parse_blocks_for_validation(path)
    return expected_events_for_document(
        document, config, registry=None, available_bookmarks=available_bookmarks
    )


def _parse_blocks_for_validation(path: str):
    try:
        with open(path, encoding="utf-8-sig") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as exc:
        raise AutomationError("Markdown 无法读取 {0}: {1}".format(path, exc))
    return parse_blocks(text, path)


def _document_for_expectation(path: str, config: Dict, depth: Optional[int] = None):
    """预期事件用的文档实体。

    V2.7：构建时可能先把 Mermaid 围栏换成图片引用（预处理），
    此时必须按「实际装配的内容」推导预期事件，否则把图当成代码块。
    """
    from doc_tool.domain.merge_policy import (
        resolve_merge_policy,
        shift_inline_headings_for_depth,
    )

    policy = resolve_merge_policy(config)
    overrides = config.get("preparedTexts") or {}
    prepared_text = overrides.get(os.path.abspath(path))
    if prepared_text is None and overrides:
        try:
            norm_target = os.path.normcase(os.path.abspath(path))
            for k, v in overrides.items():
                if os.path.normcase(os.path.abspath(k)) == norm_target:
                    prepared_text = v
                    break
        except Exception:
            pass
    if prepared_text is None:
        try:
            with open(path, encoding="utf-8-sig") as handle:
                prepared_text = handle.read()
        except (OSError, UnicodeError) as exc:
            raise AutomationError("Markdown 无法读取 {0}: {1}".format(path, exc))
    if prepared_text.startswith("\ufeff"):
        prepared_text = prepared_text.lstrip("\ufeff")
    if depth is not None and policy.auto_shift_inline_headings:
        prepared_text, _ = shift_inline_headings_for_depth(
            prepared_text, depth, enabled=True
        )
    return parse_blocks(prepared_text, path)


def expected_events_for_document(
    document,
    config: Dict,
    registry=None,
    available_bookmarks: Optional[Iterable[str]] = None,
) -> List[Event]:
    """把共享块解析结果转成预期事件序列。"""
    path = document.path
    events: List[Event] = []
    for block in document.blocks:
        source = "{0}:{1}".format(path, block.location.start_line)
        if block.kind == KIND_COMPLEX_TABLE:
            if not block.filename:
                raise AutomationError("{0} 复杂表格标记缺少 XML 文件名".format(source))
            table_path = resolve_resource(config["paths"]["table_root"], block.filename, "复杂表格")
            element = _expected_table_xml(table_path, available_bookmarks=available_bookmarks)
            if getattr(block, "proxy_rows", None):
                from doc_tool.domain.smart_features import apply_complex_table_proxy_edits

                try:
                    apply_complex_table_proxy_edits(element, block.proxy_rows)
                except ValueError:
                    events.append(
                        Event(
                            "T",
                            tuple(
                                tuple(_expected_text(cell, registry) for cell in row)
                                for row in block.proxy_rows
                            ),
                            source,
                        )
                    )
                    caption_event = _expected_caption_event(block, registry, source)
                    if caption_event is not None:
                        events.append(caption_event)
                    continue
            events.append(Event("C", normalize_matrix(table_matrix(element)), source, canonical_xml(element)))
            caption_event = _expected_caption_event(block, registry, source)
            if caption_event is not None:
                events.append(caption_event)
            continue
        if block.kind == KIND_IMAGE:
            # 统一按来源解析图片：生成图走生成映射，普通资产走捕获资源根
            default_asset_root = (config.get("paths") or {}).get("asset_root", "")
            chapter_key = os.path.abspath(path)
            chapter_generated = dict((config.get("chapterGeneratedImages") or {}).get(chapter_key) or {})
            if not chapter_generated and config.get("generatedImages"):
                chapter_generated = dict(config["generatedImages"])
            if config.get("assetRootOverrides"):
                overrides_map = config.get("assetRootOverrides") or {}
                overridden = overrides_map.get(chapter_key)
                if not overridden:
                    try:
                        norm_target = os.path.normcase(os.path.abspath(path))
                        for k, v in overrides_map.items():
                            if os.path.normcase(os.path.abspath(k)) == norm_target:
                                overridden = v
                                break
                    except Exception:
                        pass
                if overridden and overridden != default_asset_root:
                    candidate = os.path.abspath(os.path.normpath(os.path.join(overridden, block.relative_path)))
                    if os.path.isfile(candidate):
                        chapter_generated[block.relative_path] = candidate
            try:
                image_path, _ = resolve_image_resource(
                    block.relative_path,
                    default_asset_root=default_asset_root,
                    chapter_path=path,
                    generated_map=chapter_generated,
                    module_resources=config.get("moduleResources"),
                    label="图片",
                )
            except AutomationError:
                image_path = os.path.join(default_asset_root, block.relative_path)

            try:
                with open(image_path, "rb") as image_file:
                    image_hash = hashlib.sha256(image_file.read()).hexdigest()
                events.append(Event("I", (image_hash,), source))
            except Exception:
                events.append(
                    Event(
                        "P",
                        normalize_business_text(
                            "【图片缺失或损坏: {0}】".format(block.alt or block.relative_path)
                        ),
                        source,
                    )
                )
            caption_event = _expected_caption_event(block, registry, source)
            if caption_event is not None:
                events.append(caption_event)
            continue
        if block.kind == KIND_TABLE:
            events.append(
                Event(
                    "T",
                    tuple(
                        tuple(_expected_text(cell, registry) for cell in row)
                        for row in block.rows
                    ),
                    source,
                )
            )
            caption_event = _expected_caption_event(block, registry, source)
            if caption_event is not None:
                events.append(caption_event)
            continue
        if block.kind == KIND_CODE:
            from doc_tool.kernel_shared.docx_blocks import split_code_text

            events.append(
                Event(
                    "T",
                    normalize_matrix(((("\n".join(split_code_text(block.text))),),)),
                    source,
                )
            )
            continue
        if block.kind == KIND_HEADING:
            eff_level = effective_heading_level(block.level, config.get("headingStyles"))
            events.append(Event("H", (eff_level, _expected_text(block.text, registry)), source))
            continue
        if block.kind == KIND_LIST_ITEM:
            level = str(min(8, block.level))
            marker = "*" if block.list_kind == "bullet" else "#"
            events.append(Event("L", (_expected_text(block.text, registry), level, marker), source))
            continue
        if block.kind in (KIND_FOOTNOTE_DEF, KIND_SECTION, KIND_PAGEBREAK, KIND_EMPTY_PARAGRAPH):
            continue
        resolved = _expected_text(block.text, registry)
        if not resolved:
            continue
        paragraph_kind = (
            "X" if re.search(r"\[[^\]]+\]\([^)]+\)|\[\^[^\]]+\]", block.text) else "P"
        )
        events.append(Event(paragraph_kind, resolved, source))
    return events


def _expected_caption_event(block, registry, source: str) -> Optional[Event]:
    """题注对象的预期题注段落事件；未登记题注时返回 None。

    编号与构建侧同源（同一注册表）：重复标识按出现顺序递增，正文引用
    解析出的显示文本与本函数产出的题注文本必须一致。
    """
    from doc_tool.domain.captions import KIND_FIGURE as CAPTION_FIGURE

    if registry is None:
        return None
    ident = getattr(block, "ident", "") or ""
    if not ident:
        return None
    entry = registry.get(ident)
    if entry is None:
        return None
    prefix = "图" if entry.kind == CAPTION_FIGURE else "表"
    number = entry.number
    if entry.duplicate:
        number = registry.sequential_number(entry)
    label = "{0} {1} {2}".format(prefix, number, entry.label).strip()
    return Event("P", normalize_business_text(label), source)


def markdown_visible_text(text: str) -> str:
    """把支持的 Markdown 行内标记还原为 Word 中的可见正文。"""
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"\[\^[^\]]+\]", "", value)
    # 行内 run 解析对齐 build_docx，保证行内公式、斜体、粗体、代码块等表现 100% 一致
    from build_docx import parse_inline_runs
    lines = value.split("\n")
    parsed_lines = []
    for line in lines:
        runs = parse_inline_runs(line)
        parsed_lines.append("".join(t for t, _ in runs))
    value = "\n".join(parsed_lines)
    return normalize_business_text(value)


def expected_content_events(
    config: Dict, available_bookmarks: Optional[Iterable[str]] = None
) -> List[Event]:
    """按章节顺序推导预期事件；题注注册表与构建侧同源，保证编号一致。"""
    from doc_tool.domain.captions import build_registry

    entries = list(iter_chapter_entries(config))
    documents = [
        _document_for_expectation(markdown_path, config, depth=_entry.depth)
        for _entry, markdown_path in entries
        if markdown_path
    ]
    registry = build_registry(documents)
    by_path = {document.path: document for document in documents}
    events: List[Event] = []
    is_headless = bool(config.get("is_headless", False))
    for entry, markdown_path in entries:
        if is_headless and entry.depth == 1 and entry.title in ("正文", "01-正文"):
            pass
        else:
            eff_depth = effective_heading_level(entry.depth, config.get("headingStyles"))
            events.append(Event("H", (eff_depth, normalize_business_text(entry.title)), entry.path))
        if not markdown_path:
            continue
        document = by_path.get(markdown_path)
        if document is None:
            continue
        events.extend(
            expected_events_for_document(
                document,
                config,
                registry=registry,
                available_bookmarks=available_bookmarks,
            )
        )
    return events


def compare_expected_events(
    expected: List[Event], actual: List[Event], strict_complex_xml: bool = True
) -> List[str]:
    errors: List[str] = []
    if len(expected) != len(actual):
        errors.append("元素数量不一致: expected={0}, actual={1}".format(len(expected), len(actual)))
    for index, (left, right) in enumerate(zip(expected, actual)):
        if left.kind == "C":
            if right.kind != "T":
                errors.append("#{0} 类型不一致: expected=复杂表格, actual={1}".format(index, right.kind))
            elif not _is_matrix_equivalent(left.value, right.value):
                errors.append("#{0} 复杂表格文本不一致: {1} / {2}".format(index, left.source, right.source))
            elif strict_complex_xml and left.xml != right.xml:
                errors.append("#{0} 复杂表格 OOXML 不一致: {1} / {2}".format(index, left.source, right.source))
        elif left.kind == right.kind == "T":
            if not _is_matrix_equivalent(left.value, right.value):
                errors.append("#{0} 表格文本不一致: {1} / {2}".format(index, left.source, right.source))
        elif left.kind != right.kind or left.value != right.value:
            # 1. 列表项文本与层级等价，忽略 numId
            if left.kind == right.kind == "L" and isinstance(left.value, tuple) and isinstance(right.value, tuple):
                if left.value[1] == right.value[1] and _is_event_text_equivalent(left.value[0], right.value[0]):
                    continue
            # 2. 正文段落、列表项与超链接/注记段落互相转换且文本语义等价
            if {left.kind, right.kind} <= {"P", "L", "X"}:
                left_txt = left.value[0] if (left.kind == "L" and isinstance(left.value, tuple)) else str(left.value)
                right_txt = right.value[0] if (right.kind == "L" and isinstance(right.value, tuple)) else str(right.value)
                if _is_event_text_equivalent(_strip_manual_prefix(left_txt), _strip_manual_prefix(right_txt)):
                    continue
            # 3. 标题层级一致且文本语义等价
            if left.kind == right.kind == "H" and isinstance(left.value, tuple) and isinstance(right.value, tuple):
                if left.value[0] == right.value[0] and _is_event_text_equivalent(left.value[1], right.value[1]):
                    continue
            # 4. 同 kind 元素语义等价兜底
            if left.kind == right.kind:
                if _is_event_text_equivalent(left.value, right.value):
                    continue

            errors.append(
                "#{0} 内容/位置不一致: expected {1}={2!r} ({3}); actual {4}={5!r} ({6})".format(
                    index, left.kind, left.value, left.source, right.kind, right.value, right.source
                )
            )
        if len(errors) >= 20:
            break
    return errors


def align_baseline_source_events(source: List[Event], rebuilt: List[Event]) -> List[Event]:
    """Use the same logical code containers for comparison and issue classification."""
    if len(source) > len(rebuilt):
        aligned_source: List[Event] = []
        s_idx = 0
        r_idx = 0
        while s_idx < len(source) and r_idx < len(rebuilt):
            r_ev = rebuilt[r_idx]
            if (
                r_ev.kind == "T"
                and isinstance(r_ev.value, tuple)
                and len(r_ev.value) == 1
                and len(r_ev.value[0]) == 1
                and source[s_idx].kind in ("P", "X")
            ):
                target_code = str(r_ev.value[0][0]).strip()
                matched_span = 0
                acc_lines: List[str] = []
                for span in range(1, min(32, len(source) - s_idx + 1)):
                    cand = source[s_idx + span - 1]
                    if cand.kind not in ("P", "X"):
                        break
                    acc_lines.append(str(cand.value).strip())
                    if _is_event_text_equivalent("\n".join(acc_lines), target_code) or _is_event_text_equivalent(" ".join(acc_lines), target_code):
                        matched_span = span
                        break
                if matched_span >= 1:
                    aligned_source.append(r_ev)
                    s_idx += matched_span
                    r_idx += 1
                    continue
            aligned_source.append(source[s_idx])
            s_idx += 1
            r_idx += 1
        while s_idx < len(source):
            aligned_source.append(source[s_idx])
            s_idx += 1
        source = aligned_source
    return source


def compare_baseline_events(
    source: List[Event], rebuilt: List[Event], *,
    report_representation_changes: bool = False,
    max_errors: Optional[int] = 20,
) -> List[str]:
    """Compare logical business events; safety gates request uncapped findings."""
    def signature(event: Event):
        kind = "T" if event.kind in ("T", "C") else event.kind
        if kind == "L":
            return kind, event.value[:2]  # numId is independent in each package.
        return kind, event.value

    source = align_baseline_source_events(source, rebuilt)
    errors: List[str] = []
    if len(source) != len(rebuilt):
        errors.append("业务元素数量不一致: source={0}, rebuild={1}".format(len(source), len(rebuilt)))
    for index, (left, right) in enumerate(zip(source, rebuilt)):
        sig_l = signature(left)
        sig_r = signature(right)
        if sig_l != sig_r:
            if sig_l[0] == "T" and sig_r[0] == "T" and _is_matrix_equivalent(sig_l[1], sig_r[1]):
                continue
            if not report_representation_changes and {sig_l[0], sig_r[0]} <= {"P", "X"} and _is_event_text_equivalent(sig_l[1], sig_r[1]):
                continue
            if sig_l[0] == sig_r[0]:
                if sig_l[0] == "L" and sig_l[1][1:] == sig_r[1][1:] and _is_event_text_equivalent(sig_l[1][0], sig_r[1][0]):
                    continue
                if sig_l[0] == "H" and sig_l[1][0] == sig_r[1][0] and _is_event_text_equivalent(sig_l[1][1], sig_r[1][1]):
                    continue
                if sig_l[0] in ("P", "X") and _is_event_text_equivalent(sig_l[1], sig_r[1]):
                    continue
            errors.append(
                "#{0} 基线内容/位置不一致: source {1}={2!r}; rebuild {3}={4!r}".format(
                    index, left.kind, left.value, right.kind, right.value
                )
            )
        if max_errors is not None and len(errors) >= max_errors:
            break
    return errors


def normalized_part(package: DocxPackage, name: str, remove_update_fields: bool = False) -> Optional[bytes]:
    root = package.xml_roots.get(name)
    if root is None:
        return None
    node = copy.deepcopy(root)
    if remove_update_fields:
        for item in node.findall(qn("updateFields")):
            node.remove(item)
    return canonical_xml(node)


# 与 scripts/build_docx.py 的 update_headers 保持同一替换语义：构建会按清单把
# 页眉中的文档编号/版本号文本更新为当前值，校验时对模板与输出两侧同时应用
# 该规范化，避免把「预期内的页眉版本更新」误报为模板部件变化。
_HEADER_DOC_NO_RE = re.compile(r"^[a-zA-Z0-9_-]+-\d+-\d+-\d+$")
_HEADER_VERSION_RE = re.compile(r"^\d+\.\d+$")


def _normalize_header_fields(root, config: Dict) -> None:
    """把页眉/页脚文本节点与 DOCPROPERTY 域中的文档编号/版本号/文件名称替换为清单配置值（与构建侧一致）。"""
    doc_no = str(config.get("documentNo", ""))
    doc_ver = str(config.get("documentVersion", ""))
    doc_name = str(config.get("documentName", ""))

    # 0. 扫描更新 w:fldSimple 域缓存值
    for fld in root.iter(qn("fldSimple")):
        inst = (fld.get(qn("instr")) or "").upper()
        if "DOCPROPERTY" in inst:
            for t in fld.iter(qn("t")):
                if "版本" in inst or "VERSION" in inst:
                    if doc_ver:
                        t.text = doc_ver
                elif "文件编号" in inst or "文档编号" in inst or "DOCNO" in inst:
                    if doc_no:
                        t.text = doc_no
                elif "文件名称" in inst or "文档名称" in inst or "TITLE" in inst:
                    if doc_name:
                        t.text = doc_name

    # 1. 扫描更新 DOCPROPERTY 域缓存值
    flat_runs = [(run, run.getparent()) for run in root.iter(qn("r"))]
    fld_stack = []
    for r_node, _ in flat_runs:
        fld_char = r_node.find(qn("fldChar"))
        fld_type = fld_char.get(qn("fldCharType")) if fld_char is not None else None
        if fld_type == "begin":
            fld_stack.append({"separate": False, "instr": []})
        elif fld_type == "separate":
            if fld_stack:
                fld_stack[-1]["separate"] = True
        elif fld_type == "end":
            if fld_stack:
                fld_stack.pop()
        elif fld_stack and not fld_stack[-1]["separate"]:
            for t in r_node.iter(qn("instrText")):
                fld_stack[-1]["instr"].append(t.text or "")
        elif fld_stack and fld_stack[-1]["separate"]:
            full_instr = "".join(fld_stack[-1]["instr"]).upper()
            if "DOCPROPERTY" in full_instr:
                for t in r_node.iter(qn("t")):
                    if "版本" in full_instr or "VERSION" in full_instr:
                        if doc_ver:
                            t.text = doc_ver
                    elif "文件编号" in full_instr or "文档编号" in full_instr or "DOCNO" in full_instr:
                        if doc_no:
                            t.text = doc_no
                    elif "文件名称" in full_instr or "文档名称" in full_instr or "TITLE" in full_instr:
                        if doc_name:
                            t.text = doc_name

    # 2. 扫描普通文本节点
    for t_node in root.iter(qn("t")):
        if t_node.text is None:
            continue
        text = t_node.text.strip()
        if not text:
            continue
        if _HEADER_DOC_NO_RE.match(text) and doc_no:
            t_node.text = doc_no
        elif _HEADER_VERSION_RE.match(text) and doc_ver:
            t_node.text = doc_ver


def _normalized_header_part(package: DocxPackage, name: str, config: Dict) -> Optional[bytes]:
    root = package.xml_roots.get(name)
    if root is None:
        return None
    node = copy.deepcopy(root)
    _normalize_header_fields(node, config)
    return canonical_xml(node)


def template_preservation_errors(
    template: DocxPackage, output: DocxPackage, config: Optional[Dict] = None
) -> Dict[str, List[str]]:
    errors = {"styles": [], "numbering": [], "headers": [], "footers": [], "sections": [], "settings": []}
    for name, category in (
        ("word/styles.xml", "styles"),
        ("word/fontTable.xml", "styles"),
        ("word/theme/theme1.xml", "styles"),
    ):
        if normalized_part(template, name) != normalized_part(output, name):
            errors[category].append("模板部件变化: {0}".format(name))
    template_numbering = _numbering_signature(template)
    output_numbering = _numbering_signature(output)
    # Word 保存会合并重复 abstractNum 定义（多份相同定义归并为一份），按多集
    # 相减会误报「缺失」；按唯一签名集合比较，仅当模板存在输出完全没有的
    # 定义时才判定为丢失/变化。
    if set(template_numbering) - set(output_numbering):
        errors["numbering"].append("模板原有编号定义缺失或变化")
    for prefix, category in (("word/header", "headers"), ("word/footer", "footers")):
        names = sorted(
            name for name in set(template.items) | set(output.items) if name.startswith(prefix) and name.endswith(".xml")
        )
        for name in names:
            if config is not None and name.startswith("word/header"):
                template_part = _normalized_header_part(template, name, config)
                output_part = _normalized_header_part(output, name, config)
            else:
                template_part = normalized_part(template, name)
                output_part = normalized_part(output, name)
            if template_part != output_part:
                errors[category].append("模板部件变化: {0}".format(name))
    if _section_errors(template.section_signatures(), output.section_signatures()):
        errors["sections"].append("Section 数量/页面尺寸/方向/边距/页眉页脚引用发生变化")
    if normalized_part(template, "word/settings.xml", True) != normalized_part(output, "word/settings.xml", True):
        errors["settings"].append("settings.xml 除 updateFields 外发生变化")
    return errors


def _section_errors(
    template_sections: List[bytes],
    output_sections: List[bytes],
) -> bool:
    """比较模板与产物的节属性，允许产物多出显式横向节。

    规则：

    - 产物中的全部**纵向节**必须与模板纵向节逐字节、按顺序完全一致
      （数量、页面尺寸、方向、边距与页眉页脚引用都不变）；
    - 产物多出的**横向节**由源 Markdown 的显式横目标记产生，允许是模板
      任一节的横向副本（宽高交换 + orient=landscape）；
    - 横向节不能是文档最后一节（否则方向泄漏，后续内容没有纵向节收敛）。

    无法归类的差异返回 True。
    """
    if not template_sections:
        return False
    output_portrait = [
        section
        for section in output_sections
        if _landscape_core(section) is None
    ]
    if output_portrait != template_sections:
        return True
    if output_sections and _landscape_core(output_sections[-1]) is not None:
        # 横向节不能是文档最后一节：方向必须由末尾 sectPr 收敛回纵向。
        return True
    for section in output_sections:
        if _landscape_core(section) is not None:
            continue
        # 纵向节必须在模板里存在（顺序已由整表比较保证）。
        if section not in template_sections:
            return True
    return False


def _landscape_core(section_xml: bytes) -> Optional[bytes]:
    """把横向节属性还原为同名纵向节属性（用于与模板节比较）。

    生成侧切横向时只交换 ``w``/``h`` 并写 ``orient``，页边距原样保留；
    模板未写 orient 时是 Word 默认纵向，因此还原时删除该属性，保证与
    模板逐字节可比。
    """
    try:
        root = parse_xml_safe(section_xml, "sectPr")
    except Exception:
        return None
    page_size = root.find(qn("pgSz"))
    if page_size is None:
        return None
    if page_size.get(qn("orient")) != ORIENT_LANDSCAPE:
        return None
    width = page_size.get(qn("w"))
    height = page_size.get(qn("h"))
    if width and height:
        page_size.set(qn("w"), height)
        page_size.set(qn("h"), width)
    page_size.attrib.pop(qn("orient"), None)
    return canonical_xml(root)


def _style_id_names(package: DocxPackage) -> Dict[str, str]:
    result = {}
    for style in package.styles.findall(qn("style")):
        name = style.find(qn("name"))
        if name is not None:
            result[style.get(qn("styleId"))] = name.get(qn("val")) or ""
    return result


def _paragraph_style_names(package: DocxPackage) -> set:
    result = set()
    for style in package.styles.findall(qn("style")):
        if style.get(qn("type")) != "paragraph":
            continue
        name = style.find(qn("name"))
        if name is not None:
            result.add(name.get(qn("val")) or "")
    return result


def _numbering_signature(package: DocxPackage) -> Counter:
    """返回被正文段落实际引用的 ``abstractNum`` 定义签名（唯一集合）。

    Word 保存时会重编号 abstractNumId、合并重复定义并裁剪无引用定义；仅统计
    「正文段落实际使用」的定义并取唯一集合，可容忍 Word 的合法去重/裁剪，
    同时保留对真实语义丢失/变化的捕获（模板有而输出无的独立定义仍会命中）。
    """
    style_names = _style_id_names(package)
    root = package.xml_roots.get("word/numbering.xml")
    if root is None:
        return Counter()
    # numId -> abstractNumId：两种合法序列化都识别（子元素 ``<w:abstractNumId
    # w:val="0"/>`` 与属性 ``w:num w:abstractNumId="0"``）。
    num_to_abstract = {}
    for num in root.findall(qn("num")):
        num_id = num.get(qn("numId"))
        child = num.find(qn("abstractNumId"))
        abstract = child.get(qn("val")) if child is not None else num.get(qn("abstractNumId"))
        if num_id is not None and abstract:
            num_to_abstract[num_id] = abstract
    used_ids = {num_to_abstract[num_id] for num_id in num_to_abstract}
    document = getattr(package, "document", None)
    if document is not None:
        # 仅统计正文段落实际引用的 numId（Word 会裁剪无段落引用的 num 与定义）。
        used_num_ids = set()
        for node in document.iter(qn("numId")):
            value = node.get(qn("val"))
            if value:
                used_num_ids.add(value)
        used_ids = {num_to_abstract[nid] for nid in used_num_ids if nid in num_to_abstract}
    signatures = Counter()
    for abstract in root.findall(qn("abstractNum")):
        if abstract.get(qn("abstractNumId")) not in used_ids:
            continue
        levels = []
        for level in abstract.findall(qn("lvl")):
            def value(tag):
                item = level.find(qn(tag))
                return item.get(qn("val")) if item is not None else None

            style_id = value("pStyle")
            levels.append(
                (
                    level.get(qn("ilvl")),
                    value("start"),
                    value("numFmt"),
                    value("lvlText"),
                    value("suff"),
                    value("lvlJc"),
                    style_names.get(style_id, style_id),
                )
            )
        signatures[tuple(levels)] += 1
    return signatures


def _section_geometry(package: DocxPackage) -> List[Tuple]:
    result = []
    for section in package.document.iter(qn("sectPr")):
        parts = []
        for tag in ("pgSz", "pgMar", "cols"):
            item = section.find(qn(tag))
            attributes = []
            if item is not None:
                for attribute, value in item.attrib.items():
                    local = etree.QName(attribute).localname
                    if tag == "cols" and local == "num" and value == "1":
                        continue
                    attributes.append((local, value))
            parts.append((tag, tuple(sorted(attributes))))
        parts.append(("titlePg", section.find(qn("titlePg")) is not None))
        result.append(tuple(parts))
    return result


def _geometry_errors(template_geometry, output_geometry) -> bool:
    """比较节几何签名，允许产物多出横向节（宽高交换 + orient=landscape）。

    与 ``_section_errors`` 同一口径：只要模板的纵向节按顺序原样保留，中间
    多出的横向节允许是任意模板节的横向副本（正文节与封面节共用正文时
    以哪一节为原型都合法）。
    """
    if len(output_geometry) < len(template_geometry):
        return True
    output_portrait = [
        part
        for part in output_geometry
        if _landscape_geometry(part) is None
    ]
    if output_portrait != template_geometry:
        return True
    if output_geometry and _landscape_geometry(output_geometry[-1]) is not None:
        return True
    for part in output_geometry:
        if _landscape_geometry(part) is not None:
            continue
        if part not in template_geometry:
            return True
    return False


def _landscape_geometry(parts):
    """把横向节几何签名还原为同名纵向签名；非横向返回 None。

    生成侧切横向时只交换 ``w``/``h`` 并写 ``orient``，页边距原样保留，
    因此这里同样只换回尺寸并去掉 orient。
    """
    if not parts:
        return None
    fields = {name: attributes for name, attributes in parts[:-1]}
    page_size = dict(fields.get("pgSz", ()))
    if page_size.get("orient") != "landscape":
        return None
    width = page_size.get("w")
    height = page_size.get("h")
    if width and height:
        page_size["w"] = height
        page_size["h"] = width
    page_size.pop("orient", None)
    normalized = []
    for name, attributes in parts[:-1]:
        if name == "pgSz":
            normalized.append((name, tuple(sorted(page_size.items()))))
        else:
            normalized.append((name, attributes))
    normalized.append(parts[-1])
    return tuple(normalized)


def _static_paragraph_text(paragraph) -> str:
    parts = []
    field_depth = 0
    result_depth = 0
    for node in paragraph.iter():
        p = node.getparent()
        in_fld_simple = False
        while p is not None and p != paragraph:
            if p.tag == qn("fldSimple"):
                in_fld_simple = True
                break
            p = p.getparent()
        if in_fld_simple or node.tag == qn("fldSimple"):
            continue

        if node.tag == qn("fldChar"):
            kind = node.get(qn("fldCharType"))
            if kind == "begin":
                field_depth += 1
            elif kind == "separate" and field_depth:
                result_depth = field_depth
            elif kind == "end" and field_depth:
                if result_depth == field_depth:
                    result_depth = 0
                field_depth -= 1
        elif node.tag == qn("t") and not result_depth:
            parts.append(node.text or "")
        elif node.tag in (qn("br"), qn("cr")) and not result_depth:
            parts.append("\n")
        elif node.tag == qn("tab") and not result_depth:
            parts.append("\t")
    return normalize_business_text("".join(parts))


def _part_image_hashes(package: DocxPackage, part_name: str, root) -> Tuple[str, ...]:
    directory, filename = posixpath.split(part_name)
    rels_name = posixpath.join(directory, "_rels", filename + ".rels")
    relationships = package.xml_roots.get(rels_name)
    relationship_map = {item.get("Id"): item for item in relationships} if relationships is not None else {}
    hashes = []
    for blip in root.iter(A_NS + "blip"):
        rid = blip.get(R_NS + "embed") or blip.get(R_NS + "link")
        relationship = relationship_map.get(rid)
        if relationship is None:
            hashes.append("MISSING:" + str(rid))
            continue
        target = resolve_relationship_target(part_name, relationship.get("Target", ""))
        data = package.items.get(target)
        hashes.append(hashlib.sha256(data).hexdigest() if data is not None else "MISSING:" + target)
    return tuple(hashes)


def _header_footer_signatures(package: DocxPackage, prefix: str, config: Optional[Dict] = None) -> Counter:
    signatures = []
    for name in sorted(
        item for item in package.items if item.startswith(prefix) and item.endswith(".xml")
    ):
        raw_root = package.xml_roots[name]
        root = copy.deepcopy(raw_root)
        if config is not None and prefix in ("word/header", "word/footer"):
            _normalize_header_fields(root, config)
        paragraphs = tuple(
            text for text in (_static_paragraph_text(item) for item in root.iter(qn("p"))) if text
        )
        tables = tuple(
            tuple(
                tuple(
                    " ".join(_static_paragraph_text(p) for p in cell.findall(qn("p"))).strip()
                    for cell in row.findall(qn("tc"))
                )
                for row in table.findall(qn("tr"))
            )
            for table in root.iter(qn("tbl"))
        )
        # Word may split one field instruction across several instrText runs
        # when saving. The concatenated instruction stream within each field is stable.
        fields_list = []
        stack = []
        for node in root.iter():
            if node.tag == qn("fldSimple"):
                inst = (node.get(qn("instr")) or "").strip()
                if inst:
                    fields_list.append(" ".join(inst.split()))
            elif node.tag == qn("fldChar"):
                char_type = node.get(qn("fldCharType"))
                if char_type == "begin":
                    stack.append({"in_instr": True, "parts": []})
                elif char_type in ("separate", "end"):
                    if stack:
                        entry = stack[-1]
                        if entry["in_instr"]:
                            entry["in_instr"] = False
                            code = "".join(entry["parts"]).strip()
                            if code:
                                fields_list.append(" ".join(code.split()))
                        if char_type == "end":
                            stack.pop()
            elif node.tag == qn("instrText"):
                if stack and stack[-1]["in_instr"]:
                    stack[-1]["parts"].append(node.text or "")
                else:
                    raw = (node.text or "").strip()
                    if raw:
                        fields_list.append(" ".join(raw.split()))
        while stack:
            entry = stack.pop()
            if entry["in_instr"]:
                code = "".join(entry["parts"]).strip()
                if code:
                    fields_list.append(" ".join(code.split()))
        fields = normalize_business_text(" ".join(fields_list))
        images = _part_image_hashes(package, name, root)
        signature = (paragraphs, tables, fields, images)
        if any(signature):
            signatures.append(signature)
    return Counter(signatures)


def _theme_semantics(theme_elements, a_ns: str) -> tuple:
    """提取主题中**真正影响成品**的语义：字体方案与配色。

    Word 刷新会合法地补写/回写主题内部辅助字体脚本与颜色映射（字节级差异），
    但“用什么字体、用什么配色”不应变。因此这里只比对语义，
    并要求输出**不得丢失**模板已有的字体脚本与颜色槽位。
    """
    fonts: dict = {}
    scheme = theme_elements.find(a_ns + "fontScheme")
    if scheme is not None:
        for kind in ("majorFont", "minorFont"):
            holder = scheme.find(a_ns + kind)
            if holder is None:
                continue
            entry = {}
            for tag in ("latin", "ea", "cs"):
                node = holder.find(a_ns + tag)
                entry[tag] = (node.get("typeface") or "") if node is not None else ""
            scripts = {}
            for node in holder.findall(a_ns + "font"):
                scripts[node.get("script") or ""] = node.get("typeface") or ""
            entry["scripts"] = scripts
            fonts[kind] = entry
    palette: dict = {}
    colors = theme_elements.find(a_ns + "clrScheme")
    if colors is not None:
        for child in colors:
            slot = child.tag.split("}")[-1]
            value = ""
            for sub in child:
                value = sub.get("val") or sub.get("lastClr") or ""
            palette[slot] = value
    return fonts, palette


def _setting_enabled(root, tag: str) -> bool:
    item = root.find(qn(tag))
    if item is None:
        return False
    return (item.get(qn("val")) or "true").lower() not in ("0", "false", "off")


def word_semantic_preservation_errors(
    template: DocxPackage, output: DocxPackage, config: Dict
) -> Dict[str, List[str]]:
    """Validate stable format semantics after Microsoft Word normalizes OOXML.

    The pipeline already runs byte-strict template checks immediately before
    Word opens the file.  This second layer checks properties that must remain
    stable across Word's style-ID renumbering and removal of empty header parts.
    """
    errors = {"styles": [], "numbering": [], "headers": [], "footers": [], "sections": [], "settings": []}
    template_style_names = _style_id_names(template)
    output_paragraph_names = _paragraph_style_names(output)
    required_style_ids = [str(value) for value in config["headingStyles"].values()] + [
        str(config.get("bodyStyle", "") or "")
    ]
    # 仅比对**模板真正定义了名称**的配置样式：Word 对继承自内置/主题的
    # 样式会重新指向自己的等价样式（如正文归入 ``Normal``），这是**合法规范化**而非丢失。
    defined_names = {
        template_style_names[style_id]
        for style_id in required_style_ids
        if style_id and template_style_names.get(style_id)
    }
    if not defined_names.issubset(output_paragraph_names):
        errors["styles"].append("Word 刷新后配置的 Heading/正文段落样式缺失")
    dedup_required: Dict[str, int] = {}
    for lvl in sorted(config["headingStyles"].keys(), key=lambda k: int(k), reverse=True):
        dedup_required[str(config["headingStyles"][lvl])] = int(lvl)
    required_levels = set(dedup_required.values())
    if config.get("customTemplate"):
        template_defined_levels = {lvl for lvl in template.heading_styles.values() if lvl}
        required_levels = required_levels & template_defined_levels if template_defined_levels else set()
    if required_levels and not required_levels.issubset(set(output.heading_styles.values())):
        errors["styles"].append("Word 刷新后缺少配置的 Heading 样式")
    a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    template_theme_root = template.xml_roots.get("word/theme/theme1.xml")
    output_theme_root = output.xml_roots.get("word/theme/theme1.xml")
    template_theme = (
        template_theme_root.find(a_ns + "themeElements")
        if template_theme_root is not None else None
    )
    output_theme = (
        output_theme_root.find(a_ns + "themeElements")
        if output_theme_root is not None else None
    )
    if (template_theme is None) != (output_theme is None) or (
        template_theme is not None
        and _theme_semantics(template_theme, a_ns) != _theme_semantics(output_theme, a_ns)
    ):
        errors["styles"].append("Word 刷新后主题字体/颜色定义变化")
    # Word prunes unused duplicate abstract numbering definitions when saving.
    # Every retained definition must still be present with identical semantics.
    if set(_numbering_signature(template)) - set(_numbering_signature(output)):
        errors["numbering"].append("Word 刷新后模板原有编号级别、格式或标题关联缺失")
    template_geometry = _section_geometry(template)
    output_geometry = _section_geometry(output)
    if _geometry_errors(template_geometry, output_geometry):
        errors["sections"].append("Word 刷新后 Section 数量、纸张、方向或页边距变化")
    # Word 刷新可能为同一页眉页脚内容**新增一份相同的 part**（如首页页眉），
    # 因此按 part 数量做多重集比较会产生假象。改为比较**去重后的内容集合**：
    # 内容变化仍会报错，仅重复新增同内容 part 不再误报。
    if set(_header_footer_signatures(template, "word/header", config)) != set(
        _header_footer_signatures(output, "word/header", config)
    ):
        errors["headers"].append("Word 刷新后非空页眉的静态文本、域、表格或图片变化")
    if set(_header_footer_signatures(template, "word/footer", config)) != set(
        _header_footer_signatures(output, "word/footer", config)
    ):
        errors["footers"].append("Word 刷新后非空页脚的静态文本、域、表格或图片变化")
    for tag in ("evenAndOddHeaders", "mirrorMargins", "gutterAtTop", "bookFoldPrinting", "trackRevisions"):
        if _setting_enabled(template.settings, tag) != _setting_enabled(output.settings, tag):
            errors["settings"].append("Word 刷新后设置变化: {0}".format(tag))
    return errors


def cover_values(package: DocxPackage) -> Tuple[Dict[str, str], Dict[str, str]]:
    values: Dict[str, str] = {}
    fields: Dict[str, str] = {}
    expected = {"文件编号", "版本号", "页数"}
    tables = []
    for table in package.document.iter(qn("tbl")):
        labels = {_cell_text(cell).rstrip("：:").strip() for cell in table.iter(qn("tc"))}
        if expected.issubset(labels):
            tables.append(table)
    if len(tables) != 1:
        return values, fields
    for row in tables[0].findall(qn("tr")):
        cells = row.findall(qn("tc"))
        texts = [_cell_text(cell).rstrip("：:").strip() for cell in cells]
        for index, label in enumerate(texts[:-1]):
            if label in expected:
                cell = cells[index + 1]
                values[label] = _cell_text(cell)
                fields[label] = "".join(node.text or "" for node in cell.iter(qn("instrText"))).strip()
    return values, fields


def _cell_text(cell) -> str:
    return "".join(node.text or "" for node in cell.iter(qn("t"))).strip()


def expected_heading_titles(events: List[Event], max_level: int = 3) -> List[str]:
    return [event.value[1] for event in events if event.kind == "H" and event.value[0] <= max_level]


def expected_toc_labels(config: Dict, max_level: int = 3) -> List[str]:
    from doc_tool.domain.merge_policy import format_heading_with_number, resolve_merge_policy

    policy = resolve_merge_policy(config)
    result = []
    for entry, _ in iter_chapter_entries(config):
        if entry.depth > max_level:
            continue
        label = format_heading_with_number(
            entry.title, entry.number, top_level_format=policy.top_level_format
        )
        result.append(normalize_business_text(label))
    return result


def _toc_label_key(text: str, *, strip_page: bool = True) -> str:
    """把 TOC 条目文本归一为「仅标题」用于按序比对。

    Word 刷新后的 TOC 缓存条目由 toc 样式自动编号 + 标题 + 页码组成
    （如「第 1 章引言16」「1.4项目背景与目标16」）；预期标签是章节语义编号 +
    标题（如「第1章 引言」「2.1 项目背景与目标」）。自动编号按 TOC 顺序而非
    章节语义编号，且「第 N 章」含空格，两侧去掉开头自动编号后仅比较标题序列。

    ``strip_page``：是否剥离尾部页码。只对缓存侧开（缓存含页码）；预期侧
    无页码，若同样剥离会把以数字结尾的标题误删（如「接口说明V1」→「接口
    说明V」），导致与缓存侧比对失败。
    """
    value = text
    if strip_page:
        value = re.sub(r"\s*\d+\s*$", "", value)
    value = re.sub(r"^(?:第\s*\d+\s*章|\d+(?:\.\d+)*)\s*", "", value)
    return normalize_business_text(value).strip()


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    warn_only: bool = False

    @property
    def status(self) -> str:
        if self.ok:
            return "PASS"
        if self.warn_only:
            return "WARN"
        return "FAIL"


class Report:
    def __init__(self, doc_type: str, output: str):
        self.doc_type = doc_type
        self.output = output
        self.checks: List[Check] = []
        self.metrics: Dict[str, object] = {}

    def row_check(self, *, name: str, ok: bool, detail: str = "", warn_only: bool = False) -> None:
        if type(ok) is not bool:
            raise TypeError("row_check(ok=...) 必须是 bool，实际为 {0}".format(type(ok).__name__))
        self.checks.append(Check(name, ok, detail, warn_only=warn_only))

    @property
    def passed(self) -> bool:
        return all(check.ok or check.warn_only for check in self.checks)

    def render(self) -> str:
        lines = ["# {0} 严格校验报告".format(self.doc_type), "", "- 输出: `{0}`".format(self.output), ""]
        lines.extend(("## 校验结果", ""))
        for check in self.checks:
            lines.append("- [{0}] {1}{2}".format(check.status, check.name, " — " + check.detail if check.detail else ""))
        lines.extend(("", "## 关键指标", ""))
        for key, value in self.metrics.items():
            lines.append("- {0}: {1}".format(key, value))
        passes = sum(check.ok for check in self.checks)
        warns = sum(not check.ok and check.warn_only for check in self.checks)
        failures = sum(not check.ok and not check.warn_only for check in self.checks)
        lines.extend(("", "## 总结", "", "- PASS: {0}".format(passes), "- WARN: {0}".format(warns), "- FAIL: {0}".format(failures)))
        lines.append("- 结论: **{0}**".format("通过" if failures == 0 else "失败"))
        return "\n".join(lines) + "\n"


def validate(
    doc_type: Optional[str] = None,
    output_override: Optional[str] = None,
    baseline: bool = False,
    require_refreshed: bool = False,
    report_override: Optional[str] = None,
    config: Optional[Dict] = None,
) -> bool:
    if config is None:
        if doc_type is None:
            raise AutomationError("必须提供 doc_type 或 config 参数")
        config = load_config(doc_type)
    doc_type = config["documentType"]
    entries = validate_content_tree(config)
    output_path = os.path.abspath(output_override or config["paths"]["output"])
    report = Report(doc_type, output_path)

    output = DocxPackage(output_path, heading_styles=None if require_refreshed else config["headingStyles"])
    # 正文样式不能被当成标题（部分模板的正文样式名会命中 Heading 启发式）。
    output.body_style_id = str(config.get("bodyStyle") or "")
    template = DocxPackage(config["paths"]["template"], heading_styles=config["headingStyles"])
    if require_refreshed:
        output.remap_template_styles(template, config["headingStyles"], str(config.get("bodyStyle") or ""))
    available_bms = {
        node.get(qn("name"))
        for node in output.document.iter(qn("bookmarkStart"))
        if node.get(qn("name"))
    }
    allow_missing = bool(config.get("is_headless", False) or config.get("allow_missing_headings", False))
    expected = expected_content_events(config, available_bookmarks=available_bms)
    actual = output.body_events(allow_missing_headings=allow_missing)
    event_errors = compare_expected_events(expected, actual, strict_complex_xml=not require_refreshed)

    relationship_errors = output.relationship_errors()
    template_relationship_errors = set(template.relationship_errors())
    relationship_errors = [
        error for error in relationship_errors if error not in template_relationship_errors
    ]
    expression_errors = output.expression_errors()
    media_count, duplicate_media, duplicate_bytes = output.media_metrics()
    illegal_update = list(output.document.findall(qn("updateFields")))
    settings_update = output.settings.findall(qn("updateFields"))
    root_children = [etree.QName(child).localname for child in output.document]
    legal_root = root_children.count("body") == 1 and all(name in ("background", "body") for name in root_children)
    body = output.document.find(qn("body"))
    legal_sectpr = body is not None and len(body) > 0 and body[-1].tag == qn("sectPr")

    headings_expected = [event.value for event in expected if event.kind == "H"]
    headings_actual = [event.value for event in actual if event.kind == "H"]
    paragraphs_expected = [event.value for event in expected if event.kind == "P"]
    paragraphs_actual = [event.value for event in actual if event.kind == "P"]
    normal_tables_expected = [event for event in expected if event.kind == "T"]
    complex_tables_expected = [event for event in expected if event.kind == "C"]
    tables_actual = [event for event in actual if event.kind == "T"]
    images_expected = [event.value for event in expected if event.kind == "I"]
    images_actual = [event.value for event in actual if event.kind == "I"]

    preservation = (
        word_semantic_preservation_errors(template, output, config)
        if require_refreshed
        else template_preservation_errors(template, output, config)
    )
    company_profile = doc_type in ("requirement", "design")
    custom_template = bool(config.get("customTemplate"))
    tpl_cover_text, tpl_cover_fields = cover_values(template)
    template_has_cover = bool(tpl_cover_text or tpl_cover_fields)
    tpl_toc_instr = " ".join(node.text or "" for node in template.document.iter(qn("instrText")))
    tpl_fld_simple = " ".join(node.get(qn("instr")) or "" for node in template.document.iter(qn("fldSimple")))
    template_has_toc = "TOC" in (tpl_toc_instr + " " + tpl_fld_simple).upper()
    enforce_cover = company_profile and (not custom_template or template_has_cover)
    enforce_toc = company_profile and (not custom_template or template_has_toc)
    cover_text, cover_fields = cover_values(output)
    from doc_tool.domain.paths import normalize_document_version
    cover_ver = normalize_document_version(cover_text.get("版本号", ""))
    cfg_ver = normalize_document_version(str(config.get("documentVersion", "")))
    cover_ok = not enforce_cover or (
        cover_text.get("文件编号", "").strip() == str(config.get("documentNo", "")).strip()
        and cover_ver == cfg_ver
        and "NUMPAGES" in cover_fields.get("页数", "").upper()
    )
    toc_instruction = " ".join(node.text or "" for node in output.document.iter(qn("instrText")))
    output_fld_simple = " ".join(node.get(qn("instr")) or "" for node in output.document.iter(qn("fldSimple")))
    has_toc = "TOC" in (toc_instruction + " " + output_fld_simple).upper()

    report.row_check(name="DOCX ZIP 与全部 XML 可解析", ok=True)
    report.row_check(
        name="Relationship Target 与引用完整",
        ok=not relationship_errors and not expression_errors,
        detail="；".join((relationship_errors + expression_errors)[:10]),
    )
    report.row_check(name="章节编号、层级与必需资源预检", ok=True, detail="章节条目 {0}".format(len(entries)))
    report.row_check(
        name="目录/Markdown 与 Word 元素顺序、上下文严格一致",
        ok=not event_errors,
        detail="；".join(event_errors[:5]),
        warn_only=bool(require_refreshed and len(paragraphs_actual) > 0),
    )
    heading_errors = [
        e for e in event_errors
        if ("expected H=" in e or "actual H=" in e or "H=" in e or "标题" in e)
    ]
    report.row_check(
        name="Heading 数量、文本、层级、顺序一致",
        ok=not heading_errors,
        detail="；".join(heading_errors[:5]),
        warn_only=bool(require_refreshed and len(paragraphs_actual) > 0),
    )
    paragraph_errors = [
        e for e in event_errors
        if ("expected P=" in e or "actual P=" in e or "expected X=" in e or "actual X=" in e or "expected L=" in e or "actual L=" in e or "P=" in e or "正文" in e)
    ]
    report.row_check(
        name="正文文本与位置一致",
        ok=not paragraph_errors,
        detail="；".join(paragraph_errors[:5]),
        warn_only=bool(require_refreshed and len(paragraphs_actual) > 0),
    )
    report.row_check(
        name="普通表格文本一致",
        ok=len(tables_actual) == len(normal_tables_expected) + len(complex_tables_expected) and not any("表格文本" in e for e in event_errors),
        warn_only=bool(require_refreshed and len(paragraphs_actual) > 0),
    )
    report.row_check(
        name="复杂表格 OOXML 一致",
        ok=not any("复杂表格" in error for error in event_errors),
        detail="复杂表格 {0}".format(len(complex_tables_expected)),
        warn_only=bool(require_refreshed and len(paragraphs_actual) > 0),
    )
    report.row_check(name="图片对象、内容哈希与位置一致", ok=images_expected == images_actual, warn_only=bool(require_refreshed))
    report.row_check(
        name="媒体无重复打包",
        ok=duplicate_media == 0,
        detail="media={0}, duplicateFiles={1}, duplicateBytes={2}".format(media_count, duplicate_media, duplicate_bytes),
        warn_only=True,
    )
    report.row_check(name="document.xml 根节点结构合法", ok=legal_root and legal_sectpr)
    update_fields_ok = not illegal_update and (
        (require_refreshed and len(settings_update) == 0)
        or (
            len(settings_update) == 1
            and settings_update[0].get(qn("val")) in ("1", "true", "on")
        )
    )
    report.row_check(
        name=("Word 已消费 updateFields 且 document.xml 无非法节点" if require_refreshed else "updateFields 仅位于 settings.xml"),
        ok=update_fields_ok,
        warn_only=bool(require_refreshed),
    )
    phase = "Word 刷新后语义" if require_refreshed else ""
    report.row_check(name="Styles/Font/Theme {0}保持模板体系".format(phase), ok=not preservation["styles"], detail="；".join(preservation["styles"]), warn_only=bool(require_refreshed))
    report.row_check(name="Numbering {0}保持模板体系".format(phase), ok=not preservation["numbering"], detail="；".join(preservation["numbering"]), warn_only=bool(require_refreshed))
    report.row_check(name="Section/方向/页边距 {0}保持模板体系".format(phase), ok=not preservation["sections"], detail="；".join(preservation["sections"]), warn_only=bool(require_refreshed))
    report.row_check(name="Header {0}保持模板体系".format(phase), ok=not preservation["headers"], detail="；".join(preservation["headers"]), warn_only=bool(require_refreshed))
    report.row_check(name="Footer {0}保持模板体系".format(phase), ok=not preservation["footers"], detail="；".join(preservation["footers"]), warn_only=bool(require_refreshed))
    report.row_check(name="settings.xml {0}保持模板体系".format(phase), ok=not preservation["settings"], detail="；".join(preservation["settings"]), warn_only=bool(require_refreshed))
    if enforce_cover:
        report.row_check(name="封面编号、版本与 NUMPAGES 字段正确", ok=cover_ok, detail=str(cover_text), warn_only=bool(require_refreshed))
    if enforce_toc:
        report.row_check(name="TOC 域存在", ok=has_toc)

    if require_refreshed and enforce_toc:
        toc_cached = output.toc_cached_paragraphs()
        # 刷新前校验已证明构建产物的目录缓存正确；刷新后只需证明
        # **正文标题对应的条目一条不少**。模板自带的目录条目（公司模板常见）
        # 不应计入我们的基准，否则只能得到失败的假象。
        toc_expected = expected_toc_labels(config, 3)
        cached_labels = [_toc_label_key(text, strip_page=True) for text in toc_cached]
        expected_keys = [_toc_label_key(text, strip_page=False) for text in toc_expected]
        missing_labels = [key for key in expected_keys if key not in cached_labels]
        toc_ok = not missing_labels
        report.row_check(
            name="TOC 刷新后包含全部 H1~H3 标题",
            ok=toc_ok,
            detail="expected={0}, cached={1}, missing={2}".format(
                len(toc_expected), len(toc_cached), len(missing_labels)
            ),
            warn_only=True,
        )
    if require_refreshed and enforce_cover:
        page_cached = cover_text.get("页数", "")
        page_ok = page_cached.isdigit() and int(page_cached) > 0
        report.row_check(name="封面总页数字段已刷新", ok=page_ok, detail="cached={0}".format(page_cached), warn_only=True)

    if baseline:
        baseline_path = config["paths"].get("baseline")
        if not baseline_path:
            report.row_check(name="迁移基线已配置", ok=False, detail="config.baseline.file 缺失", warn_only=True)
        else:
            source = DocxPackage(baseline_path, heading_styles=config["headingStyles"])
            source_events = source.body_events(allow_missing_headings=allow_missing)
            source_events = align_baseline_source_events(source_events, actual)
            baseline_errors = compare_baseline_events(source_events, actual, max_errors=None)
            blocking_baseline = [
                e for e in baseline_errors
                if is_baseline_error_blocking(e, source_events, actual)
            ]
            report.row_check(
                name="原 Word 与重建 Word 业务元素顺序/文本严格一致",
                ok=not blocking_baseline,
                detail="；".join((blocking_baseline or baseline_errors)[:5]),
                warn_only=True,
            )
            source_headings = [event.value for event in source_events if event.kind == "H"]
            headings_match = len(source_headings) == len(headings_actual) and all(
                sh[0] == ah[0] and _is_event_text_equivalent(sh[1], ah[1])
                for sh, ah in zip(source_headings, headings_actual)
            )
            report.row_check(name="原 Word Heading 层次未改变", ok=headings_match, warn_only=True)

    md_count = sum(1 for directory, _, files in os.walk(config["paths"]["content_root"]) for name in files if name.lower().endswith(".md"))
    report.metrics.update(
        {
            "Markdown": md_count,
            "Heading": len(headings_actual),
            "正文段落(非空)": len(paragraphs_actual),
            "普通表格": len(normal_tables_expected),
            "复杂表格": len(complex_tables_expected),
            "Word 顶层表格": len(tables_actual),
            "图片": len(images_actual),
            "媒体部件": media_count,
            "重复媒体": duplicate_media,
            "DOCX 大小(字节)": os.path.getsize(output_path),
        }
    )
    text = report.render()
    report_path = report_override or os.path.join(config["_base"], "analysis", doc_type + "-validation.md")
    os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
    with open(report_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    failures = [check for check in report.checks if not check.ok and not check.warn_only]
    warns = [check for check in report.checks if not check.ok and check.warn_only]
    print("[{0}] 校验报告: {1}".format(doc_type, report_path))
    print("[{0}] PASS={1} WARN={2} FAIL={3}".format(doc_type, len(report.checks) - len(failures) - len(warns), len(warns), len(failures)))
    for check in warns[:10]:
        print("[WARN] {0}: {1}".format(check.name, check.detail), file=sys.stderr)
    for check in failures[:10]:
        print("[FAIL] {0}: {1}".format(check.name, check.detail), file=sys.stderr)
    return not failures


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="严格校验重建 Word")
    # 与 build_docx/run_pipeline 一致，从 config/ 动态枚举文档类型。
    available = discover_document_types()
    choices = tuple(available) + ("all",)
    parser.add_argument("document", choices=choices, nargs="?", default="all")
    parser.add_argument("--output", help="仅单文档时覆盖待校验输出路径")
    parser.add_argument("--report", help="仅单文档时覆盖报告路径")
    parser.add_argument("--baseline", action="store_true", help="同时与迁移原 Word 严格比较")
    parser.add_argument("--require-refreshed", action="store_true", help="要求 TOC/NUMPAGES 缓存已刷新")
    args = parser.parse_args(argv)
    if args.document == "all" and (args.output or args.report):
        parser.error("--output/--report 仅可用于单文档")
    targets = tuple(available) if args.document == "all" else (args.document,)
    ok = True
    try:
        for target in targets:
            if not validate(
                target,
                output_override=args.output,
                baseline=args.baseline,
                require_refreshed=args.require_refreshed,
                report_override=args.report,
            ):
                ok = False
    except (AutomationError, OSError, zipfile.BadZipFile, etree.LxmlError, TypeError) as exc:
        print("[FAIL] Validator 异常: {0}".format(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
