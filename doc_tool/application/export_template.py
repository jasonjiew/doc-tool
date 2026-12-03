# -*- coding: utf-8 -*-
"""导出场景下的“从 Word 生成模板”应用服务。

职责：
1. 校验源 Word（首期仅 ``.docx``），按与 ``importer.generate_template``
   完全一致的标准化规则提取 ``w:body`` 块级节点并给出默认正文截断起点；
2. 支持用户微调起始节点下标（``cut_start_index``），并校验预览与生成之间
   源文档 SHA-256 未发生变化；
3. 调用 ``importer.generate_template(..., cut_start_index=..., clean_auxiliary=True,
   prune_unreferenced_media=True)`` 在隔离暂存目录中生成副本模板，校验其
   OOXML/节/目录缓存/关系/辅助部件完整性；
4. 支持原子“另存为”独立 ``.docx``，以及解析所选模板的标题/正文样式并
   复用 ``plan_template_change`` 给出样式切换摘要（``REQ-TPL-10``）。
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from doc_tool.adapters.importer import (
    TemplateMeta,
    _find_body_style,
    _local_tag,
    _para_has_image,
    _para_level,
    _para_style,
    _para_text,
    _parse_heading_styles,
    _qn,
    default_body_start_index,
    generate_template,
    normalize_template_body,
    toc_element_indices,
)
from doc_tool.application.intake_contract import sha256_file
from doc_tool.application.template_fill import TemplateStyles, parse_template_styles
from doc_tool.application.template_sample import TemplateChangePlan, plan_template_change
from doc_tool.domain.cancellation import CancellationToken
from doc_tool.domain.ooxml import (
    OOXMLSecurityError,
    ensure_heading_styles_xml,
    parse_xml_safe,
    read_docx_package,
    resolve_heading_styles_from_xml,
    heading_style_usage,
)
from doc_tool.domain.split_rules import (
    CLUSTER_CHAPTER_NUMERIC,
    RULE_NUMBERING,
    match_text_heading_rule,
)
from doc_tool.kernel_shared.toc_cache import _toc_fields

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{" + W_NS + "}"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
IMAGE_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


class ExportTemplateError(ValueError):
    """导出模板预检、生成、校验或另存过程中的业务异常。"""


class SourceFileChangedError(ExportTemplateError):
    """预览后源 Word 文件已被外部修改，需重新刷新预览边界。"""


@dataclass(frozen=True)
class BodyBlockPreview:
    """``word/document.xml`` body 标准化直接子节点的边界预览条目。"""

    index: int
    kind: str  # "heading" | "toc" | "table" | "paragraph" | "other"
    label: str
    heading_level: Optional[int] = None
    style_id: str = ""
    is_toc: bool = False
    selectable: bool = True


@dataclass
class WordTemplatePlan:
    """源 Word 正文清除范围预览结果与边界选择状态。"""

    source_docx: str
    source_sha256: str
    blocks: List[BodyBlockPreview]
    total_body_children: int
    default_cut_index: int
    cut_start_index: int
    start_reason: str  # "first_heading1" | "fallback_heading" | "fallback_content" | "manual"
    heading_style_map: Dict[str, int] = field(default_factory=dict)
    heading_style_decisions: Dict[int, str] = field(default_factory=dict)
    body_style: str = ""
    styles_summary: Optional[TemplateStyles] = None
    kept_block_count: int = 0
    removed_block_count: int = 0
    warnings: List[str] = field(default_factory=list)

    def boundary_summary(self) -> str:
        """返回面向用户的保留区/清除区范围摘要。"""
        total = len(self.blocks)
        kept = self.kept_block_count
        removed = self.removed_block_count
        if total == 0:
            return "源文档无段落或表格块，将仅保留版面与样式定义。"
        if removed <= 0:
            return "保留全部 {0} 个前文区块，不清除旧正文。".format(kept)
        target_label = ""
        for blk in self.blocks:
            if blk.index >= self.cut_start_index:
                target_label = blk.label
                break
        if kept <= 0:
            return "未识别到固定区前文，将自第 1 项起清除 {0} 个区块（{1}）。".format(
                removed, target_label or "起点"
            )
        return "保留前 {0} 个区块（封面/修订记录/目录等），自“{1}”起清除 {2} 个旧正文区块。".format(
            kept, target_label or f"块 #{self.cut_start_index + 1}", removed
        )


@dataclass(frozen=True)
class TemplateBodyInspection:
    """只读探测已有模板是否仍包含可清除的正文章节内容。"""

    has_body_content: bool
    cut_start_index: Optional[int] = None
    reason: str = "none"  # "first_heading1" | "fallback_heading" | "post_toc_heading" | "chapter_heading" | "none"
    first_block_label: str = ""
    removed_blocks: int = 0
    heading_style_map: Dict[str, int] = field(default_factory=dict)


@dataclass
class DerivedTemplateResult:
    """从 Word 生成并在暂存区就绪的导出模板产物。"""

    template_path: str
    template_sha256: str
    source_docx: str
    source_sha256: str
    cut_start_index: int
    start_reason: str
    meta: TemplateMeta
    template_styles: TemplateStyles
    kept_blocks: int
    removed_blocks: int
    warnings: List[str] = field(default_factory=list)


def create_template_staging_dir(base_dir: Optional[Union[str, Path]] = None) -> Path:
    """创建用于从 Word 生成临时模板的隔离暂存目录。"""
    if base_dir is not None:
        base = Path(base_dir)
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="doc-tool-tpl-", dir=str(base)))
    return Path(tempfile.mkdtemp(prefix="doc-tool-tpl-"))


def cleanup_template_staging_dir(staging_dir: Optional[Union[str, Path]]) -> None:
    """安全清理临时模板暂存目录（不影响已另存为或快照冻结的副本）。"""
    if not staging_dir:
        return
    shutil.rmtree(str(staging_dir), ignore_errors=True)


def _format_security_error(path: Path, exc: OOXMLSecurityError) -> str:
    reason = getattr(exc, "reason", "")
    if reason == "extension" or reason == "doc_as_docx":
        return "首期仅支持有效的 .docx 文档（不支持 .doc 或伪装扩展名）：{0}".format(path.name)
    if reason == "encrypted":
        return "所选 Word 文档已加密或受密码保护，请先在 Word 中解除加密后再试：{0}".format(path.name)
    if reason == "missing":
        return "源 Word 文档不存在或无法读取：{0}".format(path)
    return "源 Word 文档结构损坏或不符合安全规范（{0}）：{1}".format(reason or exc, path.name)


def _snippet(text: str, limit: int = 44) -> str:
    compact = re.sub(r"\s+", " ", (text or "")).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _table_preview_label(tbl) -> str:
    rows = tbl.findall(_qn("tr"))
    first_cells: List[str] = []
    if rows:
        for tc in rows[0].findall(_qn("tc"))[:3]:
            cell_txt = " ".join(_para_text(p) for p in tc.findall(_qn("p"))).strip()
            if cell_txt:
                first_cells.append(cell_txt)
    head = " | ".join(first_cells)
    if head:
        return "[表格 {0}行] {1}".format(len(rows), _snippet(head, 36))
    return "[表格 {0}行]".format(len(rows))


def _describe_body_block(
    index: int,
    el,
    heading_style_map: Dict[str, int],
    *,
    is_toc: bool,
) -> BodyBlockPreview:
    tag = _local_tag(el)
    if is_toc:
        return BodyBlockPreview(
            index=index,
            kind="toc",
            label="[目录域] 自动目录/目录容器",
            is_toc=True,
            selectable=True,
        )
    if tag == "tbl":
        return BodyBlockPreview(
            index=index,
            kind="table",
            label=_table_preview_label(el),
            selectable=True,
        )
    if tag == "p":
        st = _para_style(el) or ""
        lvl = _para_level(el, heading_style_map)
        txt = _para_text(el)
        has_img = _para_has_image(el)
        has_sect = el.find(".//" + _qn("sectPr")) is not None
        if lvl is not None and (txt or has_img):
            label = "[标题{0}] {1}".format(lvl, _snippet(txt or "（含图片标题）"))
            return BodyBlockPreview(
                index=index,
                kind="heading",
                label=label,
                heading_level=lvl,
                style_id=st,
                selectable=True,
            )
        if txt:
            suffix = "（含分节符）" if has_sect else ""
            return BodyBlockPreview(
                index=index,
                kind="paragraph",
                label="[段落] {0}{1}".format(_snippet(txt), suffix),
                style_id=st,
                selectable=True,
            )
        if has_img:
            return BodyBlockPreview(
                index=index,
                kind="paragraph",
                label="[图片段落]",
                style_id=st,
                selectable=True,
            )
        if has_sect:
            return BodyBlockPreview(
                index=index,
                kind="paragraph",
                label="[分节空段]",
                style_id=st,
                selectable=True,
            )
        return BodyBlockPreview(
            index=index,
            kind="paragraph",
            label="[空段落]",
            style_id=st,
            selectable=True,
        )
    return BodyBlockPreview(
        index=index,
        kind="other",
        label="[{0}]".format(tag or "节点"),
        selectable=True,
    )


def _count_kept_and_removed(
    blocks: Sequence[BodyBlockPreview], cut_start_index: int
) -> Tuple[int, int]:
    kept = sum(1 for b in blocks if b.index < cut_start_index)
    removed = len(blocks) - kept
    return kept, removed


def _valid_cut_indices(blocks: Sequence[BodyBlockPreview], total_body_children: int) -> List[int]:
    indices = [b.index for b in blocks]
    sentinel = total_body_children
    if blocks:
        # 末尾（最后一个非 sectPr 块之后）也作为可选边界：保留全部前文区块
        last_after = blocks[-1].index + 1
        sentinel = max(last_after, total_body_children - 1 if total_body_children > 0 else 0)
        if sentinel not in indices:
            indices.append(sentinel)
    else:
        indices = [0]
    return indices


def inspect_word_template_source(
    source_docx: Union[str, Path],
    *,
    cancel_token: Optional[CancellationToken] = None,
) -> WordTemplatePlan:
    """只读扫描源 ``.docx``，返回标准化的正文边界预览计划。"""
    src = Path(source_docx)
    if cancel_token is not None:
        cancel_token.check_cancel()

    if not src.exists() or not src.is_file():
        raise ExportTemplateError("源 Word 文档不存在：{0}".format(src))
    if src.suffix.lower() == ".doc":
        raise ExportTemplateError("首期仅支持 .docx 文档，不支持旧版 .doc 格式：{0}".format(src.name))
    if src.suffix.lower() != ".docx":
        raise ExportTemplateError("所选文件不是 .docx Word 文档：{0}".format(src.name))

    try:
        source_sha = sha256_file(src)
        with read_docx_package(src) as package:
            if cancel_token is not None:
                cancel_token.check_cancel()
            names = package.names
            document_xml = package.read("word/document.xml")
            styles_xml = package.read("word/styles.xml") if "word/styles.xml" in names else b""
    except OOXMLSecurityError as exc:
        raise ExportTemplateError(_format_security_error(src, exc)) from exc
    except OSError as exc:
        raise ExportTemplateError("读取源 Word 文档失败：{0}".format(exc)) from exc

    if cancel_token is not None:
        cancel_token.check_cancel()

    try:
        root = parse_xml_safe(document_xml, "word/document.xml")
    except OOXMLSecurityError as exc:
        raise ExportTemplateError(_format_security_error(src, exc)) from exc

    body = root.find(_qn("body"))
    if body is None:
        raise ExportTemplateError("源文档 word/document.xml 缺少 w:body，无法提取模板。")

    children = normalize_template_body(body)
    heading_style_map = _parse_heading_styles(styles_xml)
    if not heading_style_map:
        heading_style_map = {"Heading{0}".format(i): i for i in range(1, 7)}
    body_style = _find_body_style(styles_xml)
    decisions = resolve_heading_styles_from_xml(styles_xml, usage=heading_style_usage(root))
    for lvl in range(1, 7):
        if lvl not in decisions:
            decisions[lvl] = "Heading{0}".format(lvl)

    toc_indices = toc_element_indices(children)
    blocks: List[BodyBlockPreview] = []
    for idx, el in enumerate(children):
        if _local_tag(el) == "sectPr":
            continue
        blocks.append(
            _describe_body_block(
                idx, el, heading_style_map, is_toc=(idx in toc_indices)
            )
        )

    start_idx, cut_idx, reason = default_body_start_index(
        children,
        heading_style_map,
        allow_missing_headings=True,
    )
    if cut_idx is None:
        cut_idx = 0
        reason = "fallback_content"

    warnings: List[str] = []
    if not blocks:
        warnings.append("源文档中没有可清除的正文区块，将仅保留页边距、页眉页脚与样式。")
    elif reason == "fallback_heading":
        warnings.append("未找到一级标题（Heading 1），默认将首个低级别标题作为正文起点，请按需微调。")
    elif reason == "fallback_content":
        warnings.append("未找到任何标题样式，默认从首个正文区块起清除；若包含封面/目录，请在下方列表手动选择正文起点。")

    styles_summary = parse_template_styles(src)
    warnings.extend(styles_summary.warnings)

    kept, removed = _count_kept_and_removed(blocks, cut_idx)
    if cancel_token is not None:
        cancel_token.check_cancel()

    return WordTemplatePlan(
        source_docx=str(src.resolve()),
        source_sha256=source_sha,
        blocks=blocks,
        total_body_children=len(children),
        default_cut_index=cut_idx,
        cut_start_index=cut_idx,
        start_reason=reason,
        heading_style_map=dict(heading_style_map),
        heading_style_decisions=dict(decisions),
        body_style=body_style,
        styles_summary=styles_summary,
        kept_block_count=kept,
        removed_block_count=removed,
        warnings=warnings,
    )


def update_boundary_plan(plan: WordTemplatePlan, cut_start_index: int) -> WordTemplatePlan:
    """调整预览计划的清除起点，并同步更新保留/清除计数。"""
    valid = _valid_cut_indices(plan.blocks, plan.total_body_children)
    min_idx = min(valid)
    max_idx = max(valid)
    clamped = max(min_idx, min(int(cut_start_index), max_idx))
    kept, removed = _count_kept_and_removed(plan.blocks, clamped)
    reason = plan.start_reason if clamped == plan.default_cut_index else "manual"
    return replace(
        plan,
        cut_start_index=clamped,
        start_reason=reason,
        kept_block_count=kept,
        removed_block_count=removed,
    )


def _resolve_target(owner_part: str, target: str) -> str:
    clean = (target or "").replace("\\", "/").lstrip("/")
    if not owner_part:
        return posixpath.normpath(clean)
    base = posixpath.dirname(owner_part)
    return posixpath.normpath(posixpath.join(base, clean) if base else clean)


def _owner_for_rels(rels_name: str) -> str:
    if rels_name == "_rels/.rels":
        return ""
    parent, _, tail = rels_name.rpartition("/_rels/")
    if tail.endswith(".rels"):
        part = tail[:-5]
        return "{0}/{1}".format(parent, part) if parent else part
    return ""


def verify_generated_template(template_docx: Union[str, Path]) -> Tuple[TemplateStyles, List[str]]:
    """校验生成的导出模板在 OOXML/节/目录缓存/关系/辅助引用层面完整可用。"""
    tpl = Path(template_docx)
    warnings: List[str] = []
    if not tpl.is_file():
        raise ExportTemplateError("生成的模板文件不存在：{0}".format(tpl))

    try:
        with read_docx_package(tpl) as package:
            names = set(package.names)
            raw_items = {n: package.read(n) for n in names}
    except OOXMLSecurityError as exc:
        raise ExportTemplateError("生成的模板校验失败（{0}）".format(exc)) from exc

    doc_root = parse_xml_safe(raw_items["word/document.xml"], "word/document.xml")
    body = doc_root.find(W + "body")
    if body is None:
        raise ExportTemplateError("生成的模板缺少 w:body。")
    if not list(body.iter(W + "sectPr")):
        raise ExportTemplateError("生成的模板缺少 w:sectPr，无法保留版面与页眉页脚设置。")

    # 1. 目录域不应残余旧正文 cached PAGEREF 条目
    for sdt in doc_root.iter(W + "sdt"):
        instr = "".join(n.text or "" for n in sdt.iter(W + "instrText"))
        if "TOC" in instr.upper():
            for p in sdt.iter(W + "p"):
                p_instr = "".join(n.text or "" for n in p.iter(W + "instrText"))
                if "PAGEREF" in p_instr.upper():
                    raise ExportTemplateError("生成的模板目录域仍残留旧正文目录项缓存。")
    for fld in doc_root.iter(W + "fldSimple"):
        instr = fld.get(W + "instr") or fld.get("instr") or ""
        if re.search(r"\bTOC\b", instr, re.I) and list(fld):
            raise ExportTemplateError("生成的模板简单 TOC 域仍残留旧缓存。")
    for _begin, separator, end, _instr in _toc_fields(doc_root):
        if separator is None or end is None:
            continue
        sep_run, end_run = separator.getparent(), end.getparent()
        if sep_run is None or end_run is None:
            continue
        first_p, last_p = sep_run.getparent(), end_run.getparent()
        if first_p is None or last_p is None:
            continue
        if first_p is last_p:
            children_runs = list(first_p)
            if sep_run in children_runs and end_run in children_runs:
                s_idx, e_idx = children_runs.index(sep_run), children_runs.index(end_run)
                for mid_r in children_runs[s_idx + 1 : e_idx]:
                    if any(n.tag in (W + "t", W + "instrText") for n in mid_r.iter()):
                        raise ExportTemplateError("生成的模板复杂 TOC 域仍残留旧目录文本。")
            continue
        first_children = list(first_p)
        if sep_run in first_children:
            for tail_r in first_children[first_children.index(sep_run) + 1 :]:
                if any(n.tag in (W + "t", W + "instrText") for n in tail_r.iter()):
                    raise ExportTemplateError("生成的模板复杂 TOC 域仍残留旧目录文本。")
        last_children = list(last_p)
        if end_run in last_children:
            for head_r in last_children[: last_children.index(end_run)]:
                if any(n.tag in (W + "t", W + "instrText") for n in head_r.iter()):
                    raise ExportTemplateError("生成的模板复杂 TOC 域仍残留旧目录文本。")
        container = first_p.getparent()
        if container is not None and last_p.getparent() is container:
            sibs = list(container)
            for mid_p in sibs[sibs.index(first_p) + 1 : sibs.index(last_p)]:
                if any(n.tag in (W + "t", W + "instrText") for n in mid_p.iter()):
                    raise ExportTemplateError("生成的模板复杂 TOC 域仍残留旧目录段落。")

    # 2. 关系完整性与孤立图片检测
    xml_roots: Dict[str, Any] = {}
    for name, data in raw_items.items():
        if name.endswith(".xml") or name.endswith(".rels"):
            xml_roots[name] = parse_xml_safe(data, name)

    for rels_name, rroot in xml_roots.items():
        if not rels_name.endswith(".rels"):
            continue
        owner = _owner_for_rels(rels_name)
        owner_root = xml_roots.get(owner)
        referenced_ids: Set[str] = set()
        if owner_root is not None:
            for node in owner_root.iter():
                for attr, val in node.attrib.items():
                    if attr.startswith("{" + R_NS + "}"):
                        referenced_ids.add(val)
        declared_ids = {r.get("Id") for r in rroot}
        dangling_rids = referenced_ids - declared_ids
        if owner_root is not None and dangling_rids:
            raise ExportTemplateError(
                "{0} 引用了不存在的 relationship：{1}".format(owner, ", ".join(sorted(dangling_rids)))
            )
        for rel in rroot:
            if rel.get("TargetMode") == "External":
                continue
            target = _resolve_target(owner, rel.get("Target", ""))
            if target not in names:
                raise ExportTemplateError(
                    "{0}:{1} 目标部件缺失：{2}".format(rels_name, rel.get("Id"), target)
                )
            if rel.get("Type") == IMAGE_REL_TYPE and owner_root is not None:
                if rel.get("Id") not in referenced_ids:
                    raise ExportTemplateError(
                        "存在未清理的孤立图片关系：{0}:{1}".format(rels_name, rel.get("Id"))
                    )

    # 3. 保留区批注/脚注/尾注引用闭合性
    content_roots = [doc_root] + [
        rt for n, rt in xml_roots.items() if re.fullmatch(r"word/(?:header|footer)\d+\.xml", n)
    ]
    for xml_name, tag_local, ref_local in (
        ("word/comments.xml", "comment", "commentReference"),
        ("word/footnotes.xml", "footnote", "footnoteReference"),
        ("word/endnotes.xml", "endnote", "endnoteReference"),
    ):
        aux_root = xml_roots.get(xml_name)
        defined = (
            {n.get(W + "id") for n in aux_root.findall(W + tag_local) if n.get(W + "id") is not None}
            if aux_root is not None
            else set()
        )
        for cr in content_roots:
            for ref in cr.iter(W + ref_local):
                rid = ref.get(W + "id")
                if rid is not None and rid not in defined:
                    raise ExportTemplateError("{0} 目标不存在：{1}".format(xml_name, rid))

    template_styles = parse_template_styles(tpl)
    warnings.extend(template_styles.warnings)
    return template_styles, warnings


def generate_derived_template(
    plan: WordTemplatePlan,
    *,
    staging_dir: Union[str, Path],
    cut_start_index: Optional[int] = None,
    cancel_token: Optional[CancellationToken] = None,
    output_filename: str = "derived-template.docx",
) -> DerivedTemplateResult:
    """按确认后的边界计划在隔离暂存区生成并校验导出模板副本。"""
    src = Path(plan.source_docx)
    if cancel_token is not None:
        cancel_token.check_cancel()
    if not src.is_file():
        raise SourceFileChangedError("源 Word 文档已移动或删除，请重新选择文件：{0}".format(src.name))

    current_sha = sha256_file(src)
    if current_sha != plan.source_sha256:
        raise SourceFileChangedError(
            "源 Word 文档在预览后已发生变化，请重新刷新预览边界后再生成模板：{0}".format(src.name)
        )

    effective_plan = (
        update_boundary_plan(plan, cut_start_index)
        if cut_start_index is not None and cut_start_index != plan.cut_start_index
        else plan
    )
    out_dir = Path(staging_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(output_filename).name or "derived-template.docx"
    if not safe_name.lower().endswith(".docx"):
        safe_name += ".docx"
    target = out_dir / safe_name

    if cancel_token is not None:
        cancel_token.check_cancel()

    try:
        meta = generate_template(
            src,
            target,
            heading_style_map=dict(effective_plan.heading_style_map),
            allow_missing_headings=True,
            cut_start_index=effective_plan.cut_start_index,
            clean_auxiliary=True,
            prune_unreferenced_media=True,
        )
    except OOXMLSecurityError as exc:
        if target.exists():
            target.unlink(missing_ok=True)
        raise ExportTemplateError(_format_security_error(src, exc)) from exc
    except Exception as exc:
        if target.exists():
            target.unlink(missing_ok=True)
        raise ExportTemplateError("从 Word 生成模板失败：{0}".format(exc)) from exc

    if cancel_token is not None and cancel_token.is_cancelled:
        target.unlink(missing_ok=True)
        cancel_token.check_cancel()

    try:
        ensure_template_heading_styles(target, body_style=meta.body_style)
        tpl_styles, verify_warnings = verify_generated_template(target)
    except Exception:
        target.unlink(missing_ok=True)
        raise

    tpl_sha = sha256_file(target)
    combined_warnings = list(dict.fromkeys(list(effective_plan.warnings) + list(verify_warnings)))
    return DerivedTemplateResult(
        template_path=str(target.resolve()),
        template_sha256=tpl_sha,
        source_docx=str(src.resolve()),
        source_sha256=current_sha,
        cut_start_index=effective_plan.cut_start_index,
        start_reason=effective_plan.start_reason,
        meta=meta,
        template_styles=tpl_styles,
        kept_blocks=effective_plan.kept_block_count,
        removed_blocks=effective_plan.removed_block_count,
        warnings=combined_warnings,
    )


def save_derived_template(
    template_docx: Union[str, Path],
    destination_docx: Union[str, Path],
    *,
    overwrite: bool = False,
) -> Path:
    """将已生成模板原子另存为独立 ``.docx``，便于后续再次通过“已有模板”入口复用。"""
    src = Path(template_docx)
    if not src.is_file():
        raise ExportTemplateError("当前没有可另存的已生成模板：{0}".format(src))
    dst = Path(destination_docx)
    if dst.suffix.lower() == ".doc":
        raise ExportTemplateError("仅支持保存为 .docx 格式，不支持 .doc：{0}".format(dst.name))
    if dst.suffix.lower() != ".docx":
        dst = dst.with_suffix(".docx")
    if dst.exists() and not overwrite:
        raise FileExistsError("目标文件已存在：{0}".format(dst))

    try:
        if src.resolve() == dst.resolve():
            return dst.resolve()
    except OSError:
        pass

    verify_generated_template(src)

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_handle = tempfile.NamedTemporaryFile(
        prefix=".save-tpl-",
        suffix=".docx",
        dir=str(dst.parent),
        delete=False,
    )
    tmp_path = Path(tmp_handle.name)
    tmp_handle.close()
    try:
        shutil.copy2(str(src), str(tmp_path))
        os.replace(str(tmp_path), str(dst))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dst.resolve()


def ensure_template_heading_styles(
    template_docx: Union[str, Path],
    heading_styles: Optional[Dict[int, str]] = None,
    *,
    body_style: str = "",
    max_level: int = 6,
) -> Tuple[Dict[int, str], List[int]]:
    """原子补齐模板 ``.docx`` 中缺失的深层标题样式及 ``numId=1`` 多级编号。"""
    tpl = Path(template_docx)
    with read_docx_package(tpl) as package:
        names = set(package.names)
        if "word/styles.xml" not in names:
            return dict(heading_styles or {}), []
        styles_xml = package.read("word/styles.xml")
        numbering_xml = (
            package.read("word/numbering.xml") if "word/numbering.xml" in names else None
        )
    new_styles, new_numbering, resolved, synthesized = ensure_heading_styles_xml(
        styles_xml,
        heading_styles,
        numbering_xml=numbering_xml,
        body_style=body_style,
        max_level=max_level,
    )
    if not synthesized:
        return resolved, []

    replacements: Dict[str, bytes] = {"word/styles.xml": new_styles}
    if new_numbering is not None and new_numbering != numbering_xml:
        replacements["word/numbering.xml"] = new_numbering

    tmp_handle = tempfile.NamedTemporaryFile(
        prefix=".ensure-headings-",
        suffix=".docx",
        dir=str(tpl.parent),
        delete=False,
    )
    tmp_path = Path(tmp_handle.name)
    tmp_handle.close()
    try:
        with zipfile.ZipFile(str(tpl), "r") as zin, zipfile.ZipFile(
            str(tmp_path), "w", zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                data = replacements.get(item.filename)
                if data is None:
                    data = zin.read(item.filename)
                info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                info.compress_type = item.compress_type or zipfile.ZIP_DEFLATED
                zout.writestr(info, data)
        os.replace(str(tmp_path), str(tpl))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return resolved, synthesized


def analyze_template_style_compatibility(
    template_docx: Union[str, Path],
    *,
    project_template_docx: Optional[Union[str, Path]] = None,
    project_heading_styles: Optional[Dict[int, str]] = None,
    project_body_style: str = "",
) -> Dict[str, Any]:
    """解析所选导出模板样式并复用 ``plan_template_change`` 分析与原项目映射的差异。"""
    tpl = Path(template_docx)
    tpl_styles = parse_template_styles(tpl)
    resolved_headings = dict(tpl_styles.heading_styles)
    resolved_body = tpl_styles.body_style or project_body_style or ""

    known_style_ids = [item.style_id for item in tpl_styles.paragraph_styles]
    for sid in resolved_headings.values():
        if sid and sid not in known_style_ids:
            known_style_ids.append(sid)

    current_mapping = {
        str(sid): int(lvl)
        for lvl, sid in (project_heading_styles or {}).items()
        if str(sid or "").strip()
    }
    change_plan: Optional[TemplateChangePlan] = None
    warnings = list(tpl_styles.warnings)
    if current_mapping:
        change_plan = plan_template_change(
            old_source=str(project_template_docx or ""),
            new_source=str(tpl),
            current_mapping=current_mapping,
            known_style_ids=known_style_ids,
        )
        if change_plan.droppedMapping:
            warnings.append(
                "当前模板不包含项目原样式映射（{0}），已按当前模板样式导出（{1}）。".format(
                    "、".join(change_plan.droppedMapping[:5]),
                    ", ".join(
                        "H{0}={1}".format(lvl, resolved_headings.get(lvl, ""))
                        for lvl in sorted(resolved_headings)
                    ),
                )
            )
    return {
        "templateStyles": tpl_styles,
        "headingStyles": resolved_headings,
        "bodyStyle": resolved_body,
        "changePlan": change_plan,
        "warnings": list(dict.fromkeys(warnings)),
    }


def inspect_template_body_content(template_docx: Union[str, Path]) -> TemplateBodyInspection:
    """检测已有 ``.docx`` 模板是否仍携带正文内容，并确定安全清除起点。

    - 若存在非目录的 Word 标题段落（Heading 1~6 / outlineLvl），直接复用
      ``default_body_start_index`` 给出的首个标题作为清除起点；
    - 若全篇未定义/未使用 Word 标题样式，但在目录之后仍存在编号章节标题，
      或存在顶层章节标题（如 ``第1章 ...``），也识别为含正文需要清除；
    - 纯空白模板（仅含封面/修订记录/目录/样式）返回 ``has_body_content=False``。
    """
    tpl = Path(template_docx)
    if not tpl.exists() or not tpl.is_file():
        raise ExportTemplateError("所选模板文件不存在：{0}".format(tpl))
    if tpl.suffix.lower() != ".docx":
        raise ExportTemplateError("仅支持 .docx 模板文件：{0}".format(tpl.name))

    try:
        with read_docx_package(tpl) as package:
            names = package.names
            document_xml = package.read("word/document.xml")
            styles_xml = package.read("word/styles.xml") if "word/styles.xml" in names else b""
    except OOXMLSecurityError as exc:
        raise ExportTemplateError(_format_security_error(tpl, exc)) from exc
    except OSError as exc:
        raise ExportTemplateError("读取模板文件失败：{0}".format(exc)) from exc

    try:
        root = parse_xml_safe(document_xml, "word/document.xml")
    except OOXMLSecurityError as exc:
        raise ExportTemplateError(_format_security_error(tpl, exc)) from exc

    body = root.find(_qn("body"))
    if body is None:
        return TemplateBodyInspection(has_body_content=False)

    children = normalize_template_body(body)
    heading_style_map = _parse_heading_styles(styles_xml)

    def _detected(cut_idx: int, reason_code: str) -> TemplateBodyInspection:
        removed = sum(1 for el in children[cut_idx:] if _local_tag(el) != "sectPr")
        label = _describe_body_block(
            cut_idx, children[cut_idx], heading_style_map, is_toc=False
        ).label
        return TemplateBodyInspection(
            has_body_content=True,
            cut_start_index=cut_idx,
            reason=reason_code,
            first_block_label=label,
            removed_blocks=removed,
            heading_style_map=dict(heading_style_map),
        )

    _start_idx, cut_idx, reason = default_body_start_index(
        children,
        heading_style_map,
        allow_missing_headings=True,
    )
    if reason in ("first_heading1", "fallback_heading") and cut_idx is not None:
        return _detected(cut_idx, reason)

    toc_indices = toc_element_indices(children)
    if toc_indices:
        max_toc = max(toc_indices)
        for idx in range(max_toc + 1, len(children)):
            if idx in toc_indices or _local_tag(children[idx]) != "p":
                continue
            txt = _para_text(children[idx]).strip()
            if txt and match_text_heading_rule(txt, body_index=idx, rules=(RULE_NUMBERING,)) is not None:
                return _detected(idx, "post_toc_heading")
    else:
        for idx, el in enumerate(children):
            if _local_tag(el) != "p":
                continue
            txt = _para_text(el).strip()
            if not txt:
                continue
            hit = match_text_heading_rule(txt, body_index=idx, rules=(RULE_NUMBERING,))
            if (
                hit is not None
                and hit.level == 1
                and hit.cluster == CLUSTER_CHAPTER_NUMERIC
                and hit.prefix_token.lower().startswith(("第", "chapter"))
            ):
                return _detected(idx, "chapter_heading")

    return TemplateBodyInspection(
        has_body_content=False,
        heading_style_map=dict(heading_style_map),
    )


def prepare_existing_template_docx(
    source_docx: Union[str, Path],
    destination_docx: Union[str, Path],
) -> TemplateBodyInspection:
    """将用户提供的已有 ``.docx`` 准备为可用导出模板，自动剥离原文档正文。

    - 若检测到文档内含正文章节，在副本 ``destination_docx`` 中自清除起点起剥离旧正文，
      清理目录缓存与孤立辅助部件/媒体，仅保留封面、修订表、目录域、页眉页脚与样式；
    - 若已是干净模板（无正文），原样复制到 ``destination_docx``；
    - 源文件永不被修改，输出副本确保可写。
    """
    src = Path(source_docx)
    dst = Path(destination_docx)
    dst.parent.mkdir(parents=True, exist_ok=True)
    info = inspect_template_body_content(src)
    if info.has_body_content and info.cut_start_index is not None:
        try:
            generate_template(
                src,
                dst,
                heading_style_map=dict(info.heading_style_map),
                allow_missing_headings=True,
                cut_start_index=info.cut_start_index,
                clean_auxiliary=True,
                prune_unreferenced_media=True,
            )
        except OOXMLSecurityError as exc:
            dst.unlink(missing_ok=True)
            raise ExportTemplateError(_format_security_error(src, exc)) from exc
        except ExportTemplateError:
            dst.unlink(missing_ok=True)
            raise
        except Exception as exc:
            dst.unlink(missing_ok=True)
            raise ExportTemplateError("清除模板原有正文失败：{0}".format(exc)) from exc
    else:
        shutil.copyfile(str(src), str(dst))
    try:
        os.chmod(str(dst), 0o666)
    except OSError:
        pass
    return info
