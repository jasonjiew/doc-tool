# -*- coding: utf-8 -*-
"""Word 导入纯函数适配器。

任务 4.1-4.3：把 ``scripts/migration/`` 中的 ``make_template.py``、
``extract_docx.py`` 和 ``split_content.py`` 重构为接收显式路径、无全局副作用、
不依赖固定文件名的纯函数，供事务化首次导入服务（``import_project``）调用。

- 4.1 ``generate_template``：接收源 DOCX 与目标模板路径，复制源文件后删除自第一
  个 Heading 1 起的正文可变内容（保留 ``sectPr``、封面、样式、关系与媒体），
  返回模板元数据（标题样式映射与正文样式）。
- 4.2 ``extract_content``：接收源 DOCX 与暂存工作区的内容/图片/表格目录，按源
  文档顺序提取正文、图片、普通表格与复杂表格，不依赖固定文件名。
- 4.3 ``split_into_tree``：接收输入内容目录，按 Word 标题层级拆分为章节目录树，
  父章节自身正文写入 ``_index.md`` 且位于子章节之前；只处理给定目录中的大章节
  Markdown，不触碰正式项目内容。

源文档永不被修改；所有写入只发生在调用方提供的暂存目录内。
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import zipfile
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

import yaml
from lxml import etree

from doc_tool.domain.ooxml import (
    heading_style_usage,
    infer_heading_level_from_style_id,
    parse_heading_styles,
    parse_xml_safe,
    read_docx_package,
    resolve_heading_styles_from_xml,
)
from doc_tool.kernel_shared.toc_cache import _toc_fields
from doc_tool.domain.smart_features import (
    bind_imported_captions_and_references,
    extract_paragraph_smart_text,
    format_complex_table_proxy_lines,
    infer_code_language,
    is_code_like_paragraph,
)
from doc_tool.domain.split_rules import (
    NUMBERING_PRESERVE_SEMANTIC,
    SplitPolicy,
    build_paragraph_level_map,
    match_text_heading_rule,
    recognize_document_headings,
    strip_heading_prefix,
)


# --- OOXML 命名空间 ---

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"

W = "{" + W_NS + "}"
R = "{" + R_NS + "}"
A = "{" + A_NS + "}"
WP = "{" + WP_NS + "}"


def _local_tag(el) -> str:
    """安全获取 XML 节点本地名称，对 XML 注释及特殊节点不报错。"""
    if el is None or not isinstance(getattr(el, "tag", None), str):
        return ""
    tag = el.tag
    return tag.split("}")[-1] if "}" in tag else tag


def _qn(tag: str) -> str:
    return W + tag


# Windows 非法文件名字符 -> 全角替代（可逆，build 时还原为标题文本）。
_BAD_CHAR_MAP = {
    "/": "\uff0f",
    ":": "\uff1a",
    "*": "\uff0a",
    "?": "\uff1f",
    '"': "\u201d",
    "<": "\uff1c",
    ">": "\uff1e",
    "|": "\uff5c",
    "\\": "\uff3c",
}


def _sanitize(name: str) -> str:
    value = "".join(_BAD_CHAR_MAP.get(c, c) for c in name)
    value = re.sub(r"[\x00-\x1f]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip().rstrip(" .")
    # 为中文长路径预留项目父目录空间，避免单个标题组件逼近 Windows 上限。
    return value[:120].rstrip(" .") or "未命名章节"


def _safe_name(txt: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|\s]+", "-", txt)
    s = s.strip(".-")
    return s[:40] or "chapter"


def _safe_alt(name: str) -> str:
    return os.path.splitext(name)[0]


# --- 4.1 模板生成 ---


@dataclass(frozen=True)
class TemplateMeta:
    """模板生成结果。

    Attributes:
        heading_styles: styleId -> Heading 级别（1~6）识别映射，保留同级全部
            候选，供定位第一个 Heading 1 等识别用途。
        body_style: 正文（Normal）样式的 styleId，写入清单的 bodyStyle。
        body_start_index: 第一个 Heading 1 在 body 中的子元素索引（诊断用）。
        heading_style_decisions: 级别 -> styleId 决策映射，已消解同级多候选
            冲突（优先内置 Heading）。它写入清单的 headingStyles，决定构建时
            实际写入哪个段落样式。
    """

    heading_styles: Dict[str, int]
    body_style: str
    body_start_index: int
    heading_style_decisions: Dict[int, str] = field(default_factory=dict)


def _is_toc_element(el) -> bool:
    """判断元素是否属于目录容器或目录域（支持段落与 w:sdt 控件）。"""
    for node in el.iter():
        name = _local_tag(node)
        if name == "docPartGallery":
            val = (node.get("val") or node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val") or "").lower()
            if "table of contents" in val or "toc" in val:
                return True
        elif name == "fldSimple":
            instr = (node.get("instr") or node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}instr") or "").upper()
            if "TOC" in instr:
                return True
        elif name == "instrText":
            if "TOC" in (node.text or "").upper():
                return True
        elif name == "pStyle":
            val = (node.get("val") or node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val") or "").lower()
            if "toc" in val:
                return True
    return False


def toc_element_indices(children: Sequence) -> Set[int]:
    """返回 body 直接子节点中所有属于目录容器或跨段落 TOC 复杂域的索引集合。"""
    indices: Set[int] = set()
    field_stack: List[Tuple[int, List[str]]] = []
    for i, el in enumerate(children):
        if _is_toc_element(el):
            indices.add(i)
        for node in el.iter():
            tag = _local_tag(node)
            if tag == "fldChar":
                kind = node.get(_qn("fldCharType")) or node.get("fldCharType") or ""
                if kind == "begin":
                    field_stack.append((i, []))
                elif kind == "end" and field_stack:
                    start_i, instr_parts = field_stack.pop()
                    if re.search(r"\bTOC\b", "".join(instr_parts), re.I):
                        indices.update(range(start_i, i + 1))
            elif tag == "instrText" and field_stack:
                field_stack[-1][1].append(node.text or "")
    for start_i, instr_parts in field_stack:
        if re.search(r"\bTOC\b", "".join(instr_parts), re.I):
            indices.update(range(start_i, len(children)))
    return indices


def normalize_template_body(body) -> List:
    """按统一规则展开非目录块级 w:sdt，返回预览与清除共享的 body 子节点列表。"""
    _unwrap_block_sdts(body)
    return list(body)


def _unwrap_block_sdts(body) -> None:
    """展开 body 下非目录的内容控件（w:sdt），使其内部段落与表格直接平铺为 body 的子节点。"""
    changed = True
    while changed:
        changed = False
        for sdt in list(body.findall(_qn("sdt"))):
            if _is_toc_element(sdt):
                continue
            content = sdt.find(_qn("sdtContent"))
            if content is not None:
                idx = body.index(sdt)
                for child in list(content):
                    body.insert(idx, child)
                    idx += 1
                body.remove(sdt)
                changed = True
                break


def _find_pre_title_body_start(children: list, first_heading_idx: int) -> int:
    """定位首个标题前属于引言正文的起始索引，跳过封面区表格、修订记录表、目录域及分节符。"""
    last_structural_idx = -1
    for idx in range(min(first_heading_idx, len(children))):
        el = children[idx]
        tag = _local_tag(el)
        if tag == "tbl":
            last_structural_idx = idx
        elif _is_toc_element(el):
            last_structural_idx = idx
        elif tag == "p":
            has_sect = any(_local_tag(child) == "sectPr" for child in el.iter())
            if has_sect:
                last_structural_idx = idx

    start_idx = last_structural_idx + 1 if last_structural_idx >= 0 else 0
    while start_idx < first_heading_idx:
        el = children[start_idx]
        if _local_tag(el) == "p":
            txt = _para_text(el).strip()
            if txt or _para_has_image(el) or _unsupported_features(el):
                break
        elif _local_tag(el) == "tbl":
            break
        start_idx += 1
    return start_idx


def _collect_effective_section_after_cut(children: Sequence, cut_idx: int) -> Tuple[Optional[etree._Element], bool]:
    """在删除 ``children[cut_idx:]`` 前收集切分点所属节的 ``w:sectPr``。

    Returns:
        ``(sectPr_copy, is_body_direct)``；``is_body_direct=True`` 表示命中的正是
        末尾直属 ``w:body/w:sectPr``，无需从段落升级。
    """
    for el in children[cut_idx:]:
        tag = _local_tag(el)
        if tag == "sectPr":
            return deepcopy(el), True
        ppr = el.find(_qn("pPr"))
        if ppr is not None:
            sp = ppr.find(_qn("sectPr"))
            if sp is not None:
                return deepcopy(sp), False
        any_sp = el.find(".//" + _qn("sectPr"))
        if any_sp is not None:
            return deepcopy(any_sp), False
    return None, False


def _clear_toc_caches(root) -> int:
    """清除保留区目录域的旧条目缓存并标记为脏域（保留域指令、目录标题与分节属性）。"""
    cleared = 0
    for begin, separator, end, _instruction in _toc_fields(root):
        begin.set(_qn("dirty"), "true")
        if separator is None or end is None:
            continue
        sep_run = separator.getparent()
        end_run = end.getparent()
        if sep_run is None or end_run is None or sep_run.tag != _qn("r") or end_run.tag != _qn("r"):
            continue
        first_p = sep_run.getparent()
        last_p = end_run.getparent()
        if (
            first_p is None
            or last_p is None
            or first_p.tag != _qn("p")
            or last_p.tag != _qn("p")
            or first_p.getparent() is None
            or first_p.getparent() is not last_p.getparent()
        ):
            continue
        container = first_p.getparent()
        siblings = list(container)
        start_idx = siblings.index(first_p)
        end_idx = siblings.index(last_p)
        sep_idx = list(first_p).index(sep_run)
        end_run_idx = list(last_p).index(end_run)
        if end_idx < start_idx or (first_p is last_p and end_run_idx <= sep_idx):
            continue

        if first_p is last_p:
            for ch in list(first_p)[sep_idx + 1 : end_run_idx]:
                first_p.remove(ch)
            cleared += 1
            continue

        for ch in list(first_p)[sep_idx + 1 :]:
            first_p.remove(ch)
        suffix = list(last_p)[end_run_idx:]
        for p in siblings[start_idx + 1 : end_idx + 1]:
            has_sect = p.find(".//" + _qn("sectPr")) is not None
            if has_sect:
                for ch in list(p):
                    if _local_tag(ch) != "pPr":
                        p.remove(ch)
                ppr = p.find(_qn("pPr"))
                if ppr is not None:
                    kept_sect = ppr.find(_qn("sectPr"))
                    for pch in list(ppr):
                        if pch is not kept_sect:
                            ppr.remove(pch)
            else:
                container.remove(p)
        for ch in suffix:
            first_p.append(ch)
        cleared += 1

    for fld in root.iter(_qn("fldSimple")):
        instr = fld.get(_qn("instr")) or fld.get("instr") or ""
        if re.search(r"\bTOC\b", instr, re.I):
            fld.set(_qn("dirty"), "true")
            for ch in list(fld):
                fld.remove(ch)
            cleared += 1

    for sdt in root.iter(_qn("sdt")):
        if not _is_toc_element(sdt):
            continue
        sdt_content = sdt.find(_qn("sdtContent"))
        if sdt_content is None:
            continue
        for p in list(sdt_content):
            if _local_tag(p) != "p":
                continue
            if p.find(".//" + _qn("fldChar")) is not None or p.find(".//" + _qn("fldSimple")) is not None:
                continue
            if p.find(".//" + _qn("sectPr")) is not None:
                continue
            st = (_para_style(p) or "").strip()
            instr_texts = "".join(n.text or "" for n in p.iter(_qn("instrText")))
            if re.fullmatch(r"toc\s*[1-9]", st, re.I) or "PAGEREF" in instr_texts.upper():
                sdt_content.remove(p)
                cleared += 1
    return cleared


def _resolve_zip_rel_target(owner_part: str, target: str) -> str:
    target_norm = (target or "").replace("\\", "/").lstrip("/")
    if not owner_part:
        return posixpath.normpath(target_norm)
    base_dir = posixpath.dirname(owner_part)
    joined = posixpath.join(base_dir, target_norm) if base_dir else target_norm
    return posixpath.normpath(joined)


def _owner_part_from_rels(rels_name: str) -> str:
    if rels_name == "_rels/.rels":
        return ""
    parent, _, tail = rels_name.rpartition("/_rels/")
    if tail.endswith(".rels"):
        part = tail[:-5]
        return f"{parent}/{part}" if parent else part
    return ""


def _rels_for_part(part_name: str) -> str:
    if not part_name:
        return "_rels/.rels"
    parent, _, tail = part_name.rpartition("/")
    return f"{parent}/_rels/{tail}.rels" if parent else f"_rels/{tail}.rels"


def _strip_content_type_overrides(items: Dict[str, bytes], removed_parts: Set[str]) -> None:
    if not removed_parts or "[Content_Types].xml" not in items:
        return
    try:
        ct_root = parse_xml_safe(items["[Content_Types].xml"], "[Content_Types].xml")
    except Exception:
        return
    normalized = {"/" + p.lstrip("/") for p in removed_parts}
    changed = False
    for node in list(ct_root):
        if _local_tag(node) == "Override":
            part_name = (node.get("PartName") or "").strip()
            if part_name in normalized:
                ct_root.remove(node)
                changed = True
    if changed:
        items["[Content_Types].xml"] = etree.tostring(
            ct_root, xml_declaration=True, encoding="UTF-8", standalone=True
        )


def _collect_rids(xml_root) -> Set[str]:
    rids: Set[str] = set()
    for node in xml_root.iter():
        for attr, val in node.attrib.items():
            if attr.startswith(R) and val:
                rids.add(val)
    return rids


_PRUNABLE_REL_SUFFIXES = (
    "/image",
    "/hyperlink",
    "/header",
    "/footer",
    "/oleObject",
    "/package",
    "/chart",
    "/diagramData",
    "/diagramColors",
    "/diagramLayout",
    "/diagramQuickStyle",
)


def _cleanup_unmatched_ranges(xml_root) -> None:
    """清理单 XML 根内因跨截断点断裂而失效的成对范围标记。"""
    paired_tags = [
        ("bookmarkStart", "bookmarkEnd"),
        ("moveFromRangeStart", "moveFromRangeEnd"),
        ("moveToRangeStart", "moveToRangeEnd"),
        ("customXmlInsRangeStart", "customXmlInsRangeEnd"),
        ("customXmlDelRangeStart", "customXmlDelRangeEnd"),
        ("customXmlMoveFromRangeStart", "customXmlMoveFromRangeEnd"),
        ("customXmlMoveToRangeStart", "customXmlMoveToRangeEnd"),
    ]
    for start_local, end_local in paired_tags:
        starts = list(xml_root.iter(_qn(start_local)))
        ends = list(xml_root.iter(_qn(end_local)))
        end_ids = {n.get(_qn("id")) for n in ends if n.get(_qn("id")) is not None}
        start_ids = {n.get(_qn("id")) for n in starts if n.get(_qn("id")) is not None}
        for n in starts:
            nid = n.get(_qn("id"))
            if nid is not None and nid not in end_ids:
                parent = n.getparent()
                if parent is not None:
                    parent.remove(n)
        for n in ends:
            nid = n.get(_qn("id"))
            if nid is not None and nid not in start_ids:
                parent = n.getparent()
                if parent is not None:
                    parent.remove(n)


def _clean_auxiliary_parts(items: Dict[str, bytes], root) -> Dict[str, etree._Element]:
    """清理仅属于清除区的批注、脚注、尾注与跨区断裂标记，保留保留区对应记录。"""
    content_roots: Dict[str, etree._Element] = {"word/document.xml": root}
    for name in sorted(items):
        if re.fullmatch(r"word/(?:header|footer)\d+\.xml", name):
            try:
                content_roots[name] = parse_xml_safe(items[name], name)
            except Exception:
                continue

    retained_comment_refs: Set[str] = set()
    retained_footnote_refs: Set[str] = set()
    retained_endnote_refs: Set[str] = set()
    for croot in content_roots.values():
        _cleanup_unmatched_ranges(croot)
        for n in croot.iter(_qn("commentReference")):
            cid = n.get(_qn("id"))
            if cid is not None:
                retained_comment_refs.add(cid)
        for n in croot.iter(_qn("footnoteReference")):
            fid = n.get(_qn("id"))
            if fid is not None:
                retained_footnote_refs.add(fid)
        for n in croot.iter(_qn("endnoteReference")):
            eid = n.get(_qn("id"))
            if eid is not None:
                retained_endnote_refs.add(eid)

    # 拆除跨区批注中已在保留区失联的 rangeStart/rangeEnd，并闭合保留下来的截断范围
    for croot in content_roots.values():
        for tag_local in ("commentRangeStart", "commentRangeEnd"):
            for n in list(croot.iter(_qn(tag_local))):
                cid = n.get(_qn("id"))
                if cid is not None and cid not in retained_comment_refs:
                    parent = n.getparent()
                    if parent is not None:
                        parent.remove(n)
        starts_by_id = {n.get(_qn("id")) for n in croot.iter(_qn("commentRangeStart")) if n.get(_qn("id"))}
        ends_by_id = {n.get(_qn("id")) for n in croot.iter(_qn("commentRangeEnd")) if n.get(_qn("id"))}
        for cid in sorted(starts_by_id - ends_by_id):
            closed = False
            for ref in croot.iter(_qn("commentReference")):
                if ref.get(_qn("id")) == cid:
                    ref_run = ref.getparent()
                    if ref_run is not None and ref_run.getparent() is not None:
                        p = ref_run.getparent()
                        idx = list(p).index(ref_run)
                        p.insert(idx, etree.Element(_qn("commentRangeEnd"), {_qn("id"): cid}))
                        closed = True
                        break
            if not closed:
                for n in list(croot.iter(_qn("commentRangeStart"))):
                    if n.get(_qn("id")) == cid and n.getparent() is not None:
                        n.getparent().remove(n)
        for cid in sorted(ends_by_id - starts_by_id):
            for n in list(croot.iter(_qn("commentRangeEnd"))):
                if n.get(_qn("id")) == cid and n.getparent() is not None:
                    n.getparent().remove(n)

    for part_name, croot in content_roots.items():
        if part_name != "word/document.xml":
            items[part_name] = etree.tostring(
                croot, xml_declaration=True, encoding="UTF-8", standalone=True
            )

    cleaned_aux_roots: Dict[str, etree._Element] = {}
    retained_comment_para_ids: Set[str] = set()
    if "word/comments.xml" in items:
        try:
            cxml = parse_xml_safe(items["word/comments.xml"], "word/comments.xml")
            changed = False
            for comment in list(cxml.findall(_qn("comment"))):
                cid = comment.get(_qn("id"))
                if cid is not None and cid not in retained_comment_refs:
                    cxml.remove(comment)
                    changed = True
                else:
                    for node in comment.iter():
                        for attr, val in node.attrib.items():
                            if attr.endswith("paraId") and val:
                                retained_comment_para_ids.add(val)
            if changed:
                items["word/comments.xml"] = etree.tostring(
                    cxml, xml_declaration=True, encoding="UTF-8", standalone=True
                )
            cleaned_aux_roots["word/comments.xml"] = cxml
        except Exception:
            pass

    for ext_name in ("word/commentsExtended.xml", "word/commentsIds.xml", "word/commentsExtensible.xml"):
        if ext_name in items:
            try:
                ex_root = parse_xml_safe(items[ext_name], ext_name)
                ex_changed = False
                for node in list(ex_root):
                    pid = ""
                    for attr, val in node.attrib.items():
                        if attr.endswith("paraId") and val:
                            pid = val
                            break
                    if pid and pid not in retained_comment_para_ids:
                        ex_root.remove(node)
                        ex_changed = True
                if ex_changed:
                    items[ext_name] = etree.tostring(
                        ex_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
            except Exception:
                pass

    for part_name, tag_name, kept_refs in (
        ("word/footnotes.xml", "footnote", retained_footnote_refs),
        ("word/endnotes.xml", "endnote", retained_endnote_refs),
    ):
        if part_name in items:
            try:
                nroot = parse_xml_safe(items[part_name], part_name)
                nchanged = False
                for entry in list(nroot.findall(_qn(tag_name))):
                    nid = entry.get(_qn("id"))
                    ntype = entry.get(_qn("type"))
                    is_special = bool(ntype) or nid in ("0", "-1")
                    if not is_special and nid is not None and nid not in kept_refs:
                        nroot.remove(entry)
                        nchanged = True
                if nchanged:
                    items[part_name] = etree.tostring(
                        nroot, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
                cleaned_aux_roots[part_name] = nroot
            except Exception:
                pass

    return cleaned_aux_roots


def _prune_rels_for_root(items: Dict[str, bytes], owner_part: str, owner_root) -> Set[str]:
    """清理指定 XML 部件 .rels 中不再被该部件引用的图片/超链接/页眉页脚等关系。"""
    rels_name = _rels_for_part(owner_part)
    if rels_name not in items or owner_root is None:
        return set()
    try:
        rels_root = parse_xml_safe(items[rels_name], rels_name)
    except Exception:
        return set()
    used_rids = _collect_rids(owner_root)
    dropped_targets: Set[str] = set()
    changed = False
    for rel in list(rels_root):
        rid = rel.get("Id") or ""
        rtype = rel.get("Type") or ""
        if rid in used_rids:
            continue
        if any(rtype.endswith(sfx) for sfx in _PRUNABLE_REL_SUFFIXES):
            if rel.get("TargetMode") != "External":
                target = _resolve_zip_rel_target(owner_part, rel.get("Target", ""))
                if target:
                    dropped_targets.add(target)
            rels_root.remove(rel)
            changed = True
    if changed:
        items[rels_name] = etree.tostring(
            rels_root, xml_declaration=True, encoding="UTF-8", standalone=True
        )
    return dropped_targets


def _prune_unreferenced_body_parts(items: Dict[str, bytes], root) -> None:
    """仅删除因正文清除而失联的文档关系与废页眉页脚部件。"""
    dropped_from_doc = _prune_rels_for_root(items, "word/document.xml", root)
    removed_parts: Set[str] = set()
    for target in dropped_from_doc:
        if re.fullmatch(r"word/(?:header|footer)\d+\.xml", target):
            items.pop(target, None)
            removed_parts.add(target)
            hf_rels = _rels_for_part(target)
            items.pop(hf_rels, None)
    _strip_content_type_overrides(items, removed_parts)


def _finalize_pruned_media(items: Dict[str, bytes], aux_roots: Dict[str, etree._Element]) -> None:
    """清理辅助部件的孤立 rels，并删除所有剩余关系都未引用的 word/media/* 文件。"""
    for owner_part, aroot in aux_roots.items():
        _prune_rels_for_root(items, owner_part, aroot)

    referenced_targets: Set[str] = set()
    for rels_name, data in items.items():
        if not rels_name.endswith(".rels"):
            continue
        try:
            rroot = parse_xml_safe(data, rels_name)
        except Exception:
            continue
        owner_part = _owner_part_from_rels(rels_name)
        for rel in rroot:
            if rel.get("TargetMode") == "External":
                continue
            target = _resolve_zip_rel_target(owner_part, rel.get("Target", ""))
            if target:
                referenced_targets.add(target)

    for name in list(items.keys()):
        if name.startswith("word/media/") and name not in referenced_targets:
            items.pop(name, None)


def default_body_start_index(
    children: Sequence,
    heading_style_map: Dict[str, int],
    *,
    allow_missing_headings: bool = False,
    paragraph_levels: Optional[Dict[int, int]] = None,
    retain_pre_title_body: bool = False,
) -> Tuple[Optional[int], Optional[int], str]:
    """统一计算默认正文起点与实际截断起点，供预览与 ``generate_template`` 共用。

    Returns:
        ``(start_idx, cut_idx, reason)``，其中 reason 为
        ``"first_heading1" | "fallback_heading" | "fallback_content" | "missing"``。
    """
    toc_indices = toc_element_indices(children)
    reason = "first_heading1"
    start_idx = _find_first_heading1(
        list(children),
        heading_style_map,
        paragraph_levels=paragraph_levels,
        exclude_indices=toc_indices,
    )
    if start_idx is None:
        if allow_missing_headings:
            start_idx = _find_first_heading(
                list(children),
                heading_style_map,
                paragraph_levels=paragraph_levels,
                exclude_indices=toc_indices,
            )
            if start_idx is not None:
                reason = "fallback_heading"
            else:
                start_idx = _find_first_content(list(children), exclude_indices=toc_indices)
                reason = "fallback_content"
        else:
            return None, None, "missing"

    cut_idx = start_idx
    if (
        retain_pre_title_body
        and start_idx is not None
        and start_idx > 0
        and _has_meaningful_content(children[:start_idx])
    ):
        pre_body_start = _find_pre_title_body_start(list(children), start_idx)
        if pre_body_start < start_idx:
            cut_idx = pre_body_start
    return start_idx, cut_idx, reason


def generate_template(
    source_docx: Union[str, Path],
    target_template: Union[str, Path],
    heading_style_map: Optional[Dict[str, int]] = None,
    allow_missing_headings: bool = False,
    paragraph_levels: Optional[Dict[int, int]] = None,
    split_policy: Optional[SplitPolicy] = None,
    retain_pre_title_body: bool = False,
    cut_start_index: Optional[int] = None,
    clean_auxiliary: bool = True,
    prune_unreferenced_media: bool = False,
) -> TemplateMeta:
    """从源 DOCX 生成项目模板（任务 4.1）。

    复制源文件到 ``target_template``，删除自 ``cut_start_index``（默认首个
    非目录 Heading 1）起的正文可变内容，收集并保留截断点所属节属性，清理
    旧目录缓存与清除区孤立辅助部件。源文件永不被修改。
    """
    src = Path(source_docx)
    out = Path(target_template)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(src), str(out))

    with read_docx_package(out) as package:
        names = package.names
        document_xml = package.read("word/document.xml")
        styles_xml = package.read("word/styles.xml") if "word/styles.xml" in names else b""
        rels_name = "word/_rels/document.xml.rels"
        has_rels = rels_name in names
        rels_xml = package.read(rels_name) if has_rels else b""

    root = parse_xml_safe(document_xml, "word/document.xml")
    body = root.find(_qn("body"))
    if body is None:
        raise ValueError("源文档 document.xml 缺少 w:body，无法生成模板。")
    children = normalize_template_body(body)

    user_heading_map: Optional[Dict[str, int]] = None
    if heading_style_map is None:
        heading_style_map = _parse_heading_styles(styles_xml)
    else:
        user_heading_map = dict(heading_style_map)
        heading_style_map = dict(heading_style_map)
    if not heading_style_map:
        heading_style_map = {'Heading{0}'.format(i): i for i in range(1, 7)}
    body_style = _find_body_style(styles_xml)

    # 构建时实际写入的 styleId（级别 -> styleId）：按源文档的真实使用情况
    # 消解同级多候选冲突，用户显式映射优先。heading_style_map 是识别映射，
    # 刻意保留同级全部候选供 _find_first_heading1 使用。
    decisions = resolve_heading_styles_from_xml(styles_xml, usage=heading_style_usage(root))
    if user_heading_map:
        for style_id, level in user_heading_map.items():
            decisions[int(level)] = style_id
    used_styles = set(decisions.values())
    for lvl in range(1, 7):
        if lvl not in decisions:
            cand = 'Heading{0}'.format(lvl)
            if cand not in used_styles:
                decisions[lvl] = cand
                used_styles.add(cand)
            else:
                for i in range(1, 10):
                    alt = 'Heading{0}'.format(i)
                    if alt not in used_styles:
                        decisions[lvl] = alt
                        used_styles.add(alt)
                        break

    active_policy = SplitPolicy.from_dict(split_policy) if isinstance(split_policy, dict) else split_policy
    if paragraph_levels is None and active_policy is not None and active_policy.enable_heuristic_rules:
        matches = recognize_document_headings(
            {"word/document.xml": document_xml, "word/styles.xml": styles_xml},
            heading_style_map,
            policy=active_policy,
        )
        paragraph_levels = build_paragraph_level_map(matches)

    if cut_start_index is not None:
        if cut_start_index < 0 or cut_start_index > len(children):
            raise ValueError(f"截断起始位置越界：{cut_start_index}（有效范围 0..{len(children)}）")
        start_idx = cut_start_index
        cut_idx = cut_start_index
    else:
        start_idx, cut_idx, reason = default_body_start_index(
            children,
            heading_style_map,
            allow_missing_headings=allow_missing_headings,
            paragraph_levels=paragraph_levels,
            retain_pre_title_body=retain_pre_title_body,
        )
        if start_idx is None or cut_idx is None:
            raise ValueError("源文档未找到第一个 Heading 1，无法确定正文起点。")
        if reason == "fallback_heading" and not user_heading_map:
            first_lvl = (
                (paragraph_levels or {}).get(start_idx)
                or _para_level(children[start_idx], heading_style_map)
            )
            if first_lvl and first_lvl > 1:
                offset = first_lvl - 1
                decisions = {
                    max(1, lvl - offset): sid
                    for lvl, sid in decisions.items()
                    if lvl >= first_lvl
                }
                for lvl in range(1, 7):
                    if lvl not in decisions:
                        decisions[lvl] = 'Heading{0}'.format(lvl)

    # 先收集 cut_idx 所在节的有效 sectPr，再删除 cut_idx 起的正文内容
    effective_sect_pr, is_body_direct_sect = _collect_effective_section_after_cut(children, cut_idx)
    for el in children[cut_idx:]:
        if _local_tag(el) == "sectPr":
            continue
        body.remove(el)
    if effective_sect_pr is not None and not is_body_direct_sect:
        for trailing_sect in list(body.findall(_qn("sectPr"))):
            body.remove(trailing_sect)
        body.append(effective_sect_pr)

    _clear_toc_caches(root)

    with zipfile.ZipFile(str(out), "r") as z:
        items = {n: z.read(n) for n in z.namelist()}
    if has_rels:
        items[rels_name] = rels_xml
    if prune_unreferenced_media:
        _prune_unreferenced_body_parts(items, root)
    aux_roots: Dict[str, etree._Element] = {}
    if clean_auxiliary:
        aux_roots = _clean_auxiliary_parts(items, root)
    if prune_unreferenced_media:
        _finalize_pruned_media(items, aux_roots)

    new_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    items["word/document.xml"] = new_xml
    with zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in items.items():
            z.writestr(n, data)

    return TemplateMeta(
        heading_styles=dict(heading_style_map),
        body_style=body_style,
        body_start_index=cut_idx,
        heading_style_decisions=dict(decisions),
    )


def _parse_heading_styles(styles_xml: bytes) -> Dict[str, int]:
    """从 styles.xml 建立 styleId -> Heading 级别（1~6）识别映射。

    实现统一在 :mod:`doc_tool.domain.ooxml`（全仓库唯一事实源），此薄壳仅为
    兼容既有调用方与测试的导入路径。
    """
    return parse_heading_styles(styles_xml)


def _find_body_style(styles_xml: bytes) -> str:
    """定位正文（Normal）样式的 styleId，找不到时返回空字符串。"""
    if not styles_xml:
        return ""
    sroot = parse_xml_safe(styles_xml, "word/styles.xml")
    default_style = ""
    for style in sroot.iter(_qn("style")):
        if style.get(_qn("type")) != "paragraph":
            continue
        style_id = style.get(_qn("styleId")) or ""
        if not style_id:
            continue
        if style.get(_qn("default")) == "1":
            default_style = style_id
        name_elem = style.find(_qn("name"))
        name_val = (name_elem.get(_qn("val")) or "").strip() if name_elem is not None else ""
        if name_val.lower() in ("normal", "正文") or style_id.lower() in ("normal", "正文"):
            return style_id
    return default_style


def _para_level(el, heading_style_map: Dict[str, int], offset: int = 0) -> Optional[int]:
    st = _para_style(el)
    lvl = heading_style_map.get(st) if st else None
    if lvl is None and st:
        lvl = infer_heading_level_from_style_id(st)
    if lvl is None:
        pPr = el.find(_qn('pPr'))
        if pPr is not None:
            otl = pPr.find(_qn('outlineLvl'))
            if otl is not None:
                try:
                    val = int(otl.get(_qn('val'), '-1'))
                    if 0 <= val <= 5:
                        lvl = val + 1
                except (ValueError, TypeError):
                    pass
    if lvl is not None and offset > 0:
        lvl = max(1, lvl - offset)
    return lvl


def _find_first_heading1(
    children: List,
    heading_style_map: Dict[str, int],
    paragraph_levels: Optional[Dict[int, int]] = None,
    exclude_indices: Optional[Set[int]] = None,
) -> Optional[int]:
    skip = toc_element_indices(children) if exclude_indices is None else exclude_indices
    for i, el in enumerate(children):
        if i in skip or _local_tag(el) != 'p':
            continue
        lvl = (paragraph_levels or {}).get(i) if paragraph_levels else None
        if lvl is None:
            lvl = _para_level(el, heading_style_map)
        if lvl == 1:
            if _para_text(el).strip() or _para_has_image(el):
                return i
    return None


def _find_first_heading(
    children: List,
    heading_style_map: Dict[str, int],
    paragraph_levels: Optional[Dict[int, int]] = None,
    exclude_indices: Optional[Set[int]] = None,
) -> Optional[int]:
    skip = toc_element_indices(children) if exclude_indices is None else exclude_indices
    for i, el in enumerate(children):
        if i in skip or _local_tag(el) != 'p':
            continue
        lvl = (paragraph_levels or {}).get(i) if paragraph_levels else None
        if lvl is None:
            lvl = _para_level(el, heading_style_map)
        if lvl is not None:
            if _para_text(el).strip() or _para_has_image(el):
                return i
    return None


def _find_first_content(children: List, exclude_indices: Optional[Set[int]] = None) -> int:
    skip = toc_element_indices(children) if exclude_indices is None else exclude_indices
    for i, el in enumerate(children):
        if i in skip:
            continue
        local = _local_tag(el)
        if local == "tbl":
            return i
        if local == "p":
            if _para_text(el).strip() or _para_has_image(el):
                return i
    return 0


# --- 4.2 正文/资源提取 ---


@dataclass
class ExtractionResult:
    """内容提取结果。"""

    document_type: str
    chapter_count: int
    image_count: int
    table_count: int
    simple_table_count: int = 0
    complex_table_count: int = 0
    chapters: List[Dict] = field(default_factory=list)
    image_map: List[Dict] = field(default_factory=list)
    table_map: List[Dict] = field(default_factory=list)
    #: 暂不支持对象（公式/脚注/文本框/OLE/批注）的逐段落事实（CORE 3.2）。
    unsupported_map: List[Dict] = field(default_factory=list)


def extract_content(
    source_docx: Union[str, Path],
    content_dir: Union[str, Path],
    images_dir: Union[str, Path],
    tables_dir: Union[str, Path],
    document_type: str,
    heading_style_map: Optional[Dict[str, int]] = None,
    allow_missing_headings: bool = False,
    retain_pre_title_body: bool = False,
    pre_title_title: str = "前言",
    paragraph_levels: Optional[Dict[int, int]] = None,
    split_policy: Optional[SplitPolicy] = None,
    smart_extract: bool = True,
    emit_complex_table_proxy: bool = True,
) -> ExtractionResult:
    """从源 DOCX 提取正文 Markdown、图片与复杂表格（任务 4.2）。

    按源文档顺序遍历自第一个 Heading 1 起的正文，生成按一级章节拆分的 Markdown
    文件、图片文件与复杂表格 OOXML 资源，以及 ``image-map.yml``、
    ``table-map.yml`` 和 ``_meta.yml``。不依赖固定文件名，所有输出写入调用方
    提供的暂存目录。

    Args:
        source_docx: 源 DOCX 路径。
        content_dir: 暂存内容输出目录（章节 Markdown 根）。
        images_dir: 暂存图片输出目录。
        tables_dir: 暂存复杂表格 XML 输出目录。
        document_type: 文档类型（general/requirement/design），用于资源映射前缀。
        heading_style_map: 可选的用户样式映射覆盖（styleId -> 级别 1~6）；
            传入时不自行解析 styles.xml，标题识别直接使用该映射。
        retain_pre_title_body: 为 True 时把第一个标题之前的正文作为
            ``pre_title_title`` 章节保留（默认 False，保持旧行为不变，由导入
            计划在“明确范围”内显式开启，避免默认复制底模封面）。

    Returns:
        提取结果统计。
    """
    src = Path(source_docx)
    content_dir = Path(content_dir)
    images_dir = Path(images_dir)
    tables_dir = Path(tables_dir)
    content_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    tables_dir.mkdir(parents=True, exist_ok=True)

    with read_docx_package(src) as package:
        names = package.names
        document_xml = package.read("word/document.xml")
        styles_xml = package.read("word/styles.xml") if "word/styles.xml" in names else b""
        rels_xml = package.read("word/_rels/document.xml.rels")
        media_files = {n: package.read(n) for n in names if n.startswith("word/media/")}

    root = parse_xml_safe(document_xml, "word/document.xml")
    body = root.find(_qn("body"))

    if heading_style_map is None:
        heading_style_map = _parse_heading_styles(styles_xml)
    else:
        heading_style_map = dict(heading_style_map)
    rel_map = _parse_rel_map(rels_xml)
    rel_url_map = {
        rid: info.get("target", "")
        for rid, info in rel_map.items()
        if isinstance(info, dict) and info.get("target")
    }

    active_policy = SplitPolicy.from_dict(split_policy) if isinstance(split_policy, dict) else split_policy
    if paragraph_levels is None and active_policy is not None and active_policy.enable_heuristic_rules:
        matches = recognize_document_headings(
            {"word/document.xml": document_xml, "word/styles.xml": styles_xml},
            heading_style_map,
            policy=active_policy,
        )
        paragraph_levels = build_paragraph_level_map(matches)

    children = list(body)
    offset = 0
    start_idx = _find_first_heading1(children, heading_style_map, paragraph_levels=paragraph_levels)
    if start_idx is None:
        if allow_missing_headings:
            start_idx = _find_first_heading(children, heading_style_map, paragraph_levels=paragraph_levels)
            if start_idx is not None:
                first_lvl = (
                    (paragraph_levels or {}).get(start_idx)
                    or _para_level(children[start_idx], heading_style_map)
                )
                if first_lvl and first_lvl > 1:
                    offset = first_lvl - 1
            if start_idx is None:
                start_idx = _find_first_content(children)
        else:
            raise ValueError("源文档未找到第一个 Heading 1，无法确定正文起点。")

    # 标题前正文：仅在计划明确要求时保留，并作为独立章节而非并入首章。
    pre_title_chapter: Optional[str] = None
    if retain_pre_title_body and start_idx is not None and start_idx > 0:
        if _has_meaningful_content(children[:start_idx]):
            pre_body_start = _find_pre_title_body_start(children, start_idx)
            if pre_body_start < start_idx:
                pre_title_chapter = pre_title_title
                start_idx = pre_body_start

    img_map: List[Dict] = []
    tbl_map: List[Dict] = []
    img_counter = 0
    tbl_counter = 0
    chapter_order: List[Dict] = []

    cur_chapter: Optional[str] = None
    cur_file: Optional[Path] = None
    cur_lines: Optional[List[str]] = None

    unsupported_map: List[Dict] = []
    for element_index, el in enumerate(children):
        if element_index < start_idx:
            continue
        tag = _local_tag(el)
        if tag == "sectPr":
            continue
        if tag == "p":
            st = _para_style(el)
            txt = _para_text(el)
            raw_txt = _para_text_raw(el)
            lvl = (paragraph_levels or {}).get(element_index) if paragraph_levels else None
            if lvl is not None and offset > 0:
                lvl = max(1, lvl - offset)
            if lvl is None:
                lvl = _para_level(el, heading_style_map, offset=offset)
            if (
                lvl is not None
                and active_policy is not None
                and active_policy.numbering_mode == NUMBERING_PRESERVE_SEMANTIC
                and txt
            ):
                txt = strip_heading_prefix(txt, mode=NUMBERING_PRESERVE_SEMANTIC)
            has_img = _para_has_image(el)

            if lvl == 1:
                if not txt and not has_img:
                    continue
                if cur_file is not None and cur_lines is not None:
                    _write_chapter(cur_file, cur_lines, smart_extract=smart_extract)
                cur_chapter = re.sub(r"\r\n|\r|\n", " ", txt) or "正文"
                fname = "{0:02d}-{1}.md".format(len(chapter_order) + 1, _safe_name(cur_chapter))
                cur_file = content_dir / fname
                cur_lines = []
                chapter_order.append({"chapter": cur_chapter, "file": fname})
                cur_lines.append("# " + cur_chapter)
                cur_lines.append("")
                if has_img:
                    img_counter, img_map = _emit_images(
                        el, rel_map, media_files, images_dir,
                        img_counter, img_map, cur_chapter, document_type, cur_lines,
                    )
                _emit_unsupported(
                    el, txt, cur_chapter, element_index, cur_lines, unsupported_map, 1,
                )
                continue
            if cur_file is None:
                pre_title_objects = _unsupported_features(el)
                if txt or has_img or pre_title_objects:
                    cur_chapter = pre_title_chapter or "正文"
                    pre_title_chapter = None
                    fname = "{0:02d}-{1}.md".format(len(chapter_order) + 1, _safe_name(cur_chapter))
                    cur_file = content_dir / fname
                    cur_lines = ["# " + cur_chapter, ""]
                    chapter_order.append({"chapter": cur_chapter, "file": fname})
                else:
                    continue

            if lvl and 2 <= lvl <= 6:
                if not txt and not has_img:
                    continue
                if txt:
                    cur_lines.append("#" * lvl + " " + re.sub(r"\r\n|\r|\n", "<br>", txt))
                    cur_lines.append("")
                if has_img:
                    img_counter, img_map = _emit_images(
                        el, rel_map, media_files, images_dir,
                        img_counter, img_map, cur_chapter, document_type, cur_lines,
                    )
            elif has_img:
                # 同一段落同时含文本和图片时，至少保留全部业务文本；图片仍按
                # 源段落中的关系顺序紧随其后，禁止因 ``elif`` 静默丢掉文本。
                para_line = len(cur_lines) + 1
                if txt:
                    _emit_paragraph(
                        el, txt, cur_lines, raw_txt,
                        rel_url_map=rel_url_map, smart_extract=smart_extract,
                    )
                    cur_lines.append("")
                img_counter, img_map = _emit_images(
                    el, rel_map, media_files, images_dir,
                    img_counter, img_map, cur_chapter, document_type, cur_lines,
                )
                _emit_unsupported(
                    el, txt, cur_chapter, element_index, cur_lines, unsupported_map, para_line,
                )
            elif txt == "":
                if cur_lines and cur_lines[-1] != "<EMPTY_PAR/>":
                    cur_lines.append("<EMPTY_PAR/>")
                # 空文本段落里也可能只有暂不支持对象（如无文本的文本框）：
                # 这里同样记录事实并在需要时插入可见占位（CORE 3.2）。
                _emit_unsupported(el, txt, cur_chapter, element_index, cur_lines, unsupported_map)
            else:
                para_line = len(cur_lines) + 1
                _emit_paragraph(
                    el, txt, cur_lines, raw_txt,
                    rel_url_map=rel_url_map, smart_extract=smart_extract,
                )
                cur_lines.append("")
                _emit_unsupported(
                    el, txt, cur_chapter, element_index, cur_lines, unsupported_map, para_line,
                )
        elif tag == "tbl":
            if cur_file is None:
                cur_chapter = pre_title_chapter or "正文"
                pre_title_chapter = None
                fname = "{0:02d}-{1}.md".format(len(chapter_order) + 1, _safe_name(cur_chapter))
                cur_file = content_dir / fname
                cur_lines = ["# " + cur_chapter, ""]
                chapter_order.append({"chapter": cur_chapter, "file": fname})
            tbl_counter, tbl_map, cur_lines = _emit_table(
                el, tables_dir, tbl_counter, tbl_map,
                cur_chapter, document_type, cur_lines,
                emit_complex_table_proxy=emit_complex_table_proxy,
            )

    if cur_file is not None and cur_lines is not None:
        _write_chapter(cur_file, cur_lines, smart_extract=smart_extract)

    # 写资源映射与元数据
    _write_yaml(content_dir.parent.parent / "assets" / document_type / "image-map.yml",
                {"document": document_type, "count": len(img_map), "images": img_map})
    _write_yaml(content_dir.parent.parent / "assets" / document_type / "table-map.yml",
                {"document": document_type, "count": len(tbl_map), "tables": tbl_map})
    _write_yaml(content_dir / "_meta.yml",
                {"document": document_type, "chapters": chapter_order})

    return ExtractionResult(
        document_type=document_type,
        chapter_count=len(chapter_order),
        image_count=img_counter,
        table_count=tbl_counter,
        simple_table_count=sum(1 for t in tbl_map if t["kind"] == "markdown"),
        complex_table_count=sum(1 for t in tbl_map if t["kind"] == "xml"),
        chapters=chapter_order,
        image_map=img_map,
        table_map=tbl_map,
        unsupported_map=unsupported_map,
    )


def _parse_rel_map(rels_xml: bytes) -> Dict[str, Dict[str, str]]:
    rroot = parse_xml_safe(rels_xml, "word/_rels/document.xml.rels")
    rel_map: Dict[str, Dict[str, str]] = {}
    for rel in rroot:
        rid = rel.get("Id")
        target = rel.get("Target")
        rtype = rel.get("Type", "")
        target_mode = rel.get("TargetMode", "")
        if rid and target:
            rel_map[rid] = {
                "target": target,
                "type": rtype,
                "targetMode": target_mode,
            }
    return rel_map


def _para_style(p) -> Optional[str]:
    pPr = p.find(_qn("pPr"))
    if pPr is None:
        return None
    pStyle = pPr.find(_qn("pStyle"))
    if pStyle is None:
        return None
    return pStyle.get(_qn("val"))


def _para_text(p) -> str:
    return _para_text_raw(p).strip()


def _para_text_raw(p) -> str:
    """段落原始文本（保留前导缩进/制表符）：代码与预格式文本的身份信息。

    ``_para_text`` 仍返回 strip 后的文本，供标题判定、空段落判定与样式识别使用；
    正文落盘时用本函数的「仅去掉行尾空白」版本，避免把代码缩进当作噪声清掉
    （MAIN-A 1.1：代码缩进与文字含义同属读回事实）。
    """
    parts: List[str] = []
    for node in p.iter():
        tag = _local_tag(node)
        if tag == "t":
            parts.append(node.text or "")
        elif tag == "tab":
            parts.append("\t")
        elif tag in ("br", "cr"):
            parts.append("\n")
    return "".join(parts)


def _para_has_image(p) -> bool:
    return bool(_para_image_info(p))


def _para_image_info(p) -> List[Dict]:
    infos: List[Dict] = []
    for blip in p.iter(A + "blip"):
        rid = blip.get(R + "embed") or blip.get(R + "link")
        if not rid:
            continue
        info: Dict = {"rid": rid, "cx": None, "cy": None}
        ext = blip.getparent().getparent().find(WP + "extent")
        if ext is None:
            node = blip
            while node is not None:
                e = node.find(WP + "extent")
                if e is not None:
                    ext = e
                    break
                node = node.getparent()
        if ext is not None:
            cx_val = ext.get("cx")
            cy_val = ext.get("cy")
            try:
                info["cx"] = int(cx_val) if cx_val is not None else None
            except (ValueError, TypeError):
                info["cx"] = None
            try:
                info["cy"] = int(cy_val) if cy_val is not None else None
            except (ValueError, TypeError):
                info["cy"] = None
        infos.append(info)
    # 旧版 Word/VML 图片：<v:imagedata r:id="..."/>。
    for node in p.iter():
        if etree.QName(node).localname != "imagedata":
            continue
        rid = node.get(R + "id")
        if rid:
            infos.append({"rid": rid, "cx": None, "cy": None})
    return infos


def _has_meaningful_content(children) -> bool:
    """判断给定正文元素里是否有可读内容（文本/图片/表格/暂不支持对象）。

    只含文本框/OLE 等暂不支持对象的段落同样“有意义”：若不算数，标题前这类段落会在
    ``start_idx`` 选择时被整段跳过，既没有事实记录也没有正文占位（复核发现）。
    """
    for el in children or ():
        tag = _local_tag(el)
        if tag == "p":
            if _para_text(el).strip() or _para_has_image(el) or _unsupported_features(el):
                return True
        elif tag == "tbl":
            return True
    return False


def _emit_images(
    el, rel_map, media_files, images_dir, img_counter, img_map,
    cur_chapter, document_type, cur_lines,
):
    image_infos = _para_image_info(el)
    if not image_infos:
        return img_counter, img_map
    for info in image_infos:
        # MAIN-A 1.2：记录图片/占位在章节里的落地行，结果页「定位」才能落到真实位置。
        line_no = len(cur_lines) + 1
        relation = rel_map.get(info["rid"])
        if relation is None:
            # 关系缺失：正文保留可见占位，位置可定位（CORE 2.4/C 3.2）。
            img_map.append({
                "original_rid": info["rid"],
                "file": "",
                "chapter": cur_chapter or "",
                "source_index": img_counter + 1,
                "width_px": None,
                "height_px": None,
                "missing": True,
                "target": "",
                "source_part": "word/document.xml",
                "line": line_no,
                "marker": _placeholder_marker("图片", info["rid"]),
            })
            cur_lines.append(_placeholder_marker("图片", info["rid"]))
            cur_lines.append("")
            continue
        target = relation.get("target", "")
        if relation.get("targetMode", "").lower() == "external" or target.lstrip().lower().startswith(
            ("http://", "https://", "file:", "ftp://")
        ):
            cur_lines.append("![图片]({0})".format(target))
            cur_lines.append("")
            continue
        norm_t = target.replace(chr(92), "/")
        if norm_t.startswith("/"):
            media_key = posixpath.normpath(norm_t).lstrip("/")
        elif norm_t.startswith("word/"):
            media_key = posixpath.normpath(norm_t)
        else:
            media_key = posixpath.normpath(posixpath.join("word", norm_t)).lstrip("/")
        if media_key not in media_files:
            if "word/" + media_key in media_files:
                media_key = "word/" + media_key
            elif media_key.startswith("word/") and media_key[5:] in media_files:
                media_key = media_key[5:]
            else:
                # 包内资源缺失：占位可见、可定位，不静默丢图。
                img_map.append({
                    "original_rid": info["rid"],
                    "file": "",
                    "chapter": cur_chapter or "",
                    "source_index": img_counter + 1,
                    "width_px": None,
                    "height_px": None,
                    "missing": True,
                    "target": target,
                    "source_part": "word/document.xml",
                    "line": line_no,
                    "marker": _placeholder_marker("图片", target),
                })
                cur_lines.append(_placeholder_marker("图片", target))
                cur_lines.append("")
                continue
        img_counter += 1
        media_data = media_files[media_key]
        ext = os.path.splitext(media_key)[1].lstrip(".") or "png"
        img_name = "img_{0:04d}.{1}".format(img_counter, ext)
        (images_dir / img_name).write_bytes(media_data)
        w_px = round((info["cx"] or 0) / 9525) if info["cx"] else None
        h_px = round((info["cy"] or 0) / 9525) if info["cy"] else None
        rel_img = "images/" + img_name
        if w_px and h_px:
            cur_lines.append("![{0}]({1} ={2}x{3})".format(_safe_alt(img_name), rel_img, w_px, h_px))
        else:
            cur_lines.append("![{0}]({1})".format(_safe_alt(img_name), rel_img))
        cur_lines.append("")
        img_map.append({
            "original_rid": info["rid"],
            "file": document_type + "/images/" + img_name,
            "chapter": cur_chapter or "",
            "source_index": img_counter,
            "width_px": w_px,
            "height_px": h_px,
            "line": line_no,
        })
    return img_counter, img_map


#: 暂不支持对象的检测规则：元素本地名 → (feature, 中文标签)。
_UNSUPPORTED_RULES = (
    (("oMath", "oMathPara"), "formula", "公式"),
    (("footnoteReference", "endnoteReference"), "footnote", "脚注"),
    (("txbxContent", "textbox"), "textbox", "文本框"),
    (("object", "OLEObject"), "ole", "嵌入对象"),
    (("commentReference",), "comment", "批注"),
)


def _unsupported_features(el) -> List[str]:
    """返回本段落里出现的暂不支持对象标签（去重、稳定顺序）。"""
    labels: List[str] = []
    for node in el.iter():
        local = etree.QName(node).localname
        for locals_, feature, label in _UNSUPPORTED_RULES:
            if local in locals_ and (feature, label) not in labels:
                labels.append((feature, label))
    return labels


def _emit_unsupported(
    el, txt, cur_chapter, source_index, cur_lines, unsupported_map, text_line=None,
) -> None:
    """正文可见占位 + 事实记录（CORE 3.2）。

    - 段落里提取到了文本（如 OMML/文本框文本已降级为纯文本）→ 记为“文本降级（可编辑）”，
      不插入占位，避免正文出现重复提示；
    - 没有提取到文本 → 插入可见占位，并记录章节与元素序号，结果页可定位、可替换。
    """
    labels = _unsupported_features(el)
    if not labels:
        return
    sample = "body[{0}]".format(source_index)
    paragraph_text = bool(str(txt or "").strip())
    for feature, label in labels:
        # 公式（OMML m:t）与文本框（w:txbxContent 的 w:t）的文本会随段落一起被提取；
        # 脚注/尾注/批注的正文在独立部件里，OLE 对象也不是文本——这些一律按原件留存 + 占位，
        # 不能因为“同段还有别的文字”就宣称文本降级（复核发现）。
        degradable = feature in ("formula", "textbox")
        has_text = bool(paragraph_text and degradable)
        # MAIN-A 1.2：文本降级记录正文行；占位记录即将写入的占位行。
        line_no = (text_line or len(cur_lines)) if has_text else len(cur_lines) + 1
        unsupported_map.append({
            "feature": feature,
            "label": label,
            "chapter": cur_chapter or "",
            "source_index": source_index,
            "sample": sample,
            "source_part": "word/document.xml",
            "handling": "text-degraded" if has_text else "placeholder",
            "has_text": has_text,
            "line": line_no,
            "text": str(txt or "").strip(),
            "marker": "" if has_text else _placeholder_marker(label, sample),
        })
        if not has_text:
            cur_lines.append(_placeholder_marker(label, sample))
            cur_lines.append("")


def _placeholder_marker(feature: str, source: str) -> str:
    """正文占位标记；与 ``placeholder_text`` 同一前缀，便于导出/源码包识别。"""
    from doc_tool.application.intake_contract import placeholder_text

    return placeholder_text(feature, source)


_CODE_LINE_TAG = "<!-- SMART_CODE_LINE -->"


def _emit_paragraph(
    el,
    txt,
    cur_lines,
    raw: Optional[str] = None,
    rel_url_map: Optional[Dict[str, str]] = None,
    smart_extract: bool = True,
) -> None:
    """写入正文段落；``raw`` 给出未 strip 的原文，用于保留代码缩进。

    ``txt`` 仍参与项目符号/编号识别与空段落判定；只有「确有前导空白」时才改用
    ``raw``，普通段落行为完全不变（避免把偶然的尾随空格写进正文）。
    """
    txt = re.sub(r"\r\n|\r|\n", "<br>", txt)
    numPr = el.find(_qn("pPr") + "/" + _qn("numPr"))
    is_bullet = numPr is not None or (
        txt and txt[0] in "\uF0B7\uF0A7\uF0D8\u2022\u25CF\u25A0\u25AA\u00B7\u2023\u2043\uf0d8\uF0B2\uF0A0"
    )
    if is_bullet:
        ilvl = 0
        if numPr is not None:
            ilvl_el = numPr.find(_qn("ilvl"))
            if ilvl_el is not None:
                try:
                    ilvl = int(ilvl_el.get(_qn("val"), "0"))
                except (ValueError, TypeError):
                    ilvl = 0
        indent = "  " * ilvl
        txt_clean = re.sub(
            r"^[\uF0B7\uF0A7\uF0D8\u2022\u25CF\u25A0\u25AA\u00B7\u2023\u2043\uf0d8\uF0B2\uF0A0]+[\s\u3000]*",
            "", txt)
        m_num = re.match(r"^(\d{1,3})[.、．]\s*", txt_clean)
        if m_num:
            cur_lines.append("{0}{1}. {2}".format(indent, m_num.group(1), txt_clean[m_num.end():]))
        else:
            cur_lines.append(indent + "- " + txt_clean)
    else:
        if smart_extract and not _unsupported_features(el) and is_code_like_paragraph(el):
            code_line = raw.rstrip("\r\n") if (raw is not None and raw.strip()) else txt
            code_line = re.sub(r"\r\n|\r|\n", "\n", code_line)
            cur_lines.append(_CODE_LINE_TAG + code_line)
            return
        pf = _para_fmt_marker(el)
        if pf:
            cur_lines.append(pf)
        body = txt
        if raw is not None and raw.strip():
            candidate = re.sub(r"\r\n|\r|\n", "<br>", raw.rstrip())
            if candidate.lstrip() != candidate:
                body = candidate
        if smart_extract and body == txt and not _unsupported_features(el):
            rich = extract_paragraph_smart_text(el, rel_url_map, smart_inline=True)
            if rich and rich.strip():
                body = rich.strip()
        cur_lines.append(body)


def _para_fmt_marker(el) -> Optional[str]:
    pPr = el.find(_qn("pPr"))
    if pPr is None:
        return None
    parts: List[str] = []
    sp = pPr.find(_qn("spacing"))
    if sp is not None:
        for attr, key in ((qn_attr("line"), "line"), (qn_attr("lineRule"), "lr"),
                          (qn_attr("before"), "b"), (qn_attr("after"), "a")):
            v = sp.get(attr)
            if v is not None:
                parts.append("{0}={1}".format(key, v))
    ind = pPr.find(_qn("ind"))
    if ind is not None:
        for attr, key in ((qn_attr("firstLine"), "first"), (qn_attr("left"), "left"),
                          (qn_attr("hanging"), "hang"), (qn_attr("right"), "right")):
            v = ind.get(attr)
            if v is not None and v not in ("0",):
                parts.append("{0}={1}".format(key, v))
    if not parts:
        return None
    return "<!-- P:" + ";".join(parts) + " -->"


def qn_attr(tag: str) -> str:
    return _qn(tag)


def _normalize_standard_table_style(
    el,
    document_type: str,
    style: Optional[str],
    widths: List[int],
    tw_type: str,
    tw_w: int,
    trh: Optional[str],
    fm: Dict,
) -> Tuple[Optional[str], List[int], str, int, Optional[str], Dict]:
    """智能对齐标准文档表格规范：

    1. 两列功能卡片表（含“功能编号/用户需求编号/功能描述/模块名称”等）：
       自动套用标准功能卡片表样式（style=43/45，tw=9859，cols=1810,8049）。
    2. 五列需求验收表（“需求标识/描述/数据类型/输入限制/验收标准”）：
       自动套用标准 5 列验收表样式（cols=1792,1665,1620,2303,2474）。
    3. 兜底补齐：若列宽缺失（如 Word 省略 tblGrid），由单元格宽度或等分宽度自动补齐，
       避免生成无效的 ``cols=``。
    """
    rows_text: List[List[str]] = []
    for tr in el.findall(_qn("tr")):
        row: List[str] = []
        for tc in tr.findall(_qn("tc")):
            cell_txt = "".join(_para_text(p) for p in tc.findall(_qn("p"))).strip()
            row.append(cell_txt)
        if row:
            rows_text.append(row)

    if not rows_text:
        return style, widths, tw_type, tw_w, trh, fm

    max_cols = max(len(r) for r in rows_text)

    # 1. 判定两列功能卡片表：必须命中“功能编号/需求编号”等表头，或至少命中两个特征词；
    #    仅含“输入/输出/业务规则”等泛化词的两列表格不再误套标准功能卡片样式。
    if max_cols == 2 and len(rows_text) >= 1:
        first_col_texts = [r[0] for r in rows_text if len(r) >= 1]
        feature_keywords = (
            "功能编号", "用户需求编号", "功能描述", "功能名称", "模块编号",
            "模块名称", "设计编号", "关联设计编号", "业务规则", "前置条件",
            "后置条件", "输入", "输出", "处理流程", "算法说明",
        )
        feature_header_markers = (
            "功能编号", "用户需求编号", "模块编号", "设计编号", "关联设计编号",
        )
        has_feature_header = bool(first_col_texts) and any(
            marker in first_col_texts[0] for marker in feature_header_markers
        )
        matched_keywords = {
            kw
            for kw in feature_keywords
            for cell in first_col_texts
            if kw in cell
        }
        is_feature_table = has_feature_header or len(matched_keywords) >= 2
        if is_feature_table:
            generic_styles = ("", "TableGrid", "NormalTable", "TableNormal", "None", "a3")
            if style is None or style in generic_styles:
                style = "45" if document_type == "design" else "43"
            widths = [1810, 8049]
            tw_type = "dxa"
            tw_w = 9859
            trh = trh or "553"
            if fm.get("cm") is None:
                fm["cm"] = ("0", "108", "0", "108")
            if fm.get("ind") is None:
                fm["ind"] = ("0", "dxa")
            if fm.get("lay") is None:
                fm["lay"] = "autofit"
            if fm.get("bd") is None:
                fm["bd"] = "single:auto:4:0"
            if fm.get("va") is None:
                fm["va"] = "center"
            return style, widths, tw_type, tw_w, trh, fm

    # 2. 判定五列需求验收表
    if max_cols == 5 and len(rows_text) >= 1:
        header = [c.strip() for c in rows_text[0]]
        if "需求标识" in header[0] and ("描述" in header[1] or "验收标准" in header[-1]):
            generic_styles = ("", "TableGrid", "NormalTable", "TableNormal", "None", "a3")
            if style is None or style in generic_styles:
                style = "43"
            if not widths or len(widths) != 5:
                widths = [1792, 1665, 1620, 2303, 2474]
            tw_type = tw_type or "auto"
            tw_w = tw_w if tw_type != "auto" else 0
            trh = trh or "485"
            if fm.get("cm") is None:
                fm["cm"] = ("0", "108", "0", "108")
            if fm.get("ind") is None:
                fm["ind"] = ("0", "dxa")
            if fm.get("lay") is None:
                fm["lay"] = "fixed"
            if fm.get("bd") is None:
                fm["bd"] = "single:auto:4:0"
            if fm.get("va") is None:
                fm["va"] = "center"
            return style, widths, tw_type, tw_w, trh, fm

    # 3. 兜底补齐：若 widths 仍为空，按列数等分，避免出现 cols= 空串
    if not widths and max_cols > 0:
        base_w = tw_w if (tw_w and tw_w > 0) else 9000
        widths = [max(int(base_w / max_cols), 500)] * max_cols

    return style, widths, tw_type, tw_w, trh, fm


def _emit_table(
    el,
    tables_dir,
    tbl_counter,
    tbl_map,
    cur_chapter,
    document_type,
    cur_lines,
    emit_complex_table_proxy: bool = True,
):
    tbl_counter += 1
    line_no = len(cur_lines) + 1
    if _table_is_simple(el):
        md = _table_to_md(el)
        if md:
            style, widths, tw_type, tw_w = _table_meta(el)
            trh = _table_trh_mode(el)
            fm = _table_fmt_meta(el)
            style, widths, tw_type, tw_w, trh, fm = _normalize_standard_table_style(
                el, document_type, style, widths, tw_type, tw_w, trh, fm
            )
            w_str = ",".join(str(w) for w in widths)
            trh_str = " trh={0}".format(trh) if trh else ""
            extra = []
            if fm["cm"] is not None:
                extra.append("cm=" + ",".join(fm["cm"]))
            if fm["ind"] is not None:
                extra.append("ind={0}:{1}".format(fm["ind"][0], fm["ind"][1]))
            if fm["lay"] is not None:
                extra.append("lay=" + fm["lay"])
            if fm["bd"] is not None:
                extra.append("bd=" + fm["bd"])
            if fm["hdr"]:
                extra.append("hdr=" + ",".join(str(i) for i in fm["hdr"]))
            if fm["cs"]:
                extra.append("cs=" + ",".join(str(i) for i in fm["cs"]))
            if fm["tcm"] is not None:
                extra.append("tcm=" + ",".join(fm["tcm"]))
            if fm["va"] is not None:
                extra.append("va=" + fm["va"])
            extra_str = (" " + " ".join(extra)) if extra else ""
            cur_lines.append("<!-- TBL:style={0} type={1} tw={2}{3} cols={4}{5} -->".format(
                style or "", tw_type, tw_w, trh_str, w_str, extra_str))
            cur_lines.append(md)
            cur_lines.append("")
            tbl_map.append({
                "source_index": tbl_counter,
                "kind": "markdown",
                "style": style,
                "col_widths": widths,
                "tblw_type": tw_type,
                "tblw_w": tw_w,
                "trh": trh,
                "fmt": {k: v for k, v in fm.items() if v not in (None, [], "")},
                "chapter": cur_chapter or "",
                "line": line_no,
                "marker": "<!-- TBL:",
            })
            return tbl_counter, tbl_map, cur_lines

    # 复杂表格或无法转为 Markdown 的表格（如空表格），作为 XML 表格存储
    xml_name = "tbl_{0:04d}.xml".format(tbl_counter)
    (tables_dir / xml_name).write_bytes(
        etree.tostring(el, encoding="UTF-8", xml_declaration=True))
    cur_lines.append("<!-- TABLE:{0}:{1} -->".format(tbl_counter, xml_name))
    if emit_complex_table_proxy:
        proxy_lines = format_complex_table_proxy_lines(el)
        if proxy_lines:
            cur_lines.extend(proxy_lines)
    cur_lines.append("")
    tbl_map.append({
        "source_index": tbl_counter,
        "kind": "xml",
        "file": document_type + "/tables/" + xml_name,
        "chapter": cur_chapter or "",
        "line": line_no,
        "marker": "<!-- TABLE:{0}:{1} -->".format(tbl_counter, xml_name),
    })
    return tbl_counter, tbl_map, cur_lines


def locate_extraction_lines(extraction, content_dir: Union[str, Path]) -> int:
    """拆分后把「章节内行号」细化为「真实章节文件 + 文件内行号」（MAIN-A 1.2）。

    原因：``extract_content`` 按「一份大 Markdown」记录行号，``split_into_tree``
    随后会把标题行与首尾空行剥离，并把内容分散到 ``第N章 .../`` 目录与
    ``N.M 小节.md``。仅记顶层章节标题会让「定位正文」落到错误的文件或偏移
    若干行的位置。

    这里按内容锚点（占位标记 / 降级文本 / 表格标记）在拆分后的真实文件里回查，
    命中则写入 ``rel_path`` 与 ``line``；回查不到时保留章节标题与原始行号，
    不猜位置（宁可粗定位，也不指错行）。

    返回成功细化的条目数。
    """
    base = Path(content_dir)
    if not base.is_dir():
        return 0
    files: List[Tuple[str, List[str]]] = []
    for path in sorted(base.rglob("*.md")):
        # ``_index.md`` 是父章节正文本体，必须参与定位；只排除非正文的
        # 修订记录等元数据文件。
        if path.name == "_revision_record.md":
            continue
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeError):
            continue
        files.append((path.relative_to(base).as_posix(), lines))
    if not files:
        return 0

    located = 0
    claimed: set = set()
    for key in ("unsupported_map", "image_map", "table_map"):
        for entry in getattr(extraction, key, ()) or ():
            if not isinstance(entry, dict) or not entry.get("line"):
                continue
            anchor = str(entry.get("marker") or "")
            if not anchor:
                text = str(entry.get("text") or "")
                anchor = text.split("\n")[0].strip()
            if not anchor:
                continue
            chapter = str(entry.get("chapter") or "")
            for rel_path, lines in _prefer_chapter_files(files, chapter):
                used = {index for path, index in claimed if path == rel_path}
                index = _find_anchor_line(lines, anchor, used)
                if index is None:
                    continue
                claimed.add((rel_path, index))
                entry["rel_path"] = rel_path
                entry["line"] = index + 1
                located += 1
                break
    return located


def _prefer_chapter_files(files, chapter: str):
    """章节标题匹配的文件优先，其余按原顺序兜底（同标题重复时不串）。"""
    wanted = re.sub(r"\s+", "", str(chapter or ""))
    if wanted:
        preferred = [
            item for item in files
            if wanted in re.sub(r"\s+", "", item[0])
        ]
        if preferred:
            return preferred + [item for item in files if item not in preferred]
    return files


def _find_anchor_line(lines, anchor: str, claimed: set):
    """在文件行里定位锚点；跳过已被占用的行，返回 0 基行号或 None。

    ``claimed`` 用 ``(rel_path, index)`` 记录已定位的行，保证同一段文字/同一
    占位标记出现多次时逐条对应到不同行，而不是全部指向第一处。
    """
    fallback = None
    for index, text in enumerate(lines):
        if anchor in text:
            if index not in claimed:
                return index
            if fallback is None:
                fallback = index
    return fallback


def _table_is_simple(tbl) -> bool:
    for node in tbl.iter():
        ln = etree.QName(node).localname
        if ln == "gridSpan":
            val = node.get(_qn("val")) or node.get("val")
            try:
                if val is not None and int(val) <= 1:
                    continue
            except (ValueError, TypeError):
                pass
            return False
        if ln == "vMerge":
            val = node.get(_qn("val")) or node.get("val")
            if val == "none":
                continue
            return False
        if ln in ("drawing", "pict", "imagedata"):
            return False
    if tbl.find(".//" + _qn("tbl")) is not None:
        return False
    return True


def _table_to_md(tbl) -> Optional[str]:
    rows: List[List[str]] = []
    for tr in tbl.findall(_qn("tr")):
        cells: List[str] = []
        for tc in tr.findall(_qn("tc")):
            cell_txt: List[str] = []
            for p in tc.findall(_qn("p")):
                txt = _para_text(p)
                if txt:
                    cell_txt.append(txt)
            cells.append(" ".join(cell_txt))
        rows.append(cells)
    if not rows:
        return None
    ncols = max(len(r) for r in rows)
    rows = [r + [""] * (ncols - len(r)) for r in rows]

    def esc(s: str) -> str:
        s = s.replace("\\", "\\\\")
        s = s.replace("|", "\\|")
        return re.sub(r"\r\n|\r|\n", "<br>", s)

    lines: List[str] = []
    lines.append("| " + " | ".join(esc(c) for c in rows[0]) + " |")
    lines.append("| " + " | ".join("---" for _ in range(ncols)) + " |")
    for r in rows[1:]:
        lines.append("| " + " | ".join(esc(c) for c in r) + " |")
    return "\n".join(lines)


def _table_trh_mode(el):
    from collections import Counter
    cnt: Counter = Counter()
    for tr in el.findall(_qn("tr")):
        trPr = tr.find(_qn("trPr"))
        if trPr is None:
            continue
        th = trPr.find(_qn("trHeight"))
        if th is not None:
            cnt[th.get(_qn("val"))] += 1
    if not cnt:
        return None
    return cnt.most_common(1)[0][0]


def _table_meta(el) -> Tuple[Optional[str], List[int], str, int]:
    tblPr = el.find(_qn("tblPr"))
    style = None
    tw_type = None
    tw_w = 0
    if tblPr is not None:
        s = tblPr.find(_qn("tblStyle"))
        if s is not None:
            style = s.get(_qn("val"))
        tw = tblPr.find(_qn("tblW"))
        if tw is not None:
            tw_type = tw.get(_qn("type"))
            try:
                tw_w = int(tw.get(_qn("w")) or 0)
            except (ValueError, TypeError):
                tw_w = 0
    widths: List[int] = []
    grid = el.find(_qn("tblGrid"))
    if grid is not None:
        for gc in grid.findall(_qn("gridCol")):
            v = gc.get(_qn("w"))
            try:
                widths.append(int(v) if v else 0)
            except (ValueError, TypeError):
                widths.append(0)
    if not widths:
        first_tr = el.find(_qn("tr"))
        if first_tr is not None:
            for tc in first_tr.findall(_qn("tc")):
                tcPr = tc.find(_qn("tcPr"))
                if tcPr is not None:
                    tcW = tcPr.find(_qn("tcW"))
                    if tcW is not None:
                        v = tcW.get(_qn("w"))
                        try:
                            widths.append(int(v) if v else 0)
                        except (ValueError, TypeError):
                            pass
    return style, widths, tw_type or "dxa", tw_w


def _cm_tuple(cm):
    vals = []
    for tag in ("top", "left", "bottom", "right"):
        e = cm.find(_qn(tag))
        if e is None or e.get(_qn("w")) is None:
            return None
        vals.append(e.get(_qn("w")))
    return tuple(vals)


def _table_fmt_meta(el) -> Dict:
    from collections import Counter
    out: Dict = {"ind": None, "lay": None, "cm": None, "bd": None,
                 "hdr": [], "cs": [], "tcm": None, "va": None}
    tblPr = el.find(_qn("tblPr"))
    if tblPr is not None:
        ti = tblPr.find(_qn("tblInd"))
        if ti is not None:
            out["ind"] = (ti.get(_qn("w")), ti.get(_qn("type")))
        tl = tblPr.find(_qn("tblLayout"))
        if tl is not None:
            out["lay"] = tl.get(_qn("type"))
        cm = tblPr.find(_qn("tblCellMar"))
        if cm is not None:
            out["cm"] = _cm_tuple(cm)
        tb = tblPr.find(_qn("tblBorders"))
        if tb is not None:
            vals = set()
            for e in tb:
                vals.add((e.get(_qn("val")), e.get(_qn("color")),
                          e.get(_qn("sz")), e.get(_qn("space"))))
            if len(vals) == 1:
                v = vals.pop()
                out["bd"] = "{0}:{1}:{2}:{3}".format(v[0], v[1], v[2], v[3])
    for i, tr in enumerate(el.findall(_qn("tr"))):
        trPr = tr.find(_qn("trPr"))
        if trPr is None:
            continue
        if trPr.find(_qn("tblHeader")) is not None:
            out["hdr"].append(i)
        if trPr.find(_qn("cantSplit")) is not None:
            out["cs"].append(i)
    tm_cnt: Counter = Counter()
    va_cnt: Counter = Counter()
    for tc in el.iter(_qn("tc")):
        tcPr = tc.find(_qn("tcPr"))
        if tcPr is None:
            continue
        t = tcPr.find(_qn("tcMar"))
        if t is not None:
            v = _cm_tuple(t)
            if v is not None:
                tm_cnt[v] += 1
        va = tcPr.find(_qn("vAlign"))
        if va is not None:
            va_cnt[va.get(_qn("val"))] += 1
    if tm_cnt:
        out["tcm"] = tm_cnt.most_common(1)[0][0]
    if va_cnt:
        out["va"] = va_cnt.most_common(1)[0][0]
    return out


def _cluster_smart_code_lines(lines: List[str]) -> List[str]:
    """将连续标记为 ``_CODE_LINE_TAG`` 的等宽/代码样式段落聚合成围栏代码块。"""
    if not any(line.startswith(_CODE_LINE_TAG) for line in lines):
        return lines
    out: List[str] = []
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        if not line.startswith(_CODE_LINE_TAG):
            out.append(line)
            idx += 1
            continue
        code_buf: List[str] = []
        cursor = idx
        while cursor < total:
            cur = lines[cursor]
            if cur.startswith(_CODE_LINE_TAG):
                code_buf.append(cur[len(_CODE_LINE_TAG):])
                cursor += 1
            elif not cur.strip() and cursor + 1 < total and lines[cursor + 1].startswith(_CODE_LINE_TAG):
                cursor += 1
            else:
                break
        lang = infer_code_language(code_buf)
        ticks = re.findall(r"`+", "\n".join(code_buf))
        fence = "`" * max(3, max((len(run) for run in ticks), default=0) + 1)
        out.append("{0}{1}".format(fence, lang))
        out.extend(code_buf)
        out.append(fence)
        idx = cursor
    return out


def _write_chapter(path: Path, lines: List[str], *, smart_extract: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    processed = list(lines)
    if smart_extract:
        processed = _cluster_smart_code_lines(processed)
        bind_imported_captions_and_references(processed)
    path.write_text("\n".join(processed).strip() + "\n", encoding="utf-8")


def _write_yaml(path: Path, data: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


# --- 4.3 章节目录树拆分 ---


@dataclass
class SplitResult:
    """章节拆分结果。"""

    dirs: int = 0
    mds: int = 0
    indexes: int = 0
    max_depth_reached: int = 0
    bridged_jumps: int = 0
    coalesced_nodes: int = 0
    rule_promoted_nodes: int = 0
    profile: str = "standard"


class _Node:
    """章节树节点。"""

    def __init__(
        self,
        depth: int,
        title: str,
        line_idx: int,
        max_split_depth: int = 3,
        raw_depth: Optional[int] = None,
        is_item_anchor: bool = False,
    ) -> None:
        self.depth = depth
        self.raw_depth = raw_depth if raw_depth is not None else depth
        self.title = title
        self.line_idx = line_idx
        self.max_split_depth = max_split_depth
        self.is_item_anchor = is_item_anchor
        self.content: List[str] = []
        self.children: List[_Node] = []
        self.num: List[int] = []

    def is_dir(self) -> bool:
        if self.depth == 1:
            return True
        if 2 <= self.depth < self.max_split_depth:
            return len(self.children) > 0
        return False

    def display_name(self) -> str:
        if self.depth == 1:
            return "第{0}章 {1}".format(self.num[0], self.title)
        return ".".join(str(x) for x in self.num) + " " + self.title

    def full_name(self) -> str:
        return _sanitize(self.display_name())


_FENCE_LINE_RE = re.compile(r"^\s*(?P<mark>`{3,}|~{3,})(?P<info>.*)$")


def split_into_tree(
    content_dir: Union[str, Path],
    policy: Optional[Union[SplitPolicy, Dict]] = None,
) -> SplitResult:
    """把大章节 Markdown 拆分为章节目录树（任务 4.3 + 多规则打散策略增强）。

    支持通过 ``policy``（:class:`SplitPolicy`）控制：
    - ``max_split_depth``（1~4）：最大拆分为独立 ``.md`` 的目录/文件深度；
    - ``min_leaf_chars``：防碎片最小字数阈值，将过短纯文本子叶子内聚回父文件；
    - ``bridge_jumped_levels``：跳级标题（如 ``#`` 下直接出现 ``###``）自动桥接承接；
    - ``numbering_mode``：标准重编号或保留公文/附录/业务条目语义前缀；
    - ``enable_heuristic_rules`` / ``split_item_anchors``：对正文内未标 ``#`` 的编号/条目行按规则切分。
    """
    src_dir = Path(content_dir)
    active_policy = SplitPolicy.from_dict(policy) if isinstance(policy, dict) else (policy or SplitPolicy())
    if not src_dir.is_dir():
        return SplitResult(profile=active_policy.profile)

    md_files = sorted(
        f for f in os.listdir(str(src_dir))
        if f.endswith(".md") and not f.startswith("_")
    )
    if not md_files:
        return SplitResult(profile=active_policy.profile)

    stats = SplitResult(profile=active_policy.profile)
    chapter_count = 0
    for f in md_files:
        roots = _parse_file(src_dir / f, active_policy, stats)
        if active_policy.min_leaf_chars > 0:
            _coalesce_tiny_children(roots, active_policy, stats)
        _assign_numbers(roots, chapter_count)
        for r in roots:
            _emit(r, src_dir, stats)
        chapter_count += len(roots)

    for f in md_files:
        os.remove(str(src_dir / f))
    return stats


def _is_prose_candidate_for_rule(s: str) -> bool:
    """过滤不应参与正文启发式标题匹配的特殊 Markdown 行（注释、表格、图片、列表、空段标记）。"""
    if not s:
        return False
    if s.startswith(("<!--", "|", "![", "- ", "* ", "+ ", ">", "<EMPTY_PAR", "[[")):
        return False
    return True


def _parse_file(
    path: Path,
    policy: Optional[SplitPolicy] = None,
    stats: Optional[SplitResult] = None,
) -> List[_Node]:
    active_policy = policy or SplitPolicy()
    max_depth = active_policy.max_split_depth
    lines = path.read_text(encoding="utf-8").split("\n")
    roots: List[_Node] = []
    stack: List[_Node] = []
    fence: Optional[str] = None

    for idx, raw in enumerate(lines):
        s = raw.strip()
        fence_match = _FENCE_LINE_RE.match(raw)
        if fence_match:
            mark = fence_match.group("mark")
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence) and not fence_match.group("info").strip():
                fence = None
            if stack:
                stack[-1].content.append(raw)
            elif roots:
                roots[0].content.append(raw)
            continue
        if fence is not None:
            if stack:
                stack[-1].content.append(raw)
            elif roots:
                roots[0].content.append(raw)
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        raw_depth: Optional[int] = None
        title = ""
        from_rule = False

        if m:
            raw_depth = len(m.group(1))
            title = m.group(2).strip()
        is_anchor = False
        if m:
            pass
        elif (
            (active_policy.enable_heuristic_rules or active_policy.split_item_anchors)
            and _is_prose_candidate_for_rule(s)
        ):
            non_anchor_parents = [n for n in stack if not n.is_item_anchor]
            parent_lvl = non_anchor_parents[-1].depth if non_anchor_parents else 1
            rule_match = match_text_heading_rule(
                s,
                body_index=idx,
                rules=active_policy.recognition_rules,
                clusters=active_policy.numbering_clusters,
                skeleton_titles=active_policy.skeleton_titles,
                max_chars=active_policy.max_heading_chars,
                parent_level=parent_lvl,
                split_item_anchors=active_policy.split_item_anchors,
            )
            if rule_match is not None:
                raw_depth = rule_match.level
                title = rule_match.text
                from_rule = True
                is_anchor = rule_match.rule_id == "item_anchor"

        if raw_depth is not None:
            if active_policy.numbering_mode == NUMBERING_PRESERVE_SEMANTIC:
                title = strip_heading_prefix(title, mode=NUMBERING_PRESERVE_SEMANTIC)

            is_valid_tree_split = False
            effective_depth = raw_depth

            if raw_depth == 1:
                is_valid_tree_split = True
                effective_depth = 1
            elif 2 <= raw_depth <= max_depth:
                cand_stack = list(stack)
                while cand_stack and raw_depth <= cand_stack[-1].raw_depth:
                    cand_stack.pop()
                if cand_stack and cand_stack[0].depth == 1:
                    parent = cand_stack[-1]
                    if raw_depth == parent.depth + 1:
                        is_valid_tree_split = True
                        effective_depth = raw_depth
                    elif parent.depth + 1 <= max_depth and active_policy.bridge_jumped_levels:
                        is_valid_tree_split = True
                        effective_depth = parent.depth + 1
                        if stats is not None and effective_depth != raw_depth:
                            stats.bridged_jumps += 1

            if is_valid_tree_split:
                if from_rule and stats is not None:
                    stats.rule_promoted_nodes += 1
                node = _Node(
                    effective_depth,
                    title or "未命名章节",
                    idx,
                    max_split_depth=max_depth,
                    raw_depth=raw_depth,
                    is_item_anchor=is_anchor,
                )
                while stack and effective_depth <= stack[-1].depth:
                    stack.pop()
                if stack:
                    stack[-1].children.append(node)
                else:
                    roots.append(node)
                stack.append(node)
            else:
                target_parent_depth = stack[-1].depth if stack else 1
                inline_depth = max(raw_depth, target_parent_depth + 1)
                inline_line = ("#" * min(6, inline_depth)) + " " + title if from_rule or inline_depth != raw_depth else raw
                if stack:
                    stack[-1].content.append(inline_line)
                elif roots:
                    roots[0].content.append(inline_line)
        else:
            if stack:
                stack[-1].content.append(raw)
            elif roots:
                roots[0].content.append(raw)

    if not roots and any(l.strip() for l in lines):
        title = _safe_name(path.stem) or "正文"
        root_node = _Node(1, title, 0, max_split_depth=max_depth)
        root_node.content = lines
        roots.append(root_node)
    return roots


def _leaf_prose_chars(lines: List[str]) -> Tuple[int, bool]:
    """统计节点正文的纯文本字数，并检测是否包含图片/表格/占位等结构块。"""
    chars = 0
    has_rich_block = False
    for line in lines:
        s = line.strip()
        if not s or s == "<EMPTY_PAR/>":
            continue
        if (
            s.startswith("![")
            or s.startswith("<!-- TABLE:")
            or s.startswith("<!-- TBL:")
            or s.startswith("|")
            or s.startswith("[[")
        ):
            has_rich_block = True
        if not s.startswith("<!--"):
            chars += len(s)
    return chars, has_rich_block


def _coalesce_tiny_children(
    nodes: List[_Node],
    policy: SplitPolicy,
    stats: Optional[SplitResult] = None,
) -> None:
    """自底向上防碎片内聚：当父章节（depth >= 2）下的全部叶子均短于阈值且无图表时，内聚回父文件。"""
    threshold = int(policy.min_leaf_chars or 0)
    if threshold <= 0:
        return

    for node in nodes:
        if node.children:
            _coalesce_tiny_children(node.children, policy, stats)
        if node.depth < 2 or not node.children:
            continue
        if any(child.children for child in node.children):
            continue
        all_tiny = True
        for child in node.children:
            chars, has_rich = _leaf_prose_chars(child.content)
            if has_rich or chars >= threshold:
                all_tiny = False
                break
        if not all_tiny:
            continue

        heading_prefix = "#" * min(6, node.depth + 1)
        for child in node.children:
            if node.content and node.content[-1].strip():
                node.content.append("")
            node.content.append("{0} {1}".format(heading_prefix, child.title))
            node.content.append("")
            body = list(child.content)
            while body and not body[0].strip():
                body.pop(0)
            while body and not body[-1].strip():
                body.pop()
            node.content.extend(body)
            if stats is not None:
                stats.coalesced_nodes += 1
        node.children = []


def _assign_numbers(roots: List[_Node], chapter_start: int = 0) -> None:
    def walk(nodes: List[_Node], parent_num: List[int]) -> None:
        for j, n in enumerate(nodes, start=1):
            n.num = parent_num + [j]
            walk(n.children, n.num)

    for i, r in enumerate(roots, start=1):
        r.num = [chapter_start + i]
        walk(r.children, r.num)


def _emit(node: _Node, out_dir: Path, stats: SplitResult) -> None:
    if node.depth > stats.max_depth_reached:
        stats.max_depth_reached = node.depth
    name = node.full_name()
    node_path = out_dir / name
    if node.is_dir():
        node_path.mkdir(parents=True, exist_ok=True)
        stats.dirs += 1
        body = list(node.content)
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        # 即使正文为空（仅有标题、正文被剥离的章节）也写 _index.md：
        # validate_content_tree 要求目录要么有 _index.md 要么有子章节，
        # 否则报「空章节目录」阻断整个导入（仅有标题的章节是常见形态）。
        (node_path / "_index.md").write_text(
            "\n".join(body) + "\n", encoding="utf-8", newline="\n"
        )
        stats.indexes += 1
        for c in node.children:
            _emit(c, node_path, stats)
    else:
        # 注意：章节编号含点（如 "1.1 目的"），不能用 Path.with_suffix，
        # 否则 pathlib 会把 ".1 目的" 当作扩展名剥离，得到错误的 "1.md"。
        md_path = out_dir / (name + ".md")
        body = list(node.content)
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        if body:
            md_path.write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")
        else:
            md_path.write_text("", encoding="utf-8")
        stats.mds += 1
