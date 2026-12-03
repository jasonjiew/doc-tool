# -*- coding: utf-8 -*-
"""统一出稿：一次请求多格式、同轮重试与聚合索引（CORE-F 6.1-6.6）。

- 一次 :func:`run_project_export` 捕获一份 :class:`EffectiveSnapshot`，DOCX/HTML/
  PDF/源码包都从这**同一轮内容**生成；空范围回退整份并展示实际范围。
- 可读 DOCX 一旦形成稳定副本就登记为可打开结果（待刷新状态），字段刷新/PDF
  转换随后进行；单格式失败或取消不删除其它已完成产物。
- 输出索引 ``export-result.json``（schema 1）记录 captureId、范围/来源、各格式
  path/hash/status/backend/warnings 与失败尝试，供“仅补失败格式”复用同一轮输入。
- 正式状态仍只由既有 :mod:`doc_tool.domain.output_state` 判定；本模块不提升任何
  正式状态，也不推进全项目评审。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from doc_tool.application.effective_snapshot import (
    EffectiveSnapshot,
    capture_snapshot,
    mark_source_updated,
)
from doc_tool.domain.version import APP_VERSION
from doc_tool.domain.export_diagnostics import (
    ExportDiagnostics,
    desensitize_path,
    new_execution_id,
)
from doc_tool.application.intake_contract import (
    FORMAT_DOCX,
    FORMAT_HTML,
    FORMAT_PDF,
    FORMAT_SOURCE_ZIP,
    FORMATS,
    SOURCE_MODE_CURRENT_BUFFER,
    SOURCE_MODE_SAVED,
    SCOPE_CHAPTERS,
    SCOPE_KINDS,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_PENDING_CONVERT,
    STATUS_PENDING_REFRESH,
    STATUS_PENDING_REGISTRATION,
    STATUS_READY,
    STATUS_SKIPPED,
    ExportRequest,
    ExportScope,
    FormatResult,
    TemplateSelection,
    format_label,
    fresh_output_path,
    new_round_id,
    normalize_formats,
    resolve_export_directory,
    sha256_file,
    utc_now_iso,
)
from doc_tool.domain.cancellation import CancellationToken

#: 聚合索引文件名（写在导出目录）。
INDEX_NAME = "export-result.json"
INDEX_SCHEMA_VERSION = 1
EXPORT_HISTORY_LIMIT = 12


@dataclass
class ExportReport:
    """一轮出稿结果（含各格式状态与同轮输入位置）。"""

    roundId: str = field(default_factory=new_round_id)
    captureId: str = ""
    createdAt: str = field(default_factory=utc_now_iso)
    scope: ExportScope = field(default_factory=ExportScope)
    scopeKnown: bool = True
    sourceMode: str = SOURCE_MODE_SAVED
    destination: str = ""
    outputName: str = ""
    #: V3.2 4.2：本轮出稿使用的变体（空=当前内容）。
    variantId: str = ""
    variantApplied: bool = False
    projectRoot: str = ""
    strict: bool = False
    documentVersion: str = ""
    documentType: str = "general"
    results: List[FormatResult] = field(default_factory=list)
    snapshotWorkDir: str = ""
    docxPath: str = ""
    indexPath: str = ""
    warnings: List[str] = field(default_factory=list)
    unsavedChapters: List[str] = field(default_factory=list)
    omittedChapters: List[str] = field(default_factory=list)
    sourceUpdated: bool = False
    readonlyProject: bool = False
    #: V4.0 40-D：本轮 Word 刷新的真实阶段与清理事实（缺项表示未知）。
    wordStages: List[str] = field(default_factory=list)
    wordRefresh: Dict[str, object] = field(default_factory=dict)
    executionId: str = ""
    diagnostics: Optional[Dict[str, Any]] = None
    diagnosticsPath: str = ""
    diagnosticsMdPath: str = ""
    templateSelection: TemplateSelection = field(default_factory=TemplateSelection)
    templateHash: str = ""
    historyIndexPath: str = ""
    sourceBranch: str = ""

    # --- 查询 ---

    def result_for(self, fmt: str) -> Optional[FormatResult]:
        for item in self.results:
            if item.format == fmt:
                return item
        return None

    def usable_results(self) -> List[FormatResult]:
        return [item for item in self.results if item.usable]

    def failed_formats(self) -> List[str]:
        return [
            item.format for item in self.results
            if item.status in (STATUS_FAILED, STATUS_PENDING_CONVERT)
        ]

    def strict_violations(self) -> List[str]:
        """严格模式下的未达标格式：失败、待转换与未正式刷新。"""
        return [
            item.format for item in self.results
            if item.status in (STATUS_FAILED, STATUS_PENDING_CONVERT, STATUS_PENDING_REFRESH, STATUS_PENDING_REGISTRATION)
        ]

    def all_failed(self) -> bool:
        return not self.usable_results()

    # --- 展示 ---

    def summary_lines(self, limit: int = 3) -> List[str]:
        lines: List[str] = [
            "本轮范围：{0}（{1}）".format(
                self.scope.describe(len(self.scope.chapters) or 0) if self.scopeKnown else "范围记录缺失",
                "当前编辑内容" if self.sourceMode == SOURCE_MODE_CURRENT_BUFFER else "已保存版本",
            ),
            "导出模板：{0}".format(self.templateSelection.display_label()),
        ]
        for item in self.results:
            label = format_label(item.format)
            if item.usable:
                lines.append("{0}{1}".format(label, item.label()))
            else:
                lines.append("{0}{1}{2}".format(
                    label, item.label(), ("（" + item.message + "）") if item.message else ""
                ))
        if self.destination:
            lines.append("输出位置：{0}".format(self.destination))
        if self.unsavedChapters:
            lines.append("包含 {0} 章未保存修改（源文件未被改写）".format(len(self.unsavedChapters)))
        if self.omittedChapters:
            lines.append("范围外 {0} 章未纳入本次出稿".format(len(self.omittedChapters)))
        if self.sourceUpdated:
            lines.append("源内容已更新：本轮结果仍对应捕获时版本，可再次生成新轮")
        for warning in self.warnings[:limit]:
            lines.append("提醒：{0}".format(warning))
        if len(self.warnings) > limit:
            lines.append("其余 {0} 项见技术详情".format(len(self.warnings) - limit))
        return lines

    def machine_report(self) -> Dict[str, object]:
        """CLI 单一机器报告（状态/路径/hash/错误码，不含正文）。"""
        return {
            "roundId": self.roundId,
            "captureId": self.captureId,
            "createdAt": self.createdAt,
            "scope": self.scope.to_dict(),
            "scopeKnown": self.scopeKnown,
            "sourceMode": self.sourceMode,
            "destination": self.destination,
            "outputName": self.outputName,
            "projectRoot": self.projectRoot,
            "variantId": self.variantId,
            "variantApplied": self.variantApplied,
            "strict": self.strict,
            "documentType": self.documentType,
            "documentVersion": self.documentVersion,
            "results": [item.to_dict() for item in self.results],
            "usable": [item.format for item in self.usable_results()],
            "failed": self.failed_formats(),
            "strictViolations": self.strict_violations(),
            "warnings": list(self.warnings),
            "unsavedChapters": list(self.unsavedChapters),
            "omittedChapters": list(self.omittedChapters),
            "sourceUpdated": self.sourceUpdated,
            "readonlyProject": self.readonlyProject,
            "wordStages": list(self.wordStages),
            "wordRefresh": dict(self.wordRefresh),
            "snapshotWorkDir": self.snapshotWorkDir,
            "docxPath": self.docxPath,
            "indexPath": self.indexPath,
            "executionId": self.executionId,
            "diagnostics": self.diagnostics,
            "diagnosticsPath": self.diagnosticsPath,
            "diagnosticsMdPath": self.diagnosticsMdPath,
            "templateSelection": self.templateSelection.to_dict(),
            "templateHash": self.templateHash,
            "sourceBranch": self.sourceBranch,
        }

    def to_dict(self) -> Dict[str, object]:
        data = self.machine_report()
        data["schemaVersion"] = INDEX_SCHEMA_VERSION
        return data


# --- 索引读写 ---


def write_export_index(report: ExportReport, destination: Optional[Path] = None) -> Path:
    target_dir = Path(destination or report.destination)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / INDEX_NAME
    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    try:
        os.replace(str(tmp), str(target))
    except OSError:
        shutil.move(str(tmp), str(target))
    report.indexPath = str(target)
    try:
        _record_export_history(report)
    except OSError as exc:
        report.warnings.append(f"本轮成果已生成，无法保存在项目历史中：{exc}")
    return target


def _history_directory(project_root: str) -> Path:
    from doc_tool.domain.paths import ProjectPaths

    return ProjectPaths(Path(project_root)).state_dir / "export-rounds"


def _record_export_history(report: ExportReport) -> None:
    if not report.projectRoot or not report.roundId or report.readonlyProject:
        return
    from doc_tool.application.content.writer import atomic_write

    directory = _history_directory(report.projectRoot)
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(report.roundId.encode("utf-8")).hexdigest()
    path = directory / (name + ".json")
    atomic_write(path, json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    report.historyIndexPath = str(path)
    for stale in _history_paths(directory)[EXPORT_HISTORY_LIMIT:]:
        stale.unlink(missing_ok=True)


def _history_paths(directory: Path) -> List[Path]:
    stamped = []
    for path in directory.glob("*.json"):
        try:
            stamped.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue
    return [path for _, path in sorted(stamped, reverse=True)]


def read_export_history(project_root: str) -> List[ExportReport]:
    """Load the bounded project history, oldest first, keeping legacy indices readable."""
    if not project_root:
        return []
    try:
        paths = _history_paths(_history_directory(project_root))[:EXPORT_HISTORY_LIMIT]
    except OSError:
        return []
    root_key = os.path.normcase(os.path.abspath(project_root))
    history = []
    for path in reversed(paths):
        report = read_export_index(path)
        if report and report.projectRoot and os.path.normcase(os.path.abspath(report.projectRoot)) == root_key:
            history.append(report)
    return history


def read_export_index(path) -> Optional[ExportReport]:
    target = Path(path)
    if target.is_dir():
        target = target / INDEX_NAME
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schemaVersion", INDEX_SCHEMA_VERSION) != INDEX_SCHEMA_VERSION:
        return None
    report = ExportReport(
        variantId=str(data.get("variantId") or ""),
        variantApplied=bool(data.get("variantApplied", False)),
        roundId=str(data.get("roundId") or ""),
        captureId=str(data.get("captureId") or ""),
        createdAt=str(data.get("createdAt") or utc_now_iso()),
        scope=ExportScope.from_dict(data.get("scope")),
        scopeKnown=bool(
            data.get("scopeKnown", True) and isinstance(data.get("scope"), dict)
            and data["scope"].get("kind") in SCOPE_KINDS
        ),
        sourceMode=str(data.get("sourceMode") or SOURCE_MODE_SAVED),
        destination=str(data.get("destination") or ""),
        outputName=str(data.get("outputName") or ""),
        projectRoot=str(data.get("projectRoot") or ""),
        strict=bool(data.get("strict", False)),
        documentType=str(data.get("documentType") or "general"),
        documentVersion=str(data.get("documentVersion") or ""),
        results=[FormatResult.from_dict(item) for item in data.get("results") or []],
        snapshotWorkDir=str(data.get("snapshotWorkDir") or ""),
        docxPath=str(data.get("docxPath") or ""),
        indexPath=str(target),
        warnings=[str(item) for item in data.get("warnings") or []],
        unsavedChapters=[str(item) for item in data.get("unsavedChapters") or []],
        omittedChapters=[str(item) for item in data.get("omittedChapters") or []],
        sourceUpdated=bool(data.get("sourceUpdated", False)),
        readonlyProject=bool(data.get("readonlyProject", False)),
        wordStages=[str(item) for item in data.get("wordStages") or []],
        wordRefresh=dict(data.get("wordRefresh") or {}),
        executionId=str(data.get("executionId") or ""),
        diagnostics=data.get("diagnostics"),
        diagnosticsPath=str(data.get("diagnosticsPath") or ""),
        diagnosticsMdPath=str(data.get("diagnosticsMdPath") or ""),
        templateSelection=TemplateSelection.from_dict(
            data.get("templateSelection") or data.get("template_selection")
        ),
        templateHash=str(data.get("templateHash") or ""),
        sourceBranch=str(data.get("sourceBranch") or ""),
    )
    return report


# --- 单格式实现 ---


#: 单项目出稿/正式化的 Word 探测超时（慢机器兜底；批量队列仍用默认 10 s）。
CORE_WORD_PROBE_SECONDS = 60.0


def _word_refresh_readiness() -> Tuple[bool, str]:
    """探测本机能否执行 Word 刷新，返回 ``(可用, 原因)``。

    原因只面向用户，用于解释“为什么这轮是待刷新”：同一项目在不同机器/
    设置下会得到不同结论（Word 探测失败、WPS 接管、设置未勾选），
    只显示“待刷新”会让远程报障无法定位。
    """
    try:
        from doc_tool.application.word_check import (
            check_word_available,
            is_ms_word_registered,
            is_wps_replacing_word,
        )

        # WPS 接管 Word.Application 时刷新不可靠（隐藏弹窗会挂住进程），
        # 直接按“无 Word”走静态目录/待刷新，避免快速导出绕过对话框默认值。
        if is_wps_replacing_word():
            return False, "WPS 接管了 Word.Application（注册表 CLSID 不是 Microsoft Word）"
        # 本机注册表明确指向存在的 WINWORD.EXE 时跳过空启 Word 预检，由后续
        # refresh_fields（120s 启动预算 + 取消 + 待刷新兜底）一次拉起，避免双启开销与偶发冷启动超时。
        need_dispatch = not is_ms_word_registered()
        report = check_word_available(
            dispatch_check=need_dispatch,
            dispatch_timeout_seconds=CORE_WORD_PROBE_SECONDS,
        )
        if report.available:
            return True, ""
        reasons = "；".join(str(item) for item in report.reasons if str(item).strip())
        return False, "未检测到可用的 Microsoft Word：{0}".format(
            reasons or "启动探测未通过"
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可用走待刷新兜底
        return False, "Word 可用性探测失败：{0}: {1}".format(
            type(exc).__name__, str(exc)[:160]
        )


#: 最近一次 ``_word_available()`` 探测的不可用原因（按线程隔离，避免并发导出串味）。
_WORD_PROBE_REASON = threading.local()


def _word_available() -> bool:
    """兼容入口：只关心是否可用时使用；原因经线程局部变量带出。"""
    available, reason = _word_refresh_readiness()
    _WORD_PROBE_REASON.reason = "" if available else reason
    return available


def _last_word_probe_reason() -> str:
    return str(getattr(_WORD_PROBE_REASON, "reason", "") or "")


def _refresh_skip_note(
    *,
    requested: bool,
    skipped_by_caller: bool,
    available: bool,
    probe_reason: str = "",
) -> str:
    """生成“本轮为什么没有做 Word 刷新”的面向用户说明（不需要时为空串）。"""
    if not requested:
        if skipped_by_caller:
            return "未执行 Word 刷新：本次按参数跳过（诊断构建/CLI）"
        return "未执行 Word 刷新：导出设置未启用「Word 字段刷新」"
    if not available:
        return "未执行 Word 刷新：{0}".format(probe_reason or "本机 Word 不可用")
    return ""


def _default_user_export_dir() -> Optional[Path]:
    try:
        from doc_tool.application.project_service import _config_dir

        return Path(_config_dir()).parent / "exports"
    except Exception:  # noqa: BLE001
        return None


def _output_stem(manifest, request: ExportRequest, snapshot: EffectiveSnapshot) -> str:
    if request.output_name.strip():
        from doc_tool.application.intake_contract import sanitize_name_part

        cleaned = sanitize_name_part(request.output_name)
        if cleaned.lower().endswith(".docx"):
            cleaned = cleaned[:-5].strip()
        if cleaned:
            return cleaned
    from doc_tool.domain.paths import build_output_filename

    try:
        return Path(build_output_filename(
            manifest.documentNo, manifest.documentName,
            manifest.documentVersion, manifest.documentType,
        )).stem
    except Exception:  # noqa: BLE001 - 清单非法时退回文档名
        return manifest.documentName or "导出文档"


def _prepare_snapshot_document(snapshot: EffectiveSnapshot, request: ExportRequest):
    """固定本轮文档字段，所有修改只写入快照。"""
    from doc_tool.application.pipeline import _prepare_revision_sync
    from doc_tool.application.export.document_properties import apply_document_properties
    from doc_tool.application.effective_snapshot import _config_hash, snapshot_cache_key
    from doc_tool.domain.manifest import ProjectManifest
    from doc_tool.domain.paths import ProjectPaths

    root = Path(snapshot.workDir)
    paths = ProjectPaths(root)
    manifest = ProjectManifest.load(root)
    reserved_props = {}
    if paths.template_docx.is_file():
        try:
            from doc_tool.application.export.document_properties import read_template_reserved_properties
            reserved_props = read_template_reserved_properties(paths.template_docx)
        except Exception:
            reserved_props = {}
    effective_no = (
        request.document_no
        if request.document_no is not None
        else (manifest.documentNo or reserved_props.get("文档编号") or reserved_props.get("文件编号") or "")
    )
    effective_name = (
        request.document_name
        if request.document_name is not None
        else (manifest.documentName or reserved_props.get("文件名称") or reserved_props.get("文档名称") or "")
    )
    revision = _prepare_revision_sync(manifest, paths)
    rev_version = None
    md_path = paths.resolve(manifest.relative_content_root()) / "_revision_record.md"
    if md_path.is_file():
        try:
            from doc_tool.application.content.revision_record import (
                document_version_from_record,
            )

            rev_version = document_version_from_record(md_path)
        except Exception:
            rev_version = None
    version = (
        request.document_version
        if (request.document_version is not None and request.document_version != "")
        else rev_version or (revision or {}).get("new_version") or manifest.documentVersion
    )
    manifest = replace(
        manifest,
        documentNo=effective_no,
        documentName=effective_name,
        documentVersion=version,
    )
    if paths.template_docx.is_file():
        apply_document_properties(paths.template_docx, request.document_properties)
    manifest.save(root)
    if any(value is not None for value in (request.document_no, request.document_name, request.document_version)) or request.document_properties:
        (root / ".export-document-fields.json").write_text(
            json.dumps({
                "documentNoOverride": request.document_no,
                "documentNameOverride": request.document_name,
                "documentVersionOverride": manifest.documentVersion if request.document_version is not None else None,
                "documentProperties": request.document_properties,
            }, ensure_ascii=False), encoding="utf-8"
        )
    snapshot.templateHash = sha256_file(paths.template_docx) if paths.template_docx.is_file() else ""
    snapshot.configHash = _config_hash(manifest, snapshot)
    snapshot.cacheKey = snapshot_cache_key(snapshot)
    return manifest


def _export_commit_id() -> str:
    """当前提交号（冻结态/异常时为空，不阻断出稿）。"""
    try:
        from doc_tool.application.pipeline import get_commit_id

        return str(get_commit_id() or "")
    except Exception:  # noqa: BLE001
        return ""


def _emit_progress(progress, stage: str, status: str, detail: str = "") -> None:
    """统一进度中继：兼容 (stage, status, detail) 与两参 (stage, detail) 回调。"""
    if progress is None:
        return
    try:
        progress(stage, status, detail)
    except TypeError:
        try:
            progress(stage, detail or status)
        except Exception:
            pass
    except Exception:
        pass


def _map_locations(
    raw_locs: Sequence[object],
    snapshot: Optional[EffectiveSnapshot],
    manifest: Optional[object],
) -> List[Dict[str, Any]]:
    mapped: List[Dict[str, Any]] = []
    proj_root = Path(snapshot.projectRoot) if snapshot and snapshot.projectRoot else None
    content_rel = manifest.relative_content_root() if manifest and hasattr(manifest, "relative_content_root") else Path("content")
    for loc in raw_locs:
        if not isinstance(loc, dict):
            continue
        entry = dict(loc)
        rel_path = str(loc.get("relPath") or "")
        path_str = str(loc.get("path") or "")
        target_path: Optional[Path] = None
        if proj_root:
            if rel_path:
                cand1 = proj_root / content_rel / rel_path
                cand2 = proj_root / rel_path
                if cand1.is_file():
                    target_path = cand1
                elif cand2.is_file():
                    target_path = cand2
            if target_path is None and path_str:
                if snapshot and snapshot.workDir:
                    try:
                        work_rel = Path(path_str).resolve().relative_to(Path(snapshot.workDir).resolve())
                        cand = proj_root / work_rel
                        if cand.is_file():
                            target_path = cand
                    except (ValueError, OSError):
                        pass
                if target_path is None and Path(path_str).is_file():
                    try:
                        Path(path_str).resolve().relative_to(proj_root.resolve())
                        target_path = Path(path_str)
                    except (ValueError, OSError):
                        pass
        if target_path is not None:
            entry["path"] = str(target_path)
            try:
                entry["relPath"] = target_path.resolve().relative_to(proj_root.resolve()).as_posix()
            except Exception:
                pass
        mapped.append(entry)
    return mapped


def _run_docx(
    snapshot: EffectiveSnapshot,
    request: ExportRequest,
    destination: Path,
    stem: str,
    *,
    refresh: bool,
    cancel_token: Optional[CancellationToken],
    progress,
    skip_word_refresh: bool = False,
    pipeline_progress: Optional[Callable[[str, str, str], None]] = None,
    word_available: Optional[bool] = None,
    word_facts: Optional[Dict[str, object]] = None,
) -> Tuple[FormatResult, str]:
    """在快照工作目录构建 DOCX，并把稳定副本复制到导出目录。"""
    from doc_tool.application.pipeline import run_pipeline
    from doc_tool.domain.manifest import ProjectManifest
    from doc_tool.domain.paths import ProjectPaths
    from doc_tool.domain.word_operations import WordOperationReport

    work = Path(snapshot.workDir)
    paths = ProjectPaths(work)
    manifest = ProjectManifest.load(work)
    # 调用方已确定 Word 可用性时直接采用，避免重复探测（10s 超时会被误判为无 Word）。
    probe_reason = ""
    if not refresh:
        resolved_word = False
    elif word_available is None:
        resolved_word = _word_available()
        if not resolved_word:
            probe_reason = _last_word_probe_reason()
    else:
        resolved_word = bool(word_available)
        if not resolved_word:
            probe_reason = "调用方判定本机 Word 不可用"
    use_refresh = bool(refresh) and resolved_word
    refresh_note = _refresh_skip_note(
        requested=bool(refresh),
        skipped_by_caller=bool(skip_word_refresh),
        available=resolved_word,
        probe_reason=probe_reason,
    )
    if progress is not None:
        try:
            progress("docx", "开始生成 Word")
        except Exception:
            pass
    # V4.0 40-D：把这一轮 Word 刷新的真实阶段/清理事实带回去（缺项表示未知）。
    word_report = WordOperationReport(
        operation="word-refresh", source="", target=str(destination / stem),
    )
    if word_facts is not None:
        word_facts["report"] = word_report
    field_file = work / ".export-document-fields.json"
    fields = json.loads(field_file.read_text(encoding="utf-8")) if field_file.is_file() else {}

    result = run_pipeline(
        manifest, paths, skip_word_refresh=not use_refresh,
        word_available=resolved_word if use_refresh else None,
        cancel_token=cancel_token, progress=pipeline_progress,
        document_version_override=fields.get("documentVersionOverride"),
        document_properties=fields.get("documentProperties"),
    )
    _collected_word_report(result, word_report)
    if not refresh_note and getattr(result, "word_skip_reason", "") == "wps":
        refresh_note = "未执行 Word 刷新：WPS 接管了 Word.Application"
    if result.error_code == "E5003":
        # 取消发生在 Word 刷新期间：本轮没有可交付的新成果，不能把上一次的
        # 正式输出当成“本轮可读稿”复制到导出目录。
        return FormatResult(
            format=FORMAT_DOCX, status=STATUS_CANCELLED,
            message="已取消：本次未生成新的 Word 成果（上次有效输出保留）",
        ), ""
    source_output = None
    pending = False
    if result.success and result.output_path and Path(result.output_path).is_file():
        source_output = Path(result.output_path)
    elif result.pending_output_path and Path(result.pending_output_path).is_file():
        source_output = Path(result.pending_output_path)
        pending = True
    elif result.output_path and Path(result.output_path).is_file():
        source_output = Path(result.output_path)
        pending = not is_formal_docx(source_output)
    elif getattr(paths, "output_docx", None) and paths.output_docx.is_file():
        source_output = paths.output_docx
        pending = True
    elif getattr(paths, "diagnostic_docx", None) and paths.diagnostic_docx.is_file():
        source_output = paths.diagnostic_docx
        pending = True
    failed_ev = next((ev for ev in result.events if ev.status == "failed"), None)
    failed_stage = ""
    error_code = ""
    locations: List[Dict[str, Any]] = []
    if failed_ev is not None:
        failed_stage = failed_ev.stage
        error_code = failed_ev.error_code or result.error_code or ""
        if isinstance(failed_ev.metrics, dict):
            raw_locs = failed_ev.metrics.get("locations")
            if isinstance(raw_locs, list):
                locations = _map_locations(raw_locs, snapshot, manifest)
    elif not result.success:
        failed_stage = result.last_stage.stage if result.last_stage else ""
        error_code = result.error_code or ""

    if failed_ev is not None and failed_ev.stage == "word_refresh":
        detail = " ".join(str(failed_ev.detail or "").split())
        if len(detail) > 160:
            detail = detail[:160] + "…"
        refresh_note = "Word 刷新失败（{0}）：{1}".format(
            failed_ev.error_code or result.error_code or "未知错误码",
            detail or "原因未记录",
        )
    elif result.error_code == "E5003" or (
        failed_ev is not None and failed_ev.status == "cancelled"
    ):
        refresh_note = "Word 刷新已取消（E5003）"

    if source_output is None:
        detail = (failed_ev.detail if failed_ev and failed_ev.detail else "") or (result.last_stage.detail if result.last_stage else "构建未产出可用文件")
        return FormatResult(
            format=FORMAT_DOCX, status=STATUS_FAILED, error_code=error_code,
            message=detail or "构建失败", backend="kernel",
            failed_stage=failed_stage, locations=locations,
        ), ""
    target = fresh_output_path(destination / "{0}.docx".format(stem))
    try:
        shutil.copy2(str(source_output), str(target))
    except OSError as exc:
        return FormatResult(
            format=FORMAT_DOCX, status=STATUS_FAILED, error_code="E8001",
            message="无法写入导出目录：{0}".format(exc), backend="kernel",
            failed_stage="destination",
        ), ""
    formal = bool(use_refresh and is_formal_docx(source_output))
    status = STATUS_READY if formal else STATUS_PENDING_REFRESH
    warnings: List[str] = []
    if pending or not formal:
        warnings.append("Word 字段/页码待刷新（可读稿已可打开）")
        if not use_refresh or not result.success:
            warnings.append("已生成可用 Word 文档（本机 Word 刷新未完成或校验告警，打开后可按 Ctrl+A → F9 更新目录页码）")
    if snapshot.unsavedChapters:
        warnings.append("本轮包含未保存编辑 {0} 章".format(len(snapshot.unsavedChapters)))

    # CORE-G：有限排版（默认沿用底模；正文自适应才调整）。
    layout_outcome = _apply_layout(target, request, snapshot)
    if layout_outcome is not None:
        # 结果页要能看到“这次排版做了什么”（沿用底模时也会有一行说明）。
        warnings.extend(layout_outcome.summary_lines()[:5])
        warnings.extend(layout_outcome.warnings[:5])
        if layout_outcome.oversized:
            warnings.append("超宽内容已保留并定位：{0} 处".format(len(layout_outcome.oversized)))
        if not layout_outcome.ok and layout_outcome.message:
            warnings.append(layout_outcome.message)
    # MAIN2-E 5.2：版式在登记**之前**定稿——先写文件，再登记 hash/正式状态。
    # 兼容入口若在刷新后才改版式（``rewritten``），再次有界刷新；无法刷新时
    # 明确标“待刷新”，绝不沿用旧正式状态。
    if (layout_outcome is not None and getattr(layout_outcome, "rewritten", False)
            and formal and use_refresh):
        refreshed = _refresh_after_layout(manifest, paths, target, word_report)
        if refreshed:
            warnings.append("版式在 Word 刷新后应用，已再次有界刷新目录/页码")
        else:
            formal = False
            status = STATUS_PENDING_REFRESH
            warnings.append(
                "版式在 Word 刷新后应用，未能再次刷新：本稿标为待刷新（不沿用旧正式状态）"
            )
    if refresh_note and refresh_note not in warnings:
        warnings.append(refresh_note)
    if formal:
        # 正式状态记录随源文件在快照项目目录；目标目录需要自己的记录，
        # 否则下游（按包正式化/复核）会把已刷新的正式稿误判为待刷新。
        # 顺序固定：版本/内容/刷新 → 版式定稿 → 登记最终字节。
        try:
            from doc_tool.domain.output_state import write_state

            write_state(
                str(target), formal=True, diagnostic=False,
                app_version=APP_VERSION,
                commit=_export_commit_id(),
                schema_version=int(getattr(manifest, "schemaVersion", 0) or 0),
                stages=None, compute_hash=True,
            )
        except Exception as exc:  # noqa: BLE001 - 文件/刷新与正式登记是不同事实
            formal = False
            status = STATUS_PENDING_REGISTRATION
            warnings.append("正式状态登记未完成（成果可打开）：{0}".format(exc))
    # 阶段事实与清理结论进入提醒：结果页/成果页据此说明“卡在哪一步”。
    if refresh:
        stage_lines = word_report.stage_lines()
        if stage_lines:
            warnings.append("Word 阶段：" + "；".join(stage_lines[-4:]))
        if word_report.residual:
            warnings.append("Word 残留待处理：{0}".format(
                word_report.residualDetail or "无法证明归属，未清理用户 Word"
            ))
        if word_facts is not None:
            word_facts["stages"] = list(stage_lines)
            word_facts["refresh"] = word_report.to_dict()
    return FormatResult(
        format=FORMAT_DOCX, status=status, path=str(target),
        sha256=sha256_file(target), backend="kernel", formal=formal,
        warnings=warnings,
        message=(
            "正式状态登记待完成（可读稿已刷新）" if status == STATUS_PENDING_REGISTRATION
            else "" if formal
            else (refresh_note or "目录/页码待刷新")
        ),
        failed_stage=failed_stage,
        error_code=error_code,
        locations=locations,
    ), str(target)


def is_formal_docx(path) -> bool:
    """正式稿判定（单一入口：便于测试替换，不复制状态逻辑）。"""
    from doc_tool.domain.output_state import is_formal_success

    return bool(is_formal_success(path))


def _refresh_with_word(manifest, paths, output_override=None, report=None):
    """单一刷新入口（便于替换/测试）：复用既有 kernel 适配。"""
    from doc_tool.adapters.kernel import refresh_with_project

    return refresh_with_project(
        manifest, paths, output_override=output_override, report=report,
    )


def _refresh_after_layout(manifest, paths, target: Path, word_report) -> bool:
    """版式后置修改后再次有界刷新；返回是否刷新成功（失败标待刷新）。"""
    try:
        from doc_tool.domain.word_operations import WordOperationReport

        follow = WordOperationReport(
            operation="word-refresh:after-layout", source="", target=str(target),
        )
        ok, _reason = _refresh_with_word(
            manifest, paths, output_override=str(target), report=follow.to_dict(),
        )
        return bool(ok)
    except Exception as exc:  # noqa: BLE001 - 刷新失败不推翻已生成文件
        if word_report is not None:
            word_report.stage("process", "版式后再次刷新失败：{0}".format(exc), outcome="failed")
        return False


def _collected_word_report(result, word_report) -> None:
    """把管线本轮 Word 事实并入出稿报告对象（缺字段保持未知）。"""
    payload = dict(getattr(result, "wordRefresh", {}) or {})
    if not payload:
        return
    word_report.operation = str(payload.get("operation") or word_report.operation)
    word_report.timeoutStage = str(payload.get("timeoutStage") or "")
    word_report.timeoutDetail = str(payload.get("timeoutDetail") or "")
    word_report.cleanup = str(payload.get("cleanup") or "")
    word_report.residual = bool(payload.get("residual"))
    word_report.residualDetail = str(payload.get("residualDetail") or "")
    for item in payload.get("stages") or []:
        if not isinstance(item, dict):
            continue
        word_report.stage(
            str(item.get("stage") or ""), str(item.get("detail") or ""),
            outcome=str(item.get("outcome") or "done"),
            elapsed=float(item.get("elapsedSeconds") or 0.0),
        )


def _apply_layout(target: Path, request: ExportRequest, snapshot: EffectiveSnapshot):
    """按请求把有限排版应用到本轮 DOCX；沿用底模时不改写产物。"""
    from doc_tool.application.export.layout_profile import LayoutProfile, apply_layout_to_docx

    profile = LayoutProfile.from_dict(request.layout)
    if request.layout_profile == "body-adaptive" and profile.is_template:
        profile = LayoutProfile.body_adaptive()
    if profile.is_template and not profile.landscape_chapters and not profile.page_break_before_chapter:
        return None
    titles = [item.title for item in snapshot.chapters if item.title]
    try:
        return apply_layout_to_docx(target, profile, chapter_titles=titles)
    except Exception as exc:  # noqa: BLE001 - 排版失败保留原产物
        from doc_tool.application.export.layout_profile import LayoutOutcome

        return LayoutOutcome(ok=False, message="排版未应用，已保留原产物：{0}".format(exc))


def _run_html(
    snapshot: EffectiveSnapshot,
    destination: Path,
    *,
    cancel_token: Optional[CancellationToken],
    progress,
) -> FormatResult:
    from doc_tool.application.export.readonly_html import export_readonly_html

    work = Path(snapshot.workDir)
    content_root = work / "content"
    assets_root = work / "assets"
    if progress is not None:
        try:
            progress("html", "开始生成离线 HTML")
        except Exception:
            pass
    try:
        result = export_readonly_html(
            content_root, assets_root, destination / "html", "",
            omitted_unsaved=tuple(snapshot.unsavedChapters), cancel_token=cancel_token,
            document_assets=True,
        )
    except Exception as exc:  # noqa: BLE001 - 单格式失败不影响其它成果
        return FormatResult(
            format=FORMAT_HTML, status=STATUS_FAILED, backend="offline-html",
            message=str(exc) or type(exc).__name__,
        )
    index = Path(result.directory) / "index.html"
    warnings = ["离线 HTML 为静态快照，版式与 Word 不完全一致"]
    for item in list(result.warnings)[:5]:
        message = item.get("message") if isinstance(item, dict) else str(item)
        if message:
            warnings.append(str(message))
    return FormatResult(
        format=FORMAT_HTML, status=STATUS_READY, path=str(index),
        sha256=sha256_file(index), backend="offline-html", warnings=warnings,
    )


def _run_pdf(
    docx_path: str,
    destination: Path,
    stem: str,
    *,
    cancel_token: Optional[CancellationToken],
    progress,
) -> FormatResult:
    if not docx_path or not Path(docx_path).is_file():
        return FormatResult(
            format=FORMAT_PDF, status=STATUS_PENDING_CONVERT,
            message="缺少本轮 DOCX，PDF 待转换（可稍后补）",
        )
    if not _word_available():
        return FormatResult(
            format=FORMAT_PDF, status=STATUS_PENDING_CONVERT,
            message="本机没有可用的 Microsoft Word，PDF 待转换（Word/HTML 已可用）",
        )
    if progress is not None:
        try:
            progress("pdf", "开始由本轮 Word 转换 PDF")
        except Exception:
            pass
    from doc_tool.application.convert import convert_paths

    batch = convert_paths(
        [Path(docx_path)], target_format="pdf", output_dir=destination,
        cancel_token=cancel_token,
    )
    for record in getattr(batch, "records", []) or []:
        if getattr(record, "ok", False) and getattr(record, "target", None):
            target = Path(record.target)
            if target.is_file():
                return FormatResult(
                    format=FORMAT_PDF, status=STATUS_READY, path=str(target),
                    sha256=sha256_file(target), backend="word-com",
                )
        return FormatResult(
            format=FORMAT_PDF, status=STATUS_PENDING_CONVERT,
            error_code=getattr(record, "error_code", "") or "",
            message=getattr(record, "detail", "") or "PDF 转换未完成（可稍后补）",
            backend="word-com",
        )
    return FormatResult(
        format=FORMAT_PDF, status=STATUS_PENDING_CONVERT,
        message="PDF 转换不可用（可稍后补）", backend="word-com",
    )


def _run_source_zip(
    snapshot: EffectiveSnapshot,
    request: ExportRequest,
    destination: Path,
    stem: str,
    *,
    progress=None,
) -> FormatResult:
    if progress is not None:
        try:
            progress("zip", "开始生成源码包")
        except Exception:
            pass
    try:
        from doc_tool.application.source_package import build_source_package
    except Exception as exc:  # noqa: BLE001 - 未实现时明确未执行
        return FormatResult(
            format=FORMAT_SOURCE_ZIP, status=STATUS_SKIPPED,
            message="源码包能力不可用：{0}".format(exc),
        )
    target = fresh_output_path(destination / "{0}-源码包.zip".format(stem))
    outcome = build_source_package(
        Path(snapshot.workDir), target,
        scope=snapshot.scope, include_original=bool(request.include_original),
        chapters=[item.rel_path for item in snapshot.chapters],
    )
    if not outcome.ok:
        return FormatResult(
            format=FORMAT_SOURCE_ZIP, status=STATUS_FAILED,
            message=outcome.message or "源码包生成失败",
            warnings=list(outcome.warnings)[:5],
        )
    return FormatResult(
        format=FORMAT_SOURCE_ZIP, status=STATUS_READY, path=str(outcome.path),
        sha256=sha256_file(outcome.path), backend="zip",
        warnings=list(outcome.warnings)[:5],
    )


# --- 主入口 ---


def run_project_export(
    request: ExportRequest,
    *,
    buffer_texts: Optional[Dict[str, str]] = None,
    cancel_token: Optional[CancellationToken] = None,
    progress: Optional[Callable[[str, str], None]] = None,
    pipeline_progress: Optional[Callable[[str, str, str], None]] = None,
    skip_word_refresh: bool = False,
    prior: Optional[ExportReport] = None,
    only_formats: Optional[Sequence[str]] = None,
    word_available: Optional[bool] = None,
    expected_hashes: Optional[Dict[str, str]] = None,
    on_round_progress: Optional[Callable[[ExportReport], None]] = None,
    source_branch: str = "",
) -> ExportReport:
    """执行一次统一出稿（多格式、同源、部分成功保留）。

    ``skip_word_refresh=True`` 时即使本机有 Word 也只做诊断构建（CLI/测试用）。
    ``prior`` 提供上一轮报告时复用其快照工作目录与 DOCX 做“只补失败格式”。
    """
    project_root = Path(prior.projectRoot or request.project_root) if prior is not None else Path(request.project_root)
    from doc_tool.domain.manifest import ProjectManifest
    from doc_tool.domain.paths import ProjectPaths

    exec_id = new_execution_id()
    paths = ProjectPaths(project_root)
    preferred = Path(request.destination or (prior.destination if prior else "")) if (
        request.destination or (prior and prior.destination)
    ) else paths.output_dir
    destination, fallback_note = resolve_export_directory(
        preferred, [paths.output_dir, _default_user_export_dir()],
    )
    snapshot: Optional[EffectiveSnapshot] = None
    origin_known = prior is None or bool(
        prior.roundId and prior.captureId
        and (not request.capture_id or request.capture_id == prior.captureId)
    )
    if prior is not None:
        # 补原轮只恢复原输入；缺快照不能通过采集当前正文“修好”旧轮。
        request = replace(
            request,
            project_root=str(project_root),
            scope=prior.scope,
            source_mode=prior.sourceMode,
            output_name=prior.outputName or request.output_name,
            template_selection=prior.templateSelection or request.template_selection,
        )
        if origin_known:
            snapshot = _snapshot_from_prior(prior, request)
        if snapshot is not None:
            mark_source_updated(snapshot)
        report = replace(
            prior, destination=str(destination), results=list(prior.results),
            warnings=list(prior.warnings),
            sourceUpdated=prior.sourceUpdated or bool(snapshot and snapshot.sourceUpdated),
        )
        if snapshot is None:
            note = "原轮捕获不可用：保留已有成果，需要原正文的格式可按当前内容生成新轮。"
            if not origin_known:
                note = "原轮来源身份缺失或不匹配：保留已有成果，请按当前内容生成新轮。"
            if note not in report.warnings:
                report.warnings.append(note)
    else:
        formats_preview = normalize_formats(only_formats if only_formats is not None else request.formats)
        if FORMAT_DOCX in formats_preview and pipeline_progress is not None:
            _emit_progress(pipeline_progress, "prepare", "started", "正在准备导出内容快照…")
        exec_id = new_execution_id()
        manifest = ProjectManifest.load(project_root)
        snapshot = None
        try:
            snapshot = capture_snapshot(
                project_root,
                scope=request.scope,
                source_mode=request.source_mode,
                buffer_texts=buffer_texts,
                external_destination=str(destination) if request.destination else "",
                cancel_token=cancel_token,
                variant_id=str(getattr(request, "variant_id", "") or ""),
                expected_hashes=expected_hashes,
                template_selection=request.effective_template_selection(),
            )
        except Exception as exc:
            fail_report = ExportReport(
                executionId=exec_id,
                captureId="",
                roundId=new_round_id(),
                projectRoot=str(project_root),
                destination=str(destination),
                scope=request.scope,
                sourceMode=request.source_mode,
                warnings=[str(exc)],
                templateSelection=request.effective_template_selection(),
            )
            diag = ExportDiagnostics(
                executionId=exec_id,
                roundId=fail_report.roundId,
                captureId="",
                stages=[{"stage": "prepare", "status": "failed", "message": str(exc), "errorCode": "E1001"}],
                failedStage="prepare",
                errorCode="E1001",
                message="输入准备失败: {0}".format(exc),
            )
            # 安全落盘
            try:
                diag_dir = Path(destination) / "diagnostics" / exec_id
                if diag.save(diag_dir):
                    fail_report.diagnosticsPath = diag.savedPath
                    fail_report.diagnosticsMdPath = diag.markdownPath
            except Exception:
                pass
            fail_report.diagnostics = diag.to_dict()
            formats_preview = normalize_formats(only_formats if only_formats is not None else request.formats)
            for fmt in formats_preview:
                fail_report.results.append(
                    FormatResult(
                        format=fmt,
                        status=STATUS_FAILED,
                        error_code="E1001",
                        message="输入准备失败: {0}".format(exc),
                        failed_stage="prepare",
                    )
                )
            write_export_index(fail_report, destination)
            return fail_report
        manifest = _prepare_snapshot_document(snapshot, request)
        if FORMAT_DOCX in formats_preview and pipeline_progress is not None:
            _emit_progress(pipeline_progress, "prepare", "succeeded", "导出内容快照已就绪")
        report = ExportReport(
            captureId=snapshot.captureId,
            variantId=str(getattr(snapshot, "variantId", "") or ""),
            variantApplied=bool(getattr(snapshot, "variantApplied", False)),
            scope=snapshot.scope,
            sourceMode=snapshot.sourceMode,
            destination=str(destination),
            projectRoot=str(project_root),
            strict=bool(request.strict),
            documentType=manifest.documentType,
            documentVersion=manifest.documentVersion,
            snapshotWorkDir=snapshot.workDir,
            unsavedChapters=list(snapshot.unsavedChapters),
            omittedChapters=list(snapshot.omittedChapters),
            sourceUpdated=snapshot.sourceUpdated,
            readonlyProject=snapshot.readonlyProject,
            warnings=list(snapshot.warnings) + list(getattr(snapshot, "variantWarnings", []) or []),
            templateSelection=snapshot.templateSelection,
            templateHash=snapshot.templateHash,
        )
        report.outputName = _output_stem(manifest, request, snapshot)
    if fallback_note:
        report.warnings.append(fallback_note)

    formats = normalize_formats(only_formats if only_formats is not None else request.formats)
    if prior is None and FORMAT_SOURCE_ZIP in formats and request.document_version is not None:
        report.warnings.append("源码包保留原修订记录；重新构建时版本仍以修订记录为准。")
    # 旧 DOCX 必须与该轮登记的 hash 相符；文件存在不等于仍是原轮输入。
    docx_path = _verified_docx_path(prior) if prior is not None and origin_known else ""
    # V4.0 40-D：本轮 Word 阶段事实（由 _run_docx 填充，缺项表示本轮未刷新/未知）。
    word_facts: Dict[str, object] = {}
    report.sourceBranch = prior.sourceBranch if prior is not None else source_branch

    def publish_progress() -> None:
        if on_round_progress is None:
            return
        display = list(report.results)
        display.extend(
            FormatResult(format=fmt, status="in-progress")
            for fmt in formats if report.result_for(fmt) is None
        )
        on_round_progress(replace(report, results=display, docxPath=docx_path))

    publish_progress()
    for fmt in formats:
        previous = report.result_for(fmt)
        if cancel_token is not None:
            try:
                cancel_token.check_cancel()
            except Exception:  # noqa: BLE001 - 取消保留已完成格式
                if previous is None or not previous.usable:
                    report.results = [item for item in report.results if item.format != fmt]
                    report.results.append(FormatResult(
                        format=fmt, status=STATUS_CANCELLED, message="已取消，其它已完成格式保留",
                    ))
                continue
        try:
            if snapshot is None and (fmt != FORMAT_PDF or not docx_path):
                result = _unavailable_original_result(fmt, previous)
            elif fmt == FORMAT_DOCX:
                result, new_docx_path = _run_docx(
                    snapshot, request, destination, report.outputName,
                    refresh=bool(request.refresh) and not skip_word_refresh,
                    skip_word_refresh=skip_word_refresh,
                    cancel_token=cancel_token, progress=progress,
                    pipeline_progress=pipeline_progress,
                    word_available=word_available,
                    word_facts=word_facts,
                )
                docx_path = new_docx_path or docx_path
            elif fmt == FORMAT_HTML:
                if pipeline_progress is not None:
                    _emit_progress(pipeline_progress, "html", "started", "正在生成离线 HTML…")
                result = _run_html(snapshot, destination, cancel_token=cancel_token, progress=progress)
                if pipeline_progress is not None:
                    _emit_progress(
                        pipeline_progress, "html",
                        "succeeded" if result.usable else "failed",
                        result.message or "离线 HTML 已生成",
                    )
            elif fmt == FORMAT_PDF:
                if prior is not None and not docx_path:
                    result = _unavailable_original_result(fmt, previous)
                elif skip_word_refresh:
                    result = FormatResult(
                        format=FORMAT_PDF,
                        status=STATUS_PENDING_CONVERT,
                        message="跳过 Word 刷新环境，PDF 待转换（后续可补）。",
                    )
                else:
                    if pipeline_progress is not None:
                        _emit_progress(pipeline_progress, "pdf", "started", "正在由 Word 转换 PDF…")
                    result = _run_pdf(
                        docx_path, destination, report.outputName,
                        cancel_token=cancel_token, progress=progress,
                    )
                    if pipeline_progress is not None:
                        _emit_progress(
                            pipeline_progress, "pdf",
                            "succeeded" if result.usable else "failed",
                            result.message or "PDF 转换完成",
                        )
            elif fmt == FORMAT_SOURCE_ZIP:
                if pipeline_progress is not None:
                    _emit_progress(pipeline_progress, "source-zip", "started", "正在生成源码包…")
                result = _run_source_zip(snapshot, request, destination, report.outputName, progress=progress)
                if pipeline_progress is not None:
                    _emit_progress(
                        pipeline_progress, "source-zip",
                        "succeeded" if result.usable else "failed",
                        result.message or "源码包生成完成",
                    )
            else:
                result = FormatResult(
                    format=fmt, status=STATUS_SKIPPED, message="未知格式：{0}".format(fmt),
                )
        except Exception as exc:  # noqa: BLE001 - 单格式异常不得丢掉其它已完成成果
            # MAIN-E 5.4：一个格式的实现异常（磁盘/编码/第三方库）之前会中断整轮，
            # 已生成的 DOCX/HTML 结果连同报告一起丢失。这里转成该格式的失败结果，
            # 其余格式继续生成，已有可读成果与真实状态都保留。
            result = FormatResult(
                format=fmt, status=STATUS_FAILED, error_code="E9001",
                message="该格式生成异常：{0}".format(exc),
                warnings=[str(exc)],
            )
            if fmt == FORMAT_DOCX:
                docx_path = docx_path or (prior.docxPath if prior else "")
        if prior is not None and previous is not None and previous.usable and not result.usable and Path(previous.path).is_file():
            message = "本次补格式未完成：{0}；已有文件保留。".format(result.message or result.label())
            result = replace(
                previous, message=message, error_code=result.error_code,
                warnings=list(previous.warnings) + [message],
            )
        if previous is not None:
            result.attempts = previous.attempts + 1
        report.results = [item for item in report.results if item.format != fmt]
        report.results.append(result)
        publish_progress()

    report.docxPath = docx_path or (prior.docxPath if prior else "")
    # V4.0 40-D：阶段事实进入成果页/结果页，说明“卡在哪一步、是否已清理”。
    report.wordStages = [str(item) for item in (word_facts.get("stages") or [])]
    payload = word_facts.get("refresh")
    if isinstance(payload, dict):
        report.wordRefresh = dict(payload)
    if report.strict and report.strict_violations():
        report.warnings.append("严格模式：{0} 未达到正式要求".format(
            "、".join(format_label(item) for item in report.strict_violations())
        ))
    docx_result = report.result_for(FORMAT_DOCX)
    if (
        docx_result is not None
        and docx_result.status == STATUS_PENDING_REFRESH
        and docx_result.message
    ):
        note = "Word 刷新未完成：{0}".format(docx_result.message)
        if note not in report.warnings:
            report.warnings.append(note)
    report.executionId = exec_id
    tpl_sel = report.templateSelection
    diag = ExportDiagnostics(
        executionId=exec_id,
        roundId=report.roundId,
        captureId=report.captureId,
        createdAt=report.createdAt,
        failedStage="",
        errorCode="",
        message="本次导出执行完成（共 {0} 个格式）".format(len(report.results)),
        stages=[
            {"stage": "prepare", "status": "succeeded", "message": "正文与快照准备完成"},
        ],
        resources=[
            {
                "reference": tpl_sel.display_label(),
                "source_kind": "template:{0}".format(tpl_sel.kind),
                "resolved_path": desensitize_path(
                    tpl_sel.saved_as_path or tpl_sel.template_path or "", str(project_root)
                ),
                "sha256": tpl_sel.template_sha256,
            }
        ],
    )
    for r in report.results:
        diag.stages.append({
            "stage": r.format,
            "status": r.status,
            "message": r.message or ("生成成功" if r.usable else "未达到就绪状态"),
            "errorCode": r.error_code,
        })
        if r.failed_stage and not diag.failedStage:
            diag.failedStage = r.failed_stage
            diag.errorCode = r.error_code
            if not r.usable:
                diag.message = r.message or "格式 {0} 导出未成功".format(r.format)
        elif not r.usable and not diag.failedStage:
            diag.failedStage = r.failed_stage or r.format
            diag.errorCode = r.error_code
            diag.message = r.message or "格式 {0} 导出未成功".format(r.format)
        for loc in r.locations:
            if loc not in diag.locations:
                diag.locations.append(loc)
    if diag.failedStage in ("validate_pre", "validate_post") and report.snapshotWorkDir:
        val_name = (
            "{0}-validation-pre.md" if diag.failedStage == "validate_pre" else "{0}-validation.md"
        ).format(report.documentType)
        val_report = Path(report.snapshotWorkDir) / "logs" / val_name
        if val_report.is_file():
            ref = desensitize_path(str(val_report), str(project_root))
            if ref and ref not in diag.reportRefs:
                diag.reportRefs.append(ref)
    try:
        diag_dir = Path(destination) / "diagnostics" / exec_id
        if diag.save(diag_dir):
            report.diagnosticsPath = diag.savedPath
            report.diagnosticsMdPath = diag.markdownPath
    except Exception:
        pass
    report.diagnostics = diag.to_dict()

    write_export_index(report, destination)
    return report


def report_docx_path(report: Optional[ExportReport]) -> str:
    if report is None:
        return ""
    if report.docxPath and Path(report.docxPath).is_file():
        return report.docxPath
    result = report.result_for(FORMAT_DOCX)
    if result is not None and result.path and Path(result.path).is_file():
        return result.path
    return ""


def _verified_docx_path(report: ExportReport) -> str:
    result = report.result_for(FORMAT_DOCX)
    if result is None or not result.path or not result.sha256:
        return ""
    return result.path if sha256_file(Path(result.path)) == result.sha256 else ""


def _unavailable_original_result(fmt: str, previous: Optional[FormatResult]) -> FormatResult:
    message = "无法恢复该格式的原轮输入；旧成果保留，可按当前内容生成新轮。"
    if previous is not None and previous.usable and Path(previous.path).is_file():
        # 可读 Word 的待刷新状态仍保留，不因本次补缺失败隐藏已生成文件。
        return replace(previous, message=message, warnings=list(previous.warnings) + [message])
    return FormatResult(
        format=fmt, status=STATUS_PENDING_CONVERT if fmt == FORMAT_PDF else STATUS_FAILED,
        message=message, error_code="export-origin-unavailable",
    )


def _snapshot_from_prior(prior: ExportReport, request: ExportRequest) -> Optional[EffectiveSnapshot]:
    """复用上一轮快照工作目录（补格式时保证仍用原轮正文与冻结模板）。"""
    if not prior.snapshotWorkDir or not prior.roundId or not prior.captureId:
        return None
    work = Path(prior.snapshotWorkDir)
    if not (work / "project.yml").is_file() or not (work / "content").is_dir():
        return None
    from doc_tool.domain.manifest import ProjectManifest

    try:
        work_manifest = ProjectManifest.load(work)
    except Exception:  # noqa: BLE001 - 旧快照不可读时保留已有成果及独立可补格式
        return None

    # 校验原轮冻结的快照模板仍在且摘要未被篡改；缺失时绝不静默回退当前项目模板。
    snap_tpl = work / "template" / "template.docx"
    expected_tpl_sha = prior.templateHash or prior.templateSelection.template_sha256
    if expected_tpl_sha:
        if not snap_tpl.is_file() or sha256_file(snap_tpl) != expected_tpl_sha:
            return None
    elif not prior.templateSelection.is_project_default and not snap_tpl.is_file():
        return None

    snapshot = EffectiveSnapshot(
        captureId=prior.captureId,
        scope=prior.scope,
        sourceMode=prior.sourceMode,
        documentType=prior.documentType,
        projectRoot=request.project_root,
        workDir=str(work),
        omittedChapters=list(prior.omittedChapters),
        unsavedChapters=list(prior.unsavedChapters),
        readonlyProject=prior.readonlyProject,
        warnings=list(prior.warnings),
        variantId=prior.variantId,
        variantApplied=prior.variantApplied,
        templateSelection=prior.templateSelection,
        templateHash=expected_tpl_sha,
        headingStyles=dict(work_manifest.headingStyles or {}),
        bodyStyle=work_manifest.bodyStyle or "",
    )
    from doc_tool.application.effective_snapshot import discover_scope_chapters

    content_root = work / "content"
    items = discover_scope_chapters(content_root, prior.scope, manifest=work_manifest)
    for rel_path, path in items:
        snapshot.chapters.append(_chapter_stub(rel_path, path))
    return snapshot if snapshot.chapters else None


def _chapter_stub(rel_path: str, path: Path):
    from doc_tool.application.effective_snapshot import SnapshotChapter
    from doc_tool.application.intake_contract import sha256_text

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    digest = sha256_text(text)
    return SnapshotChapter(
        rel_path=rel_path, title=Path(rel_path).stem, contentHash=digest,
        diskHash=digest, source=SOURCE_MODE_SAVED, location={"relPath": rel_path},
    )


def retry_export_formats(
    report: ExportReport,
    formats: Sequence[str],
    *,
    request: Optional[ExportRequest] = None,
    buffer_texts: Optional[Dict[str, str]] = None,
    cancel_token: Optional[CancellationToken] = None,
    progress: Optional[Callable[[str, str], None]] = None,
    pipeline_progress: Optional[Callable[[str, str, str], None]] = None,
    skip_word_refresh: bool = False,
) -> ExportReport:
    """仅补失败/待转换格式：使用原轮快照与 DOCX，不混入当前新正文。"""
    effective = request or ExportRequest(
        project_root=report.projectRoot, formats=list(formats), scope=report.scope,
        source_mode=report.sourceMode, destination=report.destination,
        output_name=report.outputName, strict=report.strict,
        template_selection=report.templateSelection,
    )
    if not effective.project_root:
        raise ValueError("补格式需要原轮项目位置：请从结果页或索引文件恢复报告。")
    return run_project_export(
        effective, buffer_texts=buffer_texts, cancel_token=cancel_token,
        progress=progress, pipeline_progress=pipeline_progress,
        skip_word_refresh=skip_word_refresh,
        prior=report, only_formats=list(formats),
    )


__all__ = [
    "INDEX_NAME", "INDEX_SCHEMA_VERSION", "ExportReport", "write_export_index",
    "read_export_index", "run_project_export", "retry_export_formats",
    "report_docx_path",
]
