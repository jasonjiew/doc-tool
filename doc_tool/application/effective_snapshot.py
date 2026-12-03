# -*- coding: utf-8 -*-
"""有效内容快照（CORE-E 5.1-5.4）。

一次捕获固定“这次要出什么内容”：范围（整份/当前章/勾选章）、来源模式
（当前编辑缓冲/已保存版本）、章节顺序、资源与底模/配置哈希。快照把内容复制
到**私有工作目录**，后续构建/HTML/检查都在这份副本上执行，因此：

- 捕获缓冲不写回源文件、不清除脏标记；
- 快照出稿不改写源项目的正文/版本/评审状态；
- 捕获后的编辑不影响本轮结果，结果显示“源已更新”。

与 ``content/snapshot.py`` 的 ``ContentSnapshot``（变更基线）职责不同：本模块
只表示“本轮有效内容”，不参与变更徽标或审核结论。
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from doc_tool.application.intake_contract import (
    SOURCE_MODE_CURRENT_BUFFER,
    SOURCE_MODE_SAVED,
    SOURCE_MODES,
    SCOPE_CHAPTERS,
    SCOPE_CURRENT_CHAPTER,
    SCOPE_PROJECT,
    TEMPLATE_KIND_EXISTING,
    TEMPLATE_KIND_PROJECT,
    ExportScope,
    TemplateSelection,
    new_capture_id,
    sha256_text,
    utc_now_iso,
)
from doc_tool.domain.manifest import ProjectManifest
from doc_tool.domain.paths import ProjectPaths
from doc_tool.domain.version import PROJECT_SCHEMA_VERSION

#: 生成内容快照时忽略的项目内部文件。
#: 生成内容快照时忽略的项目内部文件；``_index.md`` 是章节目录自身的正文，
#: 不单独作为可勾选章节，但会随所属章节一起进入快照。
_IGNORED_FILES = {"_revision_record.md", "_meta.yml", "_index.md"}

#: Markdown 资源引用：``![alt](path)`` / ``[text](path)``（区分图片前缀以便跳过跨章 .md 链接）。
_RESOURCE_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)\r\n]+)\)")

#: 解析/渲染版本：进入缓存 key，解析规则变化时旧缓存自然失效。
SNAPSHOT_PARSE_VERSION = "core-e-2"


@dataclass
class SnapshotChapter:
    """快照中的一个章节。"""

    rel_path: str
    title: str = ""
    contentHash: str = ""
    diskHash: str = ""
    source: str = SOURCE_MODE_SAVED
    location: Optional[Dict[str, object]] = None

    @property
    def fromBuffer(self) -> bool:
        return self.source == SOURCE_MODE_CURRENT_BUFFER

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


@dataclass
class EffectiveSnapshot:
    """一轮出稿使用的有效内容快照。"""

    captureId: str = field(default_factory=new_capture_id)
    capturedAt: str = field(default_factory=utc_now_iso)
    scope: ExportScope = field(default_factory=ExportScope)
    sourceMode: str = SOURCE_MODE_CURRENT_BUFFER
    documentType: str = "general"
    projectRoot: str = ""
    workDir: str = ""
    chapters: List[SnapshotChapter] = field(default_factory=list)
    omittedChapters: List[str] = field(default_factory=list)
    textHash: str = ""
    assetHashes: Dict[str, str] = field(default_factory=dict)
    templateHash: str = ""
    configHash: str = ""
    resources: List[str] = field(default_factory=list)
    missingResources: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    unsavedChapters: List[str] = field(default_factory=list)
    #: V3.6 36-C 3.1：本轮捕获各章真实内容摘要（relPath → sha256）。
    #: 派生索引按它判定复用，缓冲章节不会读到磁盘旧内容。
    captureIndex: Dict[str, str] = field(default_factory=dict)
    #: 父章节正文的磁盘摘要；不改变可勾选章节列表，但参与资源/缓存/更新检测。
    indexDiskHashes: Dict[str, str] = field(default_factory=dict)
    #: None 表示旧快照未记录；空串表示捕获时修订记录不存在。
    revisionDiskHash: Optional[str] = None
    readonlyProject: bool = False
    externalDestination: str = ""
    sourceUpdated: bool = False
    cacheKey: str = ""
    #: V3.2 4.2：本轮出稿使用的产品变体（空=项目当前内容）。
    variantId: str = ""
    #: 变体内容是否真的应用到了快照（未知变体时为 False，按项目当前内容继续）。
    variantApplied: bool = False
    variantWarnings: List[str] = field(default_factory=list)
    #: 本轮实际采用的导出模板来源及生效样式（向后兼容旧快照默认项目模板）。
    templateSelection: TemplateSelection = field(default_factory=TemplateSelection)
    headingStyles: Dict[int, str] = field(default_factory=dict)
    bodyStyle: str = ""
    styleAdjustments: List[str] = field(default_factory=list)

    # --- 展示 ---

    @property
    def unsavedCount(self) -> int:
        return len(self.unsavedChapters)

    @property
    def orderedChapters(self) -> List[str]:
        return [item.rel_path for item in self.chapters]

    def scope_description(self) -> str:
        return self.scope.describe(len(self.chapters))

    def source_description(self) -> str:
        if self.sourceMode == SOURCE_MODE_CURRENT_BUFFER:
            if self.unsavedCount:
                return "当前编辑内容（包含 {0} 章未保存修改）".format(self.unsavedCount)
            return "当前编辑内容（与已保存版本一致）"
        return "已保存版本（未纳入当前缓冲修改）"

    def summary_lines(self) -> List[str]:
        lines = [
            "本轮内容：{0}".format(self.scope_description()),
            "来源：{0}".format(self.source_description()),
        ]
        if self.omittedChapters:
            lines.append("范围外章节 {0} 个未纳入本次出稿".format(len(self.omittedChapters)))
        if self.missingResources:
            lines.append("{0} 个资源缺失，已保留占位".format(len(self.missingResources)))
        if self.sourceUpdated:
            lines.append("捕获后源内容已更新：本轮结果仍对应捕获时版本，可再次生成新轮")
        for item in self.warnings:
            lines.append("提醒：{0}".format(item))
        return lines

    def to_dict(self) -> Dict[str, object]:
        data = asdict(self)
        data["scope"] = self.scope.to_dict()
        data["chapters"] = [item.to_dict() for item in self.chapters]
        data["templateSelection"] = self.templateSelection.to_dict()
        data["headingStyles"] = {str(k): v for k, v in sorted((self.headingStyles or {}).items())}
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "EffectiveSnapshot":
        data = dict(data or {})
        chapters = [
            SnapshotChapter(**{k: v for k, v in item.items() if k in SnapshotChapter.__dataclass_fields__})
            for item in data.pop("chapters", []) or []
            if isinstance(item, dict)
        ]
        scope = ExportScope.from_dict(data.pop("scope", None))
        tpl_raw = data.pop("templateSelection", None)
        if tpl_raw is None:
            tpl_raw = data.pop("template_selection", None)
        template_sel = TemplateSelection.from_dict(tpl_raw if isinstance(tpl_raw, dict) else None)
        raw_headings = data.pop("headingStyles", None)
        heading_styles: Dict[int, str] = {}
        if isinstance(raw_headings, dict):
            for k, v in raw_headings.items():
                try:
                    lvl = int(k)
                except (TypeError, ValueError):
                    continue
                if str(v or "").strip():
                    heading_styles[lvl] = str(v).strip()
        known = set(cls.__dataclass_fields__)
        payload = {k: v for k, v in data.items() if k in known and k not in ("scope", "templateSelection", "headingStyles")}
        snapshot = cls(
            scope=scope,
            chapters=chapters,
            templateSelection=template_sel,
            headingStyles=heading_styles,
            **payload,
        )
        return snapshot


# --- 章节与资源发现 ---


def _export_chapter_sort_key(rel_path: str):
    """导出选择专用自然序：保证同目录下的 ``_index.md`` 排在所有子节之前。"""
    from doc_tool.domain.content_index import path_natural_sort_key

    parts = [p for p in (rel_path or "").replace("\\", "/").split("/") if p]
    if not parts:
        return ()
    key_parts = []
    for comp in parts[:-1]:
        key_parts.append((1, path_natural_sort_key(comp)[0]))
    last = parts[-1]
    if last.lower() == "_index.md":
        key_parts.append((0, ()))
    else:
        key_parts.append((1, path_natural_sort_key(last)[0]))
    return tuple(key_parts)


def _declared_chapter_rank(rel_path: str, declared: Sequence[str]) -> Optional[int]:
    if not declared:
        return None
    norm_rel = str(rel_path or "").replace("\\", "/").strip("/")
    no_ext = norm_rel[:-3] if norm_rel.lower().endswith(".md") else norm_rel
    first_seg = no_ext.split("/", 1)[0]
    is_index = Path(norm_rel).name.lower() == "_index.md"
    parent_dir = norm_rel.rsplit("/", 1)[0] if "/" in norm_rel else ""
    for idx, raw in enumerate(declared):
        decl = str(raw or "").replace("\\", "/").strip().strip("/")
        if not decl:
            continue
        decl_no_ext = decl[:-3] if decl.lower().endswith(".md") else decl
        if norm_rel == decl or no_ext == decl_no_ext:
            return idx
        if no_ext.startswith(decl_no_ext + "/"):
            return idx
        if "/" not in decl and first_seg == decl_no_ext:
            return idx
    if is_index and parent_dir:
        # 父章节 _index.md 本身未单独列入 chapters，但其目录或子节已在清单声明时，
        # 让它归属到所属章节最前方，避免在导出选择列表中落到末尾。
        for idx, raw in enumerate(declared):
            decl = str(raw or "").replace("\\", "/").strip().strip("/")
            if not decl:
                continue
            decl_no_ext = decl[:-3] if decl.lower().endswith(".md") else decl
            if decl_no_ext == parent_dir or decl_no_ext.startswith(parent_dir + "/"):
                return idx
    return None


def _sort_chapters_with_manifest(
    items: List[Tuple[str, Path]],
    manifest: Optional[ProjectManifest] = None,
) -> List[Tuple[str, Path]]:
    declared = list(getattr(manifest, "chapters", None) or [])
    if not declared:
        items.sort(key=lambda item: _export_chapter_sort_key(item[0]))
        return items
    max_rank = len(declared)
    items.sort(
        key=lambda item: (
            (
                _declared_chapter_rank(item[0], declared)
                if _declared_chapter_rank(item[0], declared) is not None
                else max_rank
            ),
            _export_chapter_sort_key(item[0]),
        )
    )
    return items


def discover_chapters(
    content_root: Path,
    *,
    include_indexes: bool = False,
    manifest: Optional[ProjectManifest] = None,
) -> List[Tuple[str, Path]]:
    """按项目既有顺序列出章节文件（相对 contentRoot 的 POSIX 路径）。

    默认忽略同时拥有子节文件的父目录 ``_index.md``（兼容既有调用方）；
    对于仅含 ``_index.md``（无任何子节文件）的独立章节目录仍会纳入，避免整章被漏掉。
    设置 ``include_indexes=True`` 时纳入全部 ``_index.md`` 并保证其排在同目录子节之前。
    """
    from doc_tool.application.content.index import ContentIndexService

    service = ContentIndexService(Path(content_root))
    ignored_base = {"_revision_record.md", "_meta.yml"}
    candidates: List[Tuple[str, Path]] = []
    for rel_path, path in service.discover_files():
        if Path(rel_path).name in ignored_base:
            continue
        if Path(rel_path).suffix.lower() != ".md":
            continue
        candidates.append((rel_path, Path(path)))

    if include_indexes:
        found = candidates
    else:
        all_rels = [rel for rel, _ in candidates]
        found = []
        for rel_path, path in candidates:
            if Path(rel_path).name.lower() != "_index.md":
                found.append((rel_path, path))
                continue
            parent = Path(rel_path).parent.as_posix()
            has_children = any(
                other != rel_path and (True if parent == "." else other.startswith(parent + "/"))
                for other in all_rels
            )
            if not has_children:
                found.append((rel_path, path))

    return _sort_chapters_with_manifest(found, manifest=manifest)


def discover_export_chapters(
    content_root: Path,
    *,
    manifest: Optional[ProjectManifest] = None,
) -> List[Tuple[str, Path]]:
    """列出可勾选导出的章节（含独立父章节 ``_index.md``），并尊重清单章节顺序。"""
    return discover_chapters(content_root, include_indexes=True, manifest=manifest)


def discover_scope_chapters(
    content_root: Path,
    scope: Optional[ExportScope] = None,
    *,
    manifest: Optional[ProjectManifest] = None,
) -> List[Tuple[str, Path]]:
    """按导出范围类型列出候选章节。

    - ``SCOPE_CHAPTERS``：纳入全部可勾选章节（含全部 ``_index.md``）；
    - ``SCOPE_CURRENT_CHAPTER``：默认使用常规章节清单；当当前章本身是父目录的
      ``_index.md``（且存在同级子节）时回退全量导出清单，避免因未命中而静默回退整份；
    - ``SCOPE_PROJECT``：返回常规章节（含仅含 ``_index.md`` 的独立章节），并按清单顺序排列。
    """
    effective_scope = scope or ExportScope()
    if effective_scope.kind == SCOPE_CHAPTERS:
        return discover_export_chapters(content_root, manifest=manifest)
    chapters = discover_chapters(content_root, manifest=manifest)
    if effective_scope.kind == SCOPE_CURRENT_CHAPTER and effective_scope.current:
        if not any(rel == effective_scope.current for rel, _ in chapters):
            export_chapters = discover_export_chapters(content_root, manifest=manifest)
            if any(rel == effective_scope.current for rel, _ in export_chapters):
                return export_chapters
    return chapters


def count_unsaved(content_root: Path, buffer_texts: Dict[str, str]) -> List[str]:
    """返回与磁盘内容不一致的章节相对路径（不写回、不清脏）。"""
    unsaved: List[str] = []
    seen = set()
    paths: List[Tuple[str, Path]] = []
    for rel_path, path in discover_chapters(content_root) + [
        (path.relative_to(content_root).as_posix(), path)
        for path in sorted(content_root.rglob("_index.md"))
    ]:
        if rel_path in seen:
            continue
        seen.add(rel_path)
        paths.append((rel_path, path))
    for rel_path, path in paths:
        text = (buffer_texts or {}).get(rel_path)
        if text is None:
            continue
        try:
            disk = path.read_text(encoding="utf-8")
        except OSError:
            disk = ""
        if text != disk:
            unsaved.append(rel_path)
    return unsaved


def collect_resource_paths(texts: Iterable[str]) -> List[str]:
    """从 Markdown 正文收集相对资源路径（去重、保序、忽略外链与纯跨章 .md 链接）。"""
    found: List[str] = []
    for text in texts or ():
        for match in _RESOURCE_RE.finditer(text or ""):
            is_image = bool(match.group(1))
            raw_inside = (match.group(2) or "").strip()
            if not raw_inside or raw_inside.startswith(("http://", "https://", "data:", "#", "mailto:")):
                continue
            # 剥离可选标题及尺寸标记，兼容含空格的跨章 .md 引用识别
            cleaned = raw_inside.split(" =", 1)[0].strip().strip("<>")
            if ' "' in cleaned:
                cleaned = cleaned.split(' "', 1)[0].strip()
            elif " '" in cleaned:
                cleaned = cleaned.split(" '", 1)[0].strip()
            if not is_image and cleaned.split("#", 1)[0].strip().lower().endswith(".md"):
                continue
            target = raw_inside.split()[0].strip().split(" =", 1)[0].strip()
            if target.startswith(("http://", "https://", "data:", "#", "mailto:")):
                continue
            if target and target not in found:
                found.append(target)
        from doc_tool.domain.blocks import KIND_COMPLEX_TABLE, parse_blocks
        for block in parse_blocks(text or "").blocks:
            if block.kind == KIND_COMPLEX_TABLE and block.filename:
                target = "tables/" + block.filename
                if target not in found:
                    found.append(target)
    return found


# --- 捕获 ---


def _select_chapters(
    chapters: Sequence[Tuple[str, Path]],
    scope: ExportScope,
) -> Tuple[List[Tuple[str, Path]], List[str]]:
    """按范围挑章节；勾选范围按项目顺序（不按点击顺序），并补入祖先结构。"""
    by_rel = {rel: (rel, path) for rel, path in chapters}
    if scope.kind == SCOPE_PROJECT:
        selected = list(chapters)
        return selected, []
    wanted: List[str] = []
    if scope.kind == SCOPE_CURRENT_CHAPTER:
        if scope.current and scope.current in by_rel:
            wanted.append(scope.current)
    else:
        for rel in scope.chapters:
            if rel in by_rel and rel not in wanted:
                wanted.append(rel)
    if not wanted:
        # 范围为空：不给部分结果，回退整份（调用方会展示实际范围）。
        return list(chapters), []
    ordered = [item for item in chapters if item[0] in set(wanted)]
    omitted = [rel for rel, _path in chapters if rel not in set(wanted)]
    return ordered, omitted


def _resolve_resource_file(content_root: Path, rel_chapter: str, target: str) -> Optional[Path]:
    """把 Markdown 中的资源引用解析为项目内绝对路径（越界返回 None）。"""
    cleaned = target.replace("\\", "/")
    if cleaned.startswith("/") or ":" in cleaned.split("/")[0]:
        return None
    base = content_root / Path(rel_chapter).parent
    candidate = (base / cleaned).resolve()
    try:
        candidate.relative_to(content_root.resolve())
    except ValueError:
        return None
    return candidate


def user_snapshot_root() -> Path:
    """用户级快照目录（只读项目/无项目写权限时使用）。"""
    try:
        from doc_tool.application.project_service import _config_dir

        return Path(_config_dir()) / "snapshots"
    except Exception:  # noqa: BLE001 - 配置目录不可用时退回用户主目录
        return Path.home() / ".doctool" / "snapshots"


def _variant_texts(project_root, variant_id: str, snapshot, manifest) -> Dict[str, str]:
    """取变体的有效章节文本；未知变体只记提醒并按项目当前内容继续（不阻断出稿）。"""
    try:
        from doc_tool.application.content import reuse_commands as reuse
        from doc_tool.application.content import variants as variants_lib

        context = reuse.load_context(project_root)
        variant = context.config.get(variant_id) if context.config is not None else None
        if variant is None:
            snapshot.variantApplied = False
            snapshot.variantWarnings.append(
                "未找到变体 {0}：按项目当前内容出稿（可选：{1}）".format(
                    variant_id, "、".join(context.config.ids()) if context.config else "无"
                )
            )
            return {}
        _run, texts = variants_lib.expand_document_variant(
            project_root,
            discovered=context.discovered,
            document_type=context.document_type or manifest.documentType,
            declared=context.declared,
            project_variables=context.project_variables,
            assembly=context.assembly,
            variant=variant,
            library=context.library,
            write=False,
        )
        snapshot.variantApplied = True
        snapshot.warnings.extend(list(getattr(_run, "warnings", []) or [])[:5])
        return {str(key): str(value) for key, value in (texts or {}).items()}
    except Exception as exc:  # noqa: BLE001 - 变体展开失败按当前内容继续并提醒
        snapshot.variantApplied = False
        snapshot.variantWarnings.append("变体展开失败，按项目当前内容出稿：{0}".format(exc))
        return {}


def _template_body_strip_warning(
    label_prefix: str, tpl_path: Path, *, ignore_errors: bool = False
) -> Optional[str]:
    """检测模板是否含旧正文并返回提示文案；纯空白模板返回 None。"""
    from doc_tool.application.export_template import inspect_template_body_content

    try:
        body_info = inspect_template_body_content(tpl_path)
    except Exception:  # noqa: BLE001 - 兼容极简测试占位模板文件
        if ignore_errors:
            return None
        raise
    if not body_info.has_body_content:
        return None
    return (
        "{0}「{1}」包含原文档正文（自「{2}」起 {3} 个区块），"
        "导出时已自动清除旧正文，仅保留封面、目录与模板样式。".format(
            label_prefix,
            tpl_path.name,
            body_info.first_block_label or "正文起点",
            body_info.removed_blocks,
        )
    )


def _resolve_template_for_snapshot(
    paths: ProjectPaths,
    manifest: ProjectManifest,
    template_selection: Optional[TemplateSelection],
) -> Tuple[TemplateSelection, Dict[int, str], str, List[str]]:
    """校验并冻结本轮使用的模板及其有效标题/正文样式。"""
    sel = template_selection or TemplateSelection(kind=TEMPLATE_KIND_PROJECT)
    project_tpl = paths.resolve(manifest.relative_template_docx())
    if sel.is_project_default:
        tpl_sha = _file_hash(project_tpl) if project_tpl.is_file() else ""
        frozen = TemplateSelection(
            kind=TEMPLATE_KIND_PROJECT,
            template_path=str(project_tpl) if project_tpl.is_file() else "",
            template_sha256=tpl_sha,
            template_name=project_tpl.name if project_tpl.is_file() else "",
            heading_styles=dict(manifest.headingStyles or {}),
            body_style=manifest.bodyStyle or "",
        )
        warnings: List[str] = []
        if project_tpl.is_file():
            strip_note = _template_body_strip_warning("项目模板", project_tpl, ignore_errors=True)
            if strip_note:
                warnings.append(strip_note)
        return frozen, dict(manifest.headingStyles or {}), manifest.bodyStyle or "", warnings

    chosen = Path(sel.template_path) if sel.template_path else Path()
    if not sel.template_path or not chosen.is_file():
        raise ValueError(
            "所选导出模板不存在或已移动：{0}".format(sel.template_path or sel.template_name or "未指定")
        )
    actual_sha = _file_hash(chosen)
    if sel.template_sha256 and actual_sha != sel.template_sha256:
        raise ValueError(
            "所选导出模板在确认后已被修改，请重新确认模板：{0}".format(chosen.name)
        )

    from doc_tool.application.export_template import analyze_template_style_compatibility

    compat = analyze_template_style_compatibility(
        chosen,
        project_template_docx=project_tpl if project_tpl.is_file() else None,
        project_heading_styles=dict(manifest.headingStyles or {}),
        project_body_style=manifest.bodyStyle or "",
    )
    resolved_headings = dict(compat["headingStyles"])
    resolved_body = str(compat["bodyStyle"] or "")
    adjustments = list(compat["warnings"])
    if sel.kind == TEMPLATE_KIND_EXISTING:
        strip_note = _template_body_strip_warning("所选模板", chosen)
        if strip_note:
            adjustments.append(strip_note)
    frozen = TemplateSelection(
        kind=sel.kind,
        template_path=str(chosen.resolve()),
        template_sha256=actual_sha,
        template_name=sel.template_name or chosen.name,
        source_docx=sel.source_docx,
        source_sha256=sel.source_sha256,
        cut_start_index=sel.cut_start_index,
        start_reason=sel.start_reason,
        heading_styles=resolved_headings,
        body_style=resolved_body,
        saved_as_path=sel.saved_as_path,
    )
    return frozen, resolved_headings, resolved_body, adjustments


_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\r\n]+)\)")


def _warn_out_of_scope_references(
    snapshot: EffectiveSnapshot,
    content_root: Path,
    captured_texts: Dict[str, str],
) -> None:
    """扫描部分导出正文中指向未选中章节的 Markdown 引用并登记明确告警。"""
    if not snapshot.omittedChapters:
        return
    omitted_set = {rel.replace("\\", "/") for rel in snapshot.omittedChapters}
    included_set = {ch.rel_path for ch in snapshot.chapters} | set(snapshot.indexDiskHashes.keys())
    seen_pairs: set = set()
    hits: List[str] = []
    content_resolved = content_root.resolve()
    for rel_path, text in captured_texts.items():
        if rel_path == "_revision_record.md":
            continue
        in_fence = False
        base_dir = content_root / Path(rel_path).parent
        for line in (text or "").splitlines():
            stripped = line.lstrip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in _MD_LINK_RE.finditer(line):
                raw_target = (m.group(1) or "").strip().strip("<>")
                # 剥离可选 Markdown 链接标题 ("title" / 'title') 后保留含空格章节路径
                if ' "' in raw_target:
                    raw_target = raw_target.split(' "', 1)[0].strip()
                elif " '" in raw_target:
                    raw_target = raw_target.split(" '", 1)[0].strip()
                target_no_anchor = raw_target.split("#", 1)[0].strip()
                if not target_no_anchor or target_no_anchor.startswith(
                    ("http://", "https://", "mailto:", "data:", "images/", "tables/", "reuse/")
                ):
                    continue
                if not target_no_anchor.lower().endswith(".md"):
                    continue
                from urllib.parse import unquote

                try:
                    resolved = (base_dir / unquote(target_no_anchor)).resolve()
                    target_rel = resolved.relative_to(content_resolved).as_posix()
                except Exception:
                    continue
                if target_rel in omitted_set and target_rel not in included_set:
                    pair = (rel_path, target_rel)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        hits.append("{0} -> {1}".format(rel_path, target_rel))
    if hits:
        snapshot.warnings.append(
            "所选章节存在指向未导出章节的跨章引用（{0} 处：{1}），对应目标本次未纳入文档。".format(
                len(hits), "；".join(hits[:4])
            )
        )


def capture_snapshot(
    project_root,
    *,
    scope: Optional[ExportScope] = None,
    source_mode: str = SOURCE_MODE_CURRENT_BUFFER,
    buffer_texts: Optional[Dict[str, str]] = None,
    current_chapter: str = "",
    work_root=None,
    external_destination: str = "",
    cancel_token=None,
    progress=None,
    cache_root=None,
    variant_id: str = "",
    expected_hashes: Optional[Dict[str, str]] = None,
    template_selection: Optional[TemplateSelection] = None,
) -> EffectiveSnapshot:
    """捕获一次不可变的有效内容快照，并物化到私有工作目录。

    ``buffer_texts`` 为 ``{相对 contentRoot 的章节路径: 当前编辑器文本}``；
    只有 ``source_mode == current-buffer`` 时才会采用缓冲内容。捕获过程不写回
    项目、不改动编辑器脏状态。``cancel_token`` 在章节边界检查。
    """
    project_root = Path(project_root)
    paths = ProjectPaths(project_root)
    manifest = ProjectManifest.load(project_root)
    content_root = paths.resolve(manifest.relative_content_root())
    effective_mode = source_mode if source_mode in SOURCE_MODES else SOURCE_MODE_SAVED
    effective_scope = scope or ExportScope()
    if current_chapter and not effective_scope.current:
        effective_scope.current = current_chapter

    snapshot = EffectiveSnapshot(
        scope=effective_scope,
        sourceMode=effective_mode,
        documentType=manifest.documentType,
        projectRoot=str(project_root),
        readonlyProject=not manifest.is_writable(),
        externalDestination=str(external_destination or ""),
        variantId=str(variant_id or ""),
    )

    # V3.2 4.2：变体内容在此生效（章节范围 + 变量 + 模块版本），
    # 之后 Word/HTML/检查/交付包都基于同一份变体内容。
    variant_texts: Dict[str, str] = {}
    if variant_id:
        variant_texts = _variant_texts(project_root, variant_id, snapshot, manifest)

    chapters = discover_scope_chapters(content_root, effective_scope, manifest=manifest)
    selected, omitted = _select_chapters(chapters, effective_scope)
    snapshot.omittedChapters = omitted

    if expected_hashes is not None:
        selected_rel_set = {rel for rel, _ in selected}
        for exp_rel in expected_hashes:
            if exp_rel not in selected_rel_set:
                raise IOError("章节文件不可读或已删除：{0}".format(exp_rel))

    buffers = dict(buffer_texts or {})
    captured_texts: Dict[str, str] = {}
    texts: List[str] = []
    for rel_path, path in selected:
        if cancel_token is not None:
            cancel_token.check_cancel()
        if variant_id and snapshot.variantApplied and rel_path not in variant_texts:
            # 变体未纳入该章：既不出稿也不报缺失
            snapshot.omittedChapters.append(rel_path)
            continue
        disk_bytes = None
        try:
            disk_bytes = path.read_bytes()
            disk_text = disk_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except OSError as exc:
            disk_text = ""
            if expected_hashes is not None and rel_path in expected_hashes:
                raise IOError("章节文件不可读或已删除：{0} ({1})".format(rel_path, exc)) from exc
        except UnicodeDecodeError as exc:
            disk_text = ""
            if expected_hashes is not None and rel_path in expected_hashes:
                raise ValueError("章节文件编码异常：{0} ({1})".format(rel_path, exc)) from exc

        disk_hash = sha256_text(disk_text) if disk_text else ""
        from_buffer = effective_mode == SOURCE_MODE_CURRENT_BUFFER and rel_path in buffers
        text = buffers.get(rel_path, disk_text) if from_buffer else disk_text

        # Task 12.3: 在用于导出的同一份读取字节上验证确认时来源
        if expected_hashes is not None and rel_path in expected_hashes:
            expected = expected_hashes[rel_path]
            actual_hash = sha256_text(text)
            if actual_hash != expected:
                raise ValueError(
                    "章节在确认后发生变动，与导出确认时的内容不一致：{0}（预期摘要 {1}，实际读取 {2}）".format(
                        rel_path, expected[:8], actual_hash[:8]
                    )
                )
        if variant_id and snapshot.variantApplied and rel_path in variant_texts:
            # 变体展开优先（含变量/模块版本）；同章缓冲语义仍然生效
            text = variant_texts[rel_path]
        if from_buffer and text != disk_text:
            snapshot.unsavedChapters.append(rel_path)
        text = _expand_modules(snapshot, rel_path, text)
        captured_texts[rel_path] = text
        content_hash = sha256_text(text)
        snapshot.captureIndex[rel_path] = content_hash
        snapshot.chapters.append(SnapshotChapter(
            rel_path=rel_path,
            title=_chapter_title(text) or Path(rel_path).stem,
            contentHash=content_hash,
            diskHash=disk_hash,
            source=SOURCE_MODE_CURRENT_BUFFER if from_buffer else SOURCE_MODE_SAVED,
            location={"relPath": rel_path},
        ))
        texts.append(text)
        if progress is not None:
            progress(rel_path)

    # 修订记录决定封面和最终版本，也必须随同一轮正文捕获。
    revision_path = content_root / "_revision_record.md"
    snapshot.revisionDiskHash = ""
    if revision_path.is_file() or (effective_mode == SOURCE_MODE_CURRENT_BUFFER and "_revision_record.md" in buffers):
        disk_text = revision_path.read_text(encoding="utf-8") if revision_path.is_file() else ""
        snapshot.revisionDiskHash = sha256_text(disk_text) if revision_path.is_file() else ""
        from_buffer = effective_mode == SOURCE_MODE_CURRENT_BUFFER and "_revision_record.md" in buffers
        text = buffers["_revision_record.md"] if from_buffer else disk_text
        snapshot.indexDiskHashes["_revision_record.md"] = sha256_text(disk_text)
        if from_buffer and text != disk_text:
            snapshot.unsavedChapters.append("_revision_record.md")
        captured_texts["_revision_record.md"] = text
        snapshot.captureIndex["_revision_record.md"] = sha256_text(text)
        texts.append(text)

    # _index.md 是实际出稿正文：在捕获阶段固定其文本及资源，不在物化时再读源。
    # SCOPE_CHAPTERS 已将 _index.md 作为独立可选条目纳入 discover_export_chapters；
    # 仅在整份导出或「当前章」范围内自动带上父目录 _index.md。
    already_captured_rels = {ch.rel_path for ch in snapshot.chapters}
    if snapshot.scope.kind == SCOPE_CHAPTERS:
        index_paths = set()
    elif snapshot.scope.kind == SCOPE_PROJECT and not snapshot.variantApplied:
        index_paths = set(content_root.rglob("_index.md"))
    else:
        index_paths = set()
        for chapter in snapshot.chapters:
            for parent in Path(chapter.rel_path).parents:
                path = content_root / parent / "_index.md"
                if path.is_file():
                    index_paths.add(path)
    index_paths = {
        p for p in index_paths if p.relative_to(content_root).as_posix() not in already_captured_rels
    }
    for path in sorted(index_paths):
        if cancel_token is not None:
            cancel_token.check_cancel()
        rel_path = path.relative_to(content_root).as_posix()
        disk_text = path.read_text(encoding="utf-8")
        from_buffer = effective_mode == SOURCE_MODE_CURRENT_BUFFER and rel_path in buffers
        text = buffers[rel_path] if from_buffer else disk_text
        snapshot.indexDiskHashes[rel_path] = sha256_text(disk_text)
        if from_buffer and text != disk_text:
            snapshot.unsavedChapters.append(rel_path)
        text = _expand_modules(snapshot, rel_path, text)
        captured_texts[rel_path] = text
        snapshot.captureIndex[rel_path] = sha256_text(text)
        texts.append(text)

    snapshot.textHash = sha256_text("".join(texts))
    snapshot.resources = collect_resource_paths(texts)
    snapshot._resolvedResources = dict(getattr(getattr(snapshot, "_reuseResolver", None), "resources", {}))
    # 变体已展开的固定模块引用仍以项目根为基准；复制进快照资源目录保留其引用。
    for target in snapshot.resources:
        if target.startswith(("reuse/modules/", "reuse/library/")):
            try:
                snapshot._resolvedResources[target] = paths.resolve(target)
            except Exception:
                pass
    snapshot.assetHashes, snapshot.missingResources = _hash_resources(
        paths.resolve(manifest.relative_asset_root()), snapshot.chapters, snapshot.resources,
        table_root=paths.resolve(manifest.relative_table_root()),
        resolved_resources=snapshot._resolvedResources,
    )
    for missing in snapshot.missingResources:
        snapshot.warnings.append("资源缺失：{0}（正文保留占位）".format(missing))
    _warn_out_of_scope_references(snapshot, content_root, captured_texts)
    frozen_tpl, eff_headings, eff_body, style_adj = _resolve_template_for_snapshot(
        paths, manifest, template_selection
    )
    snapshot.templateSelection = frozen_tpl
    snapshot.headingStyles = eff_headings
    snapshot.bodyStyle = eff_body
    snapshot.styleAdjustments = style_adj
    snapshot.warnings.extend(style_adj)
    snapshot.templateHash = frozen_tpl.template_sha256
    snapshot.configHash = _config_hash(manifest, snapshot)
    effective_work_root = work_root
    if effective_work_root is None and not manifest.is_writable():
        # 只读项目：快照与构建产物一律写到用户目录，项目内不新增任何写入。
        effective_work_root = user_snapshot_root() / snapshot.captureId
        snapshot.warnings.append("只读项目：本轮快照与产物写入用户目录，项目内无新增写入")
    snapshot.workDir = _materialize(
        snapshot, paths, manifest, content_root, selected, captured_texts, effective_work_root,
    )
    materialized_tpl = Path(snapshot.workDir) / "template" / "template.docx"
    if materialized_tpl.is_file():
        actual_snap_tpl_sha = _file_hash(materialized_tpl)
        if actual_snap_tpl_sha and actual_snap_tpl_sha != snapshot.templateHash:
            snapshot.templateHash = actual_snap_tpl_sha
            snapshot.configHash = _config_hash(manifest, snapshot)
    snapshot.cacheKey = snapshot_cache_key(snapshot)
    return snapshot


def _chapter_title(text: str) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        if stripped:
            return stripped[:40]
    return ""


def _hash_resources(
    content_root: Path,
    chapters: Sequence[SnapshotChapter],
    resources: Sequence[str],
    *, table_root: Optional[Path] = None, resolved_resources: Optional[Dict[str, Path]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """固定实际读取到的资源 bytes/hash；缺失项单独记录。"""
    hashes: Dict[str, str] = {}
    missing: List[str] = []
    for target in resources:
        table_resource = table_root is not None and target.startswith("tables/")
        resource_root = table_root if table_resource else content_root
        candidate = (resolved_resources or {}).get(target)
        if candidate is not None:
            if candidate.is_file():
                hashes[target] = _file_hash(candidate)
            else:
                missing.append(target)
            continue
        candidate = _resolve_resource_file(resource_root, "", target[7:] if table_resource else target)
        if candidate is None or not candidate.is_file():
            if target not in missing:
                missing.append(target)
            continue
        key = ("tables/" if table_resource else "") + candidate.relative_to(resource_root.resolve()).as_posix()
        if key not in hashes:
            hashes[key] = _file_hash(candidate)
    return hashes, missing


def _extract_source_numbering(candidates: Sequence[Path]) -> Optional[bytes]:
    """从项目原模板或源 DOCX 提取 ``word/numbering.xml``，供跨模板导出补齐列表定义。"""
    from doc_tool.domain.ooxml import OOXMLSecurityError, read_docx_package

    for candidate in candidates:
        if not candidate or not candidate.is_file():
            continue
        try:
            with read_docx_package(candidate) as pkg:
                return pkg.read("word/numbering.xml")
        except (OSError, KeyError, OOXMLSecurityError):
            continue
    return None


def _file_hash(path: Path) -> str:
    from doc_tool.application.intake_contract import sha256_file

    return sha256_file(Path(path)) if Path(path).is_file() else ""


def _config_hash(manifest: ProjectManifest, snapshot: EffectiveSnapshot) -> str:
    """配置哈希：模板与生效样式 + 映射 + 范围 + 解析版本（缓存 key 的一部分）。"""
    active_headings = snapshot.headingStyles or manifest.headingStyles or {}
    active_body = snapshot.bodyStyle or manifest.bodyStyle or ""
    payload = {
        "headingStyles": {str(k): str(v) for k, v in active_headings.items()},
        "bodyStyle": active_body,
        "templateKind": snapshot.templateSelection.kind,
        "templateHash": snapshot.templateHash,
        "variables": dict(manifest.variables or {}),
        "chapters": list(manifest.chapters or []),
        "scope": snapshot.scope.to_dict(),
        "sourceMode": snapshot.sourceMode,
        "parseVersion": SNAPSHOT_PARSE_VERSION,
        "documentType": manifest.documentType,
        "documentNo": manifest.documentNo,
        "documentName": manifest.documentName,
        "documentVersion": manifest.documentVersion,
    }
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def snapshot_cache_key(snapshot: EffectiveSnapshot) -> str:
    """缓存 key：源 bytes/hash + 模板与映射 + 范围 + 解析版本 + 渲染配置。"""
    payload = {
        "textHash": snapshot.textHash,
        "templateKind": snapshot.templateSelection.kind,
        "templateHash": snapshot.templateHash,
        "configHash": snapshot.configHash,
        "assetHashes": dict(sorted(snapshot.assetHashes.items())),
        "scope": snapshot.scope.to_dict(),
        "sourceMode": snapshot.sourceMode,
        "parseVersion": SNAPSHOT_PARSE_VERSION,
    }
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _materialize(
    snapshot: EffectiveSnapshot,
    paths: ProjectPaths,
    manifest: ProjectManifest,
    content_root: Path,
    selected: Sequence[Tuple[str, Path]],
    buffers: Dict[str, str],
    work_root,
) -> str:
    """把选中内容/资源/底模复制到私有工作目录，形成可构建的快照项目。"""
    root = Path(work_root) if work_root is not None else (paths.state_dir / "snapshots" / snapshot.captureId)
    root = root.resolve()
    project_root = paths.root.resolve()
    protected = [content_root.resolve(), paths.resolve(manifest.relative_asset_root()).resolve(),
                 paths.template_dir.resolve(), paths.original_dir.resolve(),
                 paths.resolve(manifest.relative_template_docx()).resolve(),
                 paths.resolve(manifest.relative_source_docx()).resolve()]
    if root == project_root or root in project_root.parents or any(
        root == source or source in root.parents or root in source.parents for source in protected
    ):
        raise ValueError("快照工作目录不能覆盖项目或源文件目录。")
    if root.exists():
        shutil.rmtree(str(root), ignore_errors=True)
    (root / "content").mkdir(parents=True, exist_ok=True)
    (root / "assets").mkdir(parents=True, exist_ok=True)
    # 内核按清单校验资源目录存在：快照项目补齐同一套标准目录。
    (root / "assets" / "tables").mkdir(parents=True, exist_ok=True)
    (root / "assets" / "images").mkdir(parents=True, exist_ok=True)
    (root / "template").mkdir(parents=True, exist_ok=True)
    (root / "output").mkdir(parents=True, exist_ok=True)

    for rel_path in snapshot.indexDiskHashes:
        target = root / "content" / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(buffers[rel_path].replace("\r\n", "\n").replace("\r", "\n"), encoding="utf-8", newline="\n")
    for chapter in snapshot.chapters:
        text = buffers.get(chapter.rel_path)
        target = root / "content" / chapter.rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            try:
                read_text = (content_root / chapter.rel_path).read_text(encoding="utf-8")
            except OSError:
                read_text = ""
            resolved = _expand_modules(snapshot, chapter.rel_path, read_text)
            if resolved == read_text:
                # 无模块标记：保持原有复制语义（时间戳/权限与源一致）
                source = content_root / chapter.rel_path
                try:
                    shutil.copy2(str(source), str(target))
                    continue
                except OSError:
                    pass
            text = resolved
        target.write_text(text.replace("\r\n", "\n").replace("\r", "\n"), encoding="utf-8", newline="\n")

    # 资源：按实际引用复制（保持相对结构），不复制无关资源。
    for rel_key, _digest in snapshot.assetHashes.items():
        resolved_resources = getattr(snapshot, "_resolvedResources", {})
        source = resolved_resources.get(rel_key) or (paths.resolve(manifest.relative_table_root()) / rel_key[7:] if rel_key.startswith("tables/")
                  else paths.resolve(manifest.relative_asset_root()) / rel_key)
        target = root / "assets" / rel_key
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(target))
        except OSError:
            continue

    chosen_tpl = (
        Path(snapshot.templateSelection.template_path)
        if snapshot.templateSelection.template_path
        else paths.resolve(manifest.relative_template_docx())
    )
    target_tpl = root / "template" / "template.docx"
    if chosen_tpl.is_file():
        if snapshot.templateSelection.kind == TEMPLATE_KIND_EXISTING:
            from doc_tool.application.export_template import prepare_existing_template_docx

            prepare_existing_template_docx(chosen_tpl, target_tpl)
        elif snapshot.templateSelection.is_project_default:
            try:
                from doc_tool.application.export_template import prepare_existing_template_docx

                prepare_existing_template_docx(chosen_tpl, target_tpl)
            except Exception:  # noqa: BLE001 - 兼容极简测试占位模板文件
                shutil.copy2(str(chosen_tpl), str(target_tpl))
        else:
            shutil.copy2(str(chosen_tpl), str(target_tpl))
        try:
            from doc_tool.application.export_template import ensure_template_heading_styles

            ensured_headings, synthesized_levels = ensure_template_heading_styles(
                target_tpl,
                heading_styles=dict(snapshot.headingStyles or manifest.headingStyles or {}),
                body_style=snapshot.bodyStyle or manifest.bodyStyle or "",
            )
            if synthesized_levels:
                snapshot.headingStyles = dict(ensured_headings)
                snapshot.templateSelection.heading_styles = dict(ensured_headings)
                note = "模板未定义 {0} 级标题样式，已按相近标题格式自动补齐内置标题样式。".format(
                    "、".join(str(lvl) for lvl in synthesized_levels)
                )
                snapshot.styleAdjustments = [
                    item for item in snapshot.styleAdjustments
                    if "缺失层级沿用相邻标题样式" not in item
                ]
                if note not in snapshot.styleAdjustments:
                    snapshot.styleAdjustments.append(note)
                snapshot.warnings = [
                    item for item in snapshot.warnings
                    if "缺失层级沿用相邻标题样式" not in item
                ]
                if note not in snapshot.warnings:
                    snapshot.warnings.append(note)
        except Exception:  # noqa: BLE001 - 兼容极简测试占位模板文件
            pass
    if snapshot.templateSelection.is_project_default:
        source_docx = paths.resolve(manifest.relative_source_docx())
        try:
            if source_docx.is_file():
                (root / "original").mkdir(parents=True, exist_ok=True)
                os.link(str(source_docx), str(root / "original" / "source.docx"))
        except OSError:
            pass
    else:
        (root / ".export-template-selection.json").write_text(
            json.dumps(snapshot.templateSelection.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
            newline="\n",
        )
        source_numbering = _extract_source_numbering(
            [
                paths.resolve(manifest.relative_template_docx()),
                paths.resolve(manifest.relative_source_docx()),
            ]
        )
        if source_numbering:
            (root / ".source-numbering.xml").write_bytes(source_numbering)

    merge_policy = dict(getattr(manifest, "mergePolicy", {}) or {})
    if snapshot.scope.kind != SCOPE_PROJECT:
        # 勾选部分章节或当前章时按原编号结构树构建与校验，避免因跳过前置章节报序号断层。
        merge_policy["renumberMode"] = "preserve"

    # 快照清单：保持源清单的章节顺序声明；不能把仅含非 _index.md 子节的
    # snapshot.chapters 写入 chapters，否则仅含 _index.md 的独立章节在构建时会
    # 失去 chapterOrder 匹配而被全部推到文末。
    snapshot_manifest = ProjectManifest(
        documentType=manifest.documentType,
        documentNo=manifest.documentNo,
        documentName=manifest.documentName,
        documentVersion=manifest.documentVersion,
        sourceSha256=manifest.sourceSha256,
        # 快照副本始终用当前可写模式版本：只读源不因此让快照也不可写。
        schemaVersion=PROJECT_SCHEMA_VERSION,
        paths={
            "sourceDocx": "original/source.docx",
            "templateDocx": "template/template.docx",
            "contentRoot": "content",
            "assetRoot": "assets",
            "tableRoot": "assets/tables",
        },
        headingStyles=dict(snapshot.headingStyles or manifest.headingStyles or {}),
        bodyStyle=snapshot.bodyStyle or manifest.bodyStyle,
        documentKind=manifest.documentKind,
        chapters=list(getattr(manifest, "chapters", None) or []),
        variables=dict(manifest.variables or {}),
        standardPack=dict(manifest.standardPack or {}),
        qualitySource=manifest.qualitySource,
        createdWithVersion=manifest.createdWithVersion,
        is_headless=manifest.is_headless,
        allow_missing_headings=manifest.allow_missing_headings,
        mergePolicy=merge_policy,
    )
    snapshot_manifest.save(root)
    return str(root)


def _expand_modules(snapshot: EffectiveSnapshot, rel_path: str, text: str) -> str:
    """按项目声明展开嵌入的正文模块（无声明/无标记时原样返回）。

    resolver 懒加载并缓存在快照对象上：同一轮快照内所有章节共用一个解析上下文，
    保证预览、离线 HTML、Word 使用同一份展开内容（V3.0 3.4）。
    """
    resolver = getattr(snapshot, "_reuseResolver", None)
    if resolver is None and not getattr(snapshot, "_reuseResolverChecked", False):
        snapshot._reuseResolverChecked = True  # type: ignore[attr-defined]
        try:
            from doc_tool.application.content.reuse_hook import build_project_resolver

            resolver = build_project_resolver(snapshot.projectRoot)
        except Exception:  # noqa: BLE001 - 复用能力不可用时保持原样
            resolver = None
        snapshot._reuseResolver = resolver  # type: ignore[attr-defined]
    if resolver is None:
        return text
    try:
        resolved = resolver(rel_path, text)
    except Exception as exc:  # noqa: BLE001 - 展开失败保留原文并提醒
        snapshot.warnings.append("正文展开失败（保留原文）：{0}：{1}".format(rel_path, exc))
        return text
    if isinstance(resolved, str) and resolved and resolved != text:
        snapshot.warnings.append("已按项目声明展开正文模块引用：{0}".format(rel_path))
    return resolved if isinstance(resolved, str) and resolved else text


def refresh_assets(snapshot: EffectiveSnapshot, content_root: Path) -> List[str]:
    """资源变化时对该资源重新读一次并记录；持续不可读转占位清单。"""
    changed: List[str] = []
    for rel_key, digest in list(snapshot.assetHashes.items()):
        candidate = Path(content_root) / rel_key
        current = _file_hash(candidate)
        if current and current != digest:
            snapshot.assetHashes[rel_key] = current
            changed.append(rel_key)
        elif not current:
            snapshot.missingResources.append(rel_key)
            snapshot.warnings.append("资源持续不可读：{0}（改用占位）".format(rel_key))
            snapshot.assetHashes.pop(rel_key, None)
    if changed:
        snapshot.cacheKey = snapshot_cache_key(snapshot)
    return changed


def mark_source_updated(snapshot: EffectiveSnapshot) -> bool:
    """判断捕获后源内容是否已变化（按当前磁盘内容与捕获时的磁盘 hash 比较）。

    只读判断，不修改快照内容；``sourceUpdated`` 为 True 时界面提示“本轮结果仍
    对应捕获时版本，可再次生成新轮”。
    """
    try:
        manifest = ProjectManifest.load(snapshot.projectRoot)
        content_root = ProjectPaths(snapshot.projectRoot).resolve(
            manifest.relative_content_root()
        )
    except Exception:  # noqa: BLE001 - 源不可读时按未变化处理
        return False
    updated = False
    if snapshot.revisionDiskHash is not None:
        revision = Path(content_root) / "_revision_record.md"
        try:
            current_revision = sha256_text(revision.read_text(encoding="utf-8")) if revision.is_file() else ""
        except (OSError, UnicodeError):
            current_revision = ""
        updated = current_revision != snapshot.revisionDiskHash
    for chapter in snapshot.chapters:
        path = Path(content_root) / chapter.rel_path
        try:
            digest = sha256_text(path.read_text(encoding="utf-8"))
        except OSError:
            digest = ""
        if digest and chapter.diskHash and digest != chapter.diskHash:
            updated = True
            break
    if not updated:
        for rel_path, disk_hash in snapshot.indexDiskHashes.items():
            try:
                current = sha256_text((Path(content_root) / rel_path).read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                current = ""
            if current != disk_hash:
                updated = True
                break
    snapshot.sourceUpdated = bool(updated)
    return snapshot.sourceUpdated


__all__ = [
    "SNAPSHOT_PARSE_VERSION", "SnapshotChapter", "EffectiveSnapshot",
    "discover_chapters", "discover_export_chapters", "discover_scope_chapters", "count_unsaved", "collect_resource_paths",
    "capture_snapshot", "snapshot_cache_key", "refresh_assets", "mark_source_updated",
]
