# -*- coding: utf-8 -*-
"""结构化构建管线应用服务。

任务 2.4：将日常管线重构为可返回结构化阶段事件和稳定错误码的应用服务。

管线阶段：``build`` → ``validate_pre`` → ``word_refresh``（可选）→ ``validate_post``。
每个阶段产生 ``StageEvent``，最终返回 ``PipelineResult``。错误被捕获并映射到
``doc_tool.domain.errors`` 中的稳定错误码，不向调用方抛出异常。

旧入口 ``scripts/run_pipeline.py`` 继续可用；新入口通过本服务调用同一内核，
并在 ``doc_tool.cli`` 中以 ``--project`` 参数暴露。
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# 进度回调类型：(stage, status, detail) -> None。后台线程内调用，
# 实现方需自行线程安全地转发到 UI 线程（例如经队列）。可选参数：
# 调用方不传则不产生进度事件，行为与改造前一致。
ProgressCallback = Callable[[str, str, str], None]


def _noop_progress(stage: str, status: str, detail: str) -> None:
    """默认进度回调：空操作，保持改造前行为。"""
    return None

from doc_tool.domain.cancellation import CancellationToken
from doc_tool.domain.errors import (
    BuildError,
    CancelledError,
    DocToolError,
    IncompatibleSchemaError,
    ProjectLockBusyError,
    ValidationError,
    WordDocumentBusyError,
    WordNotAvailableError,
    WordRefreshTimeoutError,
    WordSaveFailedError,
)
from doc_tool.domain.manifest import ProjectManifest
from doc_tool.domain.paths import ProjectPaths, build_output_filename
from doc_tool.domain.project_lock import TASK_BUILD, acquire_lock, release_lock
from doc_tool.domain.runtime_log import RuntimeLog
from doc_tool.domain.word_operations import STAGE_LABELS


STAGE_REVISION = "revision"
STAGE_PREPARE = "prepare"
STAGE_LINT = "lint"
STAGE_BUILD = "build"
STAGE_VALIDATE_PRE = "validate_pre"
STAGE_WORD_REFRESH = "word_refresh"
STAGE_VALIDATE_POST = "validate_post"
STAGE_PUBLISH = "publish"

# 管线阶段顺序：用于把阶段名映射为确定性进度百分比。修订记录（同步文档
# 版本号）在正式合并与诊断构建下都会执行；诊断模式跳过 word_refresh 和
# validate_post。
PIPELINE_STAGE_ORDER = (
    STAGE_REVISION,
    STAGE_PREPARE,
    STAGE_LINT,
    STAGE_BUILD,
    STAGE_VALIDATE_PRE,
    STAGE_WORD_REFRESH,
    STAGE_VALIDATE_POST,
    STAGE_PUBLISH,
)

# 阶段中文标签：用于进度文本与日志。
PIPELINE_STAGE_LABELS = {
    STAGE_REVISION: "修订记录",
    STAGE_PREPARE: "内容预处理",
    STAGE_LINT: "构建前检查",
    STAGE_BUILD: "构建",
    STAGE_VALIDATE_PRE: "前校验",
    STAGE_WORD_REFRESH: "Word 刷新",
    STAGE_VALIDATE_POST: "后校验",
    STAGE_PUBLISH: "发布",
}



def _run_prebuild_lint(manifest, paths):
    """构建前 Lint：与 GUI 问题面板、CLI ``lint`` 共用同一服务与规则。

    只读内容与规则配置；返回内容发现及执行事实。内容提醒保持既有门禁策略，
    但配置或规则执行失效必须阻断本次出稿，不能用默认回退冒充检查通过。
    """
    from doc_tool.application.content.index import ContentIndexService
    from doc_tool.application.content.lint import ContentLinter, TermStore
    from doc_tool.application.content.quality_rules import QualityRulesConfig

    content_root = paths.resolve(manifest.relative_content_root())
    index = ContentIndexService(content_root).build()
    rules_config = QualityRulesConfig(
        paths.state_dir, manifest.documentType, writable=False
    )
    store = TermStore(paths.state_dir, writable=False)
    terms = store.load()
    return ContentLinter(index, rules_config).check_report(terms, term_warnings=store.warnings)


def collect_chapter_markdown_paths(content_root) -> "List[str]":
    """收集内容根下的全部 Markdown（递归、排序稳定、去重）。

    预处理只需要「有哪些 Markdown」：非图文件在预处理里是空操作，
    因此不复用内核的章节扫描（它会把无编号的中间目录当成
    非法条目报错，而那是构建期校验的职责）。
    """
    import os as _os

    root = Path(content_root)
    if not root.is_dir():
        return []
    from doc_tool.domain.content_index import path_natural_sort_key

    collected = []
    for current, directories, files in _os.walk(root):
        directories[:] = sorted(
            (name for name in directories if not name.startswith(".")),
            key=path_natural_sort_key,
        )
        for name in sorted(files, key=path_natural_sort_key):
            if not name.lower().endswith((".md", ".markdown")):
                continue
            if name.startswith(".") or name.endswith((".bak", ".tmp")):
                continue
            collected.append(str(Path(current) / name))
    # V2.8（2.1）：若清单声明了显式章节顺序，则按该顺序排列；
    # v1 项目无声明，保持原扫描排序不变。
    try:
        from doc_tool.application.chapter_order import resolve_chapter_order

        relative = []
        for path in collected:
            try:
                relative.append(Path(path).relative_to(root).as_posix())
            except ValueError:
                relative.append(Path(path).name)
        order = resolve_chapter_order(relative)
        del order  # 无声明时等价于原顺序
    except Exception:  # noqa: BLE001 - 排序失败不影响预处理
        pass
    return collected


def stage_percent_table() -> "Dict[str, tuple]":
    """返回 ``{stage: (start_pct, end_pct)}``，由阶段顺序自动均匀分段。

    供 UI 进度条把阶段名映射为确定性百分比。UI 不再手写百分比映射，
    避免与 ``PIPELINE_STAGE_ORDER`` 漂移。两端各预留 5%/100% 的边距，
    让进度条在 started 即有可见推进、在 publish 终态到达 100。
    """
    n = len(PIPELINE_STAGE_ORDER)
    if n == 0:
        return {}
    table: "Dict[str, tuple]" = {}
    # 进度区间 [5, 100]，每阶段占 (100-5)/n。
    span = (100 - 5) / n
    for idx, stage in enumerate(PIPELINE_STAGE_ORDER):
        start = round(5 + idx * span)
        end = round(5 + (idx + 1) * span)
        table[stage] = (start, end)
    # 保证最后一段收口在 100。
    table[PIPELINE_STAGE_ORDER[-1]] = (table[PIPELINE_STAGE_ORDER[-1]][0], 100)
    return table


@dataclass
class StageEvent:
    """管线阶段事件。

    Attributes:
        stage: 阶段名称（build/validate_pre/word_refresh/validate_post）。
        status: 阶段状态（started/succeeded/failed/skipped）。
        detail: 面向用户的简明说明。
        metrics: 阶段产出的计数/路径等诊断信息（脱敏，不含正文）。
        error_code: 失败时的稳定错误码（``E<区域><序号>``），成功时为 None。
    """

    stage: str
    status: str
    detail: str = ""
    metrics: Dict[str, object] = field(default_factory=dict)
    error_code: Optional[str] = None


@dataclass
class PipelineResult:
    """管线执行结果。"""

    success: bool
    events: List[StageEvent] = field(default_factory=list)
    output_path: Optional[str] = None
    error_code: Optional[str] = None
    #: V2.7（6.5）：无 Word/刷新失败时保留的可打开待刷新副本路径。
    pending_output_path: Optional[str] = None
    #: V4.0 40-B：本轮 Word 刷新的阶段/预算/归属/清理事实（缺字段表示未知）。
    wordRefresh: Dict[str, object] = field(default_factory=dict)
    #: 本轮为何没有做 Word 刷新：``wps`` 表示 Word.Application 被 WPS 接管，
    #: 结果是静态目录的待刷新稿（非正式）。空串表示未发生跳过。
    word_skip_reason: str = ""

    @property
    def last_stage(self) -> Optional[StageEvent]:
        return self.events[-1] if self.events else None


# 单次失败最多透出的出错位置条数：一份大文档可能一次性积累上百个问题，
# 全量塞进事件 metrics 会让日志与界面失控；超出部分由日志中的完整消息兜底。
_MAX_LOCATIONS = 50


def _word_stage_metrics(report: Optional[Dict[str, object]]) -> Dict[str, object]:
    """把 Word 有界执行事实压成事件 metrics（脱敏，不含正文）。"""
    if not report:
        return {}
    return {
        "currentStage": report.get("currentStage") or "",
        "timeoutStage": report.get("timeoutStage") or "",
        "stages": [
            {
                "stage": item.get("stage"), "elapsedSeconds": item.get("elapsedSeconds"),
                "outcome": item.get("outcome"),
            }
            for item in (report.get("stages") or []) if isinstance(item, dict)
        ],
        "ownership": (report.get("ownership") or {}).get("proof")
        if isinstance(report.get("ownership"), dict) else "",
        "cleanup": report.get("cleanup") or "",
        "residual": bool(report.get("residual")),
    }


def _word_failure_detail(message: str, report: Optional[Dict[str, object]]) -> str:
    """失败说明补上“卡在哪一步 + 清理事实”，缺证据时保持原文。"""
    if not report:
        return message
    lines = [message]
    stage = str(report.get("timeoutStage") or report.get("currentStage") or "")
    if stage:
        label = STAGE_LABELS.get(stage, stage)
        lines.append("阶段：{0}".format(label))
    cleanup = str(report.get("cleanup") or "")
    if cleanup:
        lines.append("清理：{0}".format(cleanup))
    if report.get("residual"):
        lines.append("残留待处理：{0}".format(report.get("residualDetail") or "未知"))
    return "\n".join(lines)


def _relative_to(path_value: str, root: Optional[Path]) -> str:
    """把绝对路径转成相对 ``root`` 的 POSIX 路径；转不了返回文件名。

    问题面板按「相对内容根」的 rel_path 打开文件定位，因此内核给出的绝对
    路径必须在这里归一，否则双击定位会失败。
    """
    if not path_value:
        return ""
    candidate = Path(path_value)
    if root is not None:
        try:
            return candidate.resolve().relative_to(Path(root).resolve()).as_posix()
        except (ValueError, OSError):
            pass
    return candidate.name


def exception_locations(
    exc: Exception, content_root: Optional[Path] = None
) -> List[Dict[str, object]]:
    """把内核异常的结构化出错位置归一为稳定键的列表。

    内核（``docx_common.AutomationError``）在构建前检查与正文插入阶段收集
    ``locations``；这里补上相对内容根的 ``relPath``，供上层直接定位。没有
    结构化位置的异常返回空列表，上层退回从消息文本解析。
    """
    raw = getattr(exc, "locations", None) or ()
    entries: List[Dict[str, object]] = []
    for item in list(raw)[:_MAX_LOCATIONS]:
        if not isinstance(item, dict):
            continue
        path_value = str(item.get("path") or "")
        line_value = item.get("line")
        try:
            line_no = int(line_value) if line_value is not None else None
        except (TypeError, ValueError):
            line_no = None
        entries.append({
            "path": path_value,
            "relPath": _relative_to(path_value, content_root),
            "line": line_no,
            "message": str(item.get("message") or ""),
            "hint": str(item.get("hint") or ""),
            "rule": str(item.get("rule") or ""),
        })
    return entries


def locations_summary(locations: List[Dict[str, object]], user_message: str) -> str:
    """失败摘要：先说清共几处、首个问题在哪一行、怎么改。

    没有结构化位置时退回内核原始消息——旧的做法是永远只显示「Word 文档构建
    失败」，用户必须去日志里翻长文本才知道改哪一行。
    """
    if not locations:
        return user_message
    first = locations[0]
    where = first.get("relPath") or first.get("path") or ""
    if first.get("line") is not None:
        where = "{0}:{1}".format(where, first["line"])
    parts = [part for part in (where, first.get("message"), first.get("hint")) if part]
    head = " ".join(str(part) for part in parts)
    if len(locations) > 1:
        return "共 {0} 处内容问题，首个：{1}".format(len(locations), head)
    return head


def _failure_metrics(
    exc: Exception, content_root: Optional[Path] = None
) -> Dict[str, object]:
    """阶段失败事件的 metrics：出错位置清单 + 首个问题的文件与行号。"""
    locations = exception_locations(exc, content_root)
    if not locations:
        return {}
    first = locations[0]
    metrics: Dict[str, object] = {"locations": locations}
    if first.get("relPath"):
        metrics["rel_path"] = first["relPath"]
    if first.get("line") is not None:
        metrics["line"] = first["line"]
    return metrics


def _map_exception(exc: Exception) -> DocToolError:
    """将内核异常映射到结构化错误类型。

    内核使用 ``docx_common.AutomationError``（``RuntimeError`` 子类），不是
    ``DocToolError``。本函数通过消息关键词映射到最接近的稳定错误类型。
    任务 5.3 会用更完整的错误分层替换此映射。
    """
    if isinstance(exc, DocToolError):
        return exc
    msg = str(exc)
    lower = msg.lower()
    if "word" in lower and ("超时" in msg or "timeout" in lower or "超过" in msg):
        return WordRefreshTimeoutError(user_message=msg)
    if "word" in lower and ("保存" in msg or "save" in lower):
        return WordSaveFailedError(user_message=msg)
    if "pywin32" in lower or "win32com" in lower or "word.application" in lower:
        return WordNotAvailableError(user_message=msg)
    if "取消" in msg or "cancel" in lower:
        return CancelledError(user_message=msg)
    if "校验" in msg or "不一致" in msg or "validate" in lower:
        return ValidationError(user_message=msg)
    return BuildError(user_message=msg)


def _refresh_error(reason: str, timeout_seconds: int) -> DocToolError:
    """把 Word 刷新结果的原因键映射为稳定错误类型。

    旧实现把 ``refresh`` 返回 False 一律映射为 ``WordNotAvailableError``
    （E3001「未检测到可用的 Microsoft Word」）：真实超时/保存失败被误报为
    Word 不可用，误导排障。现在按 supervise 透传的原因键区分
    E3002（超时）/ E3003（保存失败）/ E3001（其余）。
    """
    if reason == "timeout":
        return WordRefreshTimeoutError(
            user_message="Word 刷新超过 {0} 秒，已终止本次专用进程。".format(
                timeout_seconds
            ),
        )
    if reason == "save_failed":
        return WordSaveFailedError(
            user_message="Word 刷新过程中保存文档失败。",
            suggested_action="请关闭其他 Word 进程后重试；上次有效输出已保留。",
        )
    if reason == "locked":
        return WordDocumentBusyError()
    return WordNotAvailableError(
        user_message="Word 刷新失败，请查看日志中的详细错误",
        suggested_action="请确认 Microsoft Word 可用且文档未损坏后重试。",
    )


def _current_stage(result: PipelineResult) -> str:
    """返回最近一个 started 阶段的名称（用于取消事件归属）。"""
    started = [e for e in result.events if e.status == "started"]
    return started[-1].stage if started else STAGE_BUILD


def _prepare_revision_sync(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    *,
    auto_revision: bool = False,
    revision_author: str = "系统",
) -> Optional[dict]:
    """按 ``_revision_record.md`` 末行版本号算出文档版本号同步计划（锁内只读）。

    修订记录是作者手工维护的唯一维护点：表格末行就是本次要发布的版本，构建
    内核 ``update_revision_record`` 会用该文件的数据行整表覆盖 Word 修订记录表。
    这里只把末行版本号取出来，写清单由 ``_sync_revision_version`` 负责。

    旧项目缺少 ``_revision_record.md`` 时先从项目模板初始化（仅在缺失时创建，
    从不覆盖用户内容）。取不到版本号（无修订记录表 / 表里还没有数据行 / 末行
    版本号写坏）时 ``new_version`` 为 None：沿用清单现有版本号，合并照常进行。
    读取整体失败返回 None，绝不阻断合并。
    """
    try:
        from doc_tool.application.content.revision_record import (
            document_version_from_record,
            ensure_revision_record,
            has_revision_table,
        )

        md_path = paths.resolve(manifest.relative_content_root()) / "_revision_record.md"
        source_rel = None
        if hasattr(manifest, "relative_source_docx") and callable(manifest.relative_source_docx):
            source_rel = manifest.relative_source_docx()
        source_p = paths.resolve(source_rel) if source_rel else None
        ensure_revision_record(
            md_path=md_path,
            template_path=paths.resolve(manifest.relative_template_docx()),
            document_type=manifest.documentType,
            source_path=source_p if (source_p and source_p.is_file()) else None,
        )
        original_md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
        auto_entry = None
        if auto_revision:
            from doc_tool.application.content.revision_record import append_smart_revision_entry

            auto_entry = append_smart_revision_entry(
                manifest, paths, author=revision_author or "系统"
            )
        return {
            "md_path": md_path,
            "new_version": document_version_from_record(md_path),
            "original_version": manifest.documentVersion,
            "original_md_text": original_md_text if auto_entry else None,
            "auto_entry": auto_entry,
            "has_table": has_revision_table(md_path),
            "applied": False,
        }
    except Exception:  # noqa: BLE001
        return None


def _revision_skip_detail(revision_sync: Optional[dict]) -> str:
    """修订记录阶段跳过原因（沿用清单版本号时给出可排障的说明）。"""
    if revision_sync is None:
        return "修订记录读取失败，沿用项目版本号"
    if not revision_sync.get("has_table"):
        return "_revision_record.md 中没有修订记录表，沿用项目版本号"
    return "_revision_record.md 修订记录表还没有数据行，沿用项目版本号"


def _sync_revision_version(
    revision_sync: Optional[dict],
    manifest: ProjectManifest,
    result: PipelineResult,
    log: RuntimeLog,
) -> str:
    """把修订记录末行版本号同步到清单版本号（锁内执行），返回阶段状态。

    版本号决定封面「版本号」与输出文件名，因此必须在构建之前完成。取不到
    版本号只降级为 skipped：修订记录同步不了不影响本次构建本身。
    """
    version = (revision_sync or {}).get("new_version")
    if not version:
        detail = _revision_skip_detail(revision_sync)
        result.events.append(StageEvent(STAGE_REVISION, "skipped", detail=detail))
        log.info(STAGE_REVISION, "skipped")
        return "skipped"
    result.events.append(StageEvent(STAGE_REVISION, "started"))
    log.info(STAGE_REVISION, "started")
    original = str(revision_sync.get("original_version") or "")
    if revision_sync.get("export_override"):
        manifest.documentVersion = version
        revision_sync["applied"] = version != original
        detail = "使用本次导出指定的版本号：{0}".format(version)
    elif version == original:
        detail = "文档版本号已与 _revision_record.md 末行一致：{0}".format(version)
    else:
        manifest.documentVersion = version
        revision_sync["applied"] = True
        detail = "已按 _revision_record.md 末行同步文档版本号：{0} → {1}".format(
            original or "（空）", version
        )
    result.events.append(StageEvent(STAGE_REVISION, "succeeded", detail=detail))
    log.info(STAGE_REVISION, "succeeded", {"version": version})
    return "succeeded"


def _rollback_revision_sync(
    revision_sync: Optional[dict],
    manifest: ProjectManifest,
    log: RuntimeLog,
) -> None:
    """构建失败时还原同步过的文档版本号（锁内调用）。

    修订记录文件本身从未被改写，只需回退内存中的清单版本号；清单只在发布
    成功后落盘，因此回退后不会有中途版本号进入 ``project.yml``。
    """
    if revision_sync and revision_sync.get("original_md_text") is not None:
        try:
            from doc_tool.application.content.writer import atomic_write

            atomic_write(revision_sync["md_path"], revision_sync["original_md_text"])
        except Exception:
            pass
    if not (revision_sync or {}).get("applied"):
        return
    try:
        manifest.documentVersion = revision_sync["original_version"]
        revision_sync["applied"] = False
        log.info(STAGE_REVISION, "rollback", {
            "version": revision_sync["original_version"],
        })
    except Exception as exc:  # noqa: BLE001
        log.warn(STAGE_REVISION, "rollback_failed", {
            "errorType": type(exc).__name__,
        })


def _refresh_content_baseline(paths: ProjectPaths) -> int:
    """正式发布成功后，以当前 content/ 重新建立会话基线。

    基线必须与内容工作区使用同一根目录和 rel_path 规则，否则下一次合并
    会把整棵 ``design/`` 或 ``requirement/`` 目录误判为新增/删除。
    """
    from doc_tool.application.content.index import ContentIndexService
    from doc_tool.application.content.snapshot import ContentSnapshot

    files = [rel for rel, _ in ContentIndexService(paths.content_root).discover_files()]
    snapshot = ContentSnapshot(paths.state_dir)
    snapshot.take(paths.content_root, files)
    snapshot.save()
    return len(files)


def run_pipeline(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    skip_word_refresh: bool = False,
    baseline: bool = False,
    cancel_token: Optional[CancellationToken] = None,
    app_version: str = "",
    progress: Optional[ProgressCallback] = None,
    word_available: Optional[bool] = None,
    *,
    merge_policy=None,
    chapter_scope: Optional[List[str]] = None,
    variant_id: Optional[str] = None,
    output_override: Optional[str] = None,
    auto_revision: bool = False,
    revision_author: str = "系统",
    document_version_override: Optional[str] = None,
    document_properties: Optional[Dict[str, str]] = None,
    render_mermaid: bool = False,
) -> PipelineResult:
    """执行构建→前校验→Word 刷新→后校验管线，返回结构化结果。

    不向调用方抛出异常；所有错误被捕获并映射为 ``StageEvent``。
    Word 刷新阶段需要本机安装 Microsoft Word；无 Word 环境应传
    ``skip_word_refresh=True`` 进行诊断构建。

    ``progress`` 用于把阶段状态实时回传调用方（典型：GUI 进度条）。
    回调在后台线程内触发，实现方需自行转发到 UI 线程；不传则不发进度。

    任务 5.1/5.4/5.5：管线自动获取/释放项目锁，写入脱敏轮转日志，
    并在阶段边界检查取消令牌。构建原子写入受临界区保护；Word 刷新在
    独立专用进程/线程中执行，取消时终止该进程并清理临时产物。

    任务 7.1：正式模式（``skip_word_refresh=False``）在启动前再次确认 Word
    可用，避免锁已获取后才发现 Word 缺失。
    任务 7.3：构建产物先写入临时文件，前校验、Word 刷新、后校验全部在
    临时文件上进行；只有后校验通过后才原子发布到正式输出路径。
    任务 7.4：发布完成后写入输出状态元数据，标注是否为正式成功。

    修订记录由作者手工维护 ``_revision_record.md``：管线开始处只把该文件的末行
    版本号同步到 ``manifest.documentVersion``（决定封面「版本号」与输出文件名），
    表格内容由构建内核整表覆盖进 Word 修订记录表。工具不再生成修订内容。
    """
    from doc_tool.adapters.kernel import (
        build_with_project,
        refresh_with_project,
        validate_with_project,
    )

    on_progress: ProgressCallback = progress or _noop_progress
    result = PipelineResult(success=False)
    retry_state: List[bool] = []
    from doc_tool.domain.version import APP_VERSION

    effective_app_version = app_version or APP_VERSION
    log = RuntimeLog(paths, app_version=effective_app_version)

    # WPS 接管 Word.Application 时不进入 Word 刷新：它会以不可见弹窗阻塞，
    # 表现为“卡在刷新 Word”最长等满超时预算。改为静态目录的诊断构建——
    # 目录条目按编号生成、页码待刷新，仍可直接打开。
    if not skip_word_refresh:
        try:
            from doc_tool.application.word_check import is_wps_replacing_word

            _wps_takes_word = bool(is_wps_replacing_word())
        except Exception:  # noqa: BLE001 - 探测失败保持原有行为
            _wps_takes_word = False
        if _wps_takes_word:
            skip_word_refresh = True
            result.word_skip_reason = "wps"
            log.warn(STAGE_WORD_REFRESH, "wps_replacing_word")

    # 高模式版本只能查看，任何构建都会写 output/、状态和清单，必须在 Word
    # 探测及锁获取之前阻断。
    if not manifest.is_writable():
        err = IncompatibleSchemaError(
            "当前应用不能写入项目模式版本 {0}。".format(manifest.schemaVersion),
            details={"schemaVersion": str(manifest.schemaVersion)},
        )
        result.error_code = err.code
        result.events.append(StageEvent(
            STAGE_BUILD, "failed", detail=err.user_message, error_code=err.code,
        ))
        log.error(STAGE_BUILD, exception=err)
        return result

    # --- 任务 7.1：正式模式预检 Word 可用性 ---
    if not skip_word_refresh:
        from doc_tool.application.word_check import check_word_available

        if word_available is True:
            # 调用方（如按包正式化）已确认 Word 可用：跳过重复探测，避免超时误判。
            report = check_word_available(dispatch_check=False)
            report.word_dispatchable = True
            report.available = True
        else:
            report = check_word_available(dispatch_check=True)
        if not report.available and word_available is not True:
            # 首次探测失败可能是临时占用/慢启动：用更长超时重试一次再判定不可用。
            retry_state.append(True)
            report = check_word_available(dispatch_check=True, dispatch_timeout_seconds=30.0)
        if not report.available:
            err = WordNotAvailableError(
                user_message="Microsoft Word 不可用：{0}".format(
                    "；".join(report.reasons) or "未知原因"
                ),
                suggested_action=(
                    "请改用「诊断构建（无 Word）」，或在安装 Microsoft Word 的电脑上执行正式合并。"
                ),
                details={
                    "pywin32": str(report.pywin32_available),
                    "interactive": str(report.interactive_session),
                    "dispatchable": str(report.word_dispatchable),
                },
            )
            result.error_code = err.code
            result.events.append(StageEvent(
                STAGE_BUILD, "failed", detail=err.user_message, error_code=err.code,
                metrics={"wordProbeRetried": bool(retry_state)},
            ))
            log.error(STAGE_BUILD, exception=err, metrics={
                "pywin32": report.pywin32_available,
                "interactive": report.interactive_session,
                "dispatchable": report.word_dispatchable,
                "wordProbeRetried": bool(retry_state),
            })
            return result

    # --- 修订记录 → 文档版本号同步计划（锁内计算） ---
    revision_sync = None

    # --- 获取项目锁 ---
    try:
        acquire_lock(paths, TASK_BUILD, effective_app_version)
    except ProjectLockBusyError as exc:
        result.error_code = exc.code
        result.events.append(StageEvent(
            STAGE_BUILD, "failed", detail=exc.user_message, error_code=exc.code,
        ))
        log.error(STAGE_BUILD, exception=exc)
        return result

    try:
        # 诊断构建也同步：版本号是 _revision_record.md 的派生值，预览产物的
        # 封面与文件名必须和正式合并一致，否则改完修订记录先诊断一次会看到
        # 旧版本号。清单只在发布成功后落盘。
        revision_sync = _prepare_revision_sync(
            manifest,
            paths,
            auto_revision=auto_revision,
            revision_author=revision_author,
        )
        if document_version_override is not None:
            if revision_sync is None:
                revision_sync = {"original_version": manifest.documentVersion, "applied": False}
            revision_sync["new_version"] = document_version_override
            revision_sync["export_override"] = True
        result = _run_pipeline_inner(
            manifest, paths, skip_word_refresh, baseline, cancel_token,
            result, log, build_with_project, refresh_with_project,
            validate_with_project, on_progress, revision_sync,
            merge_policy=merge_policy,
            chapter_scope=chapter_scope,
            variant_id=variant_id,
            output_override=output_override,
            fixed_document_version=document_version_override is not None,
            document_properties=document_properties,
            render_mermaid=render_mermaid,
        )
        if not result.success:
            _rollback_revision_sync(revision_sync, manifest, log)
        return result
    except CancelledError as exc:
        result.error_code = exc.code
        result.events.append(StageEvent(
            _current_stage(result), "cancelled",
            detail=exc.user_message, error_code=exc.code,
        ))
        log.error(_current_stage(result), status="cancelled", exception=exc)
        _rollback_revision_sync(revision_sync, manifest, log)
        return result
    except Exception as exc:
        err = _map_exception(exc)
        result.error_code = err.code
        try:
            root_for_locations = paths.resolve(manifest.relative_content_root())
        except Exception:  # noqa: BLE001
            root_for_locations = None
        metrics = _failure_metrics(exc, root_for_locations)
        result.events.append(StageEvent(
            _current_stage(result), "failed",
            detail=locations_summary(metrics.get("locations") or [], err.user_message),
            metrics=metrics,
            error_code=err.code,
        ))
        log.error(_current_stage(result), exception=exc)
        _rollback_revision_sync(revision_sync, manifest, log)
        return result
    finally:
        release_lock(paths)


def _project_reuse_resolver(paths, variables: Optional[Dict[str, str]] = None):
    """按项目声明构造正文展开器（兼顾模块复用与变量替换；无声明时返回 None）。"""
    resolver = None
    try:
        from doc_tool.application.content.reuse_hook import build_project_resolver

        root = getattr(paths, "root", None)
        if root is not None:
            resolver = build_project_resolver(root)
    except Exception:  # noqa: BLE001 - 复用能力异常不阻断构建
        resolver = None

    effective_vars = dict(variables or {})
    if resolver is None and not effective_vars:
        return None

    original = resolver

    def _counting_resolver(rel_path, source_text):
        resolved = source_text
        if original is not None:
            cand = original(rel_path, resolved)
            if isinstance(cand, str) and cand:
                resolved = cand
        if effective_vars and "{{" in resolved:
            from doc_tool.application.chapter_order import resolve_variables

            var_res = resolve_variables(resolved, effective_vars)
            resolved = var_res.text
        if isinstance(resolved, str) and resolved and resolved != source_text:
            _counting_resolver.changed += 1
        return resolved

    _counting_resolver.changed = 0  # type: ignore[attr-defined]
    _counting_resolver.notes = getattr(original, "notes", {}) if original else {}  # type: ignore[attr-defined]
    _counting_resolver.resources = getattr(original, "resources", {}) if original else {}  # type: ignore[attr-defined]
    return _counting_resolver


def _validation_failure_lines(
    manifest,
    paths,
    *,
    report_path: Optional[Path] = None,
) -> "List[str]":
    """读取校验报告里的失败行。"""
    try:
        report = report_path or (paths.logs_dir / "{0}-validation.md".format(manifest.documentType))
        text = report.read_text(encoding="utf-8")
    except (OSError, AttributeError):
        return []
    return [
        line.strip()[len("- [FAIL]"):].strip()
        for line in text.splitlines()
        if line.strip().startswith("- [FAIL]")
    ]


_VALIDATION_MD_LOC_RE = re.compile(r"\(([^()\r\n]+?\.(?:md|markdown))(?::(\d+))?\)", re.IGNORECASE)


def _validation_failure_locations(
    failures: "Sequence[str]",
    content_root: Optional[Path] = None,
) -> "List[Dict[str, object]]":
    """从校验失败摘要中提取结构化 Markdown 位置列表（去重并限制条数）。"""
    locations: List[Dict[str, object]] = []
    seen = set()
    for failure in failures:
        check_name = failure.split(" — ", 1)[0].strip()
        for match in _VALIDATION_MD_LOC_RE.finditer(failure):
            raw_path = match.group(1).strip()
            line_str = match.group(2)
            line_no = int(line_str) if line_str and line_str.isdigit() else None
            key = (os.path.normcase(raw_path), line_no)
            if key in seen:
                continue
            seen.add(key)
            locations.append({
                "path": raw_path,
                "relPath": _relative_to(raw_path, content_root),
                "line": line_no,
                "message": check_name,
                "hint": "",
                "rule": "validation",
            })
            if len(locations) >= _MAX_LOCATIONS:
                return locations
    return locations


def _validation_failure_details(
    manifest,
    paths,
    *,
    report_path: Path,
    content_root: Optional[Path],
    prefix: str,
) -> "Tuple[str, Dict[str, object]]":
    """生成校验失败阶段事件所需的摘要文本与结构化 metrics。"""
    failures = _validation_failure_lines(manifest, paths, report_path=report_path)
    metrics: Dict[str, object] = {}
    if report_path.is_file():
        metrics["reportPath"] = str(report_path)
    if failures:
        metrics["validationFailures"] = list(failures[:10])
        locs = _validation_failure_locations(failures, content_root)
        if locs:
            metrics["locations"] = locs
            if locs[0].get("relPath"):
                metrics["rel_path"] = locs[0]["relPath"]
            if locs[0].get("line") is not None:
                metrics["line"] = locs[0]["line"]
        summary = "；".join(failures[:2])
        if len(summary) > 220:
            summary = summary[:219] + "…"
        return "{0}：{1}".format(prefix, summary), metrics
    return prefix, metrics


def _reuse_stage_detail(resolver) -> str:
    """阶段说明里带上展开事实（成功/失败章节数），便于结果页与日志核对。"""
    if resolver is None:
        return ""
    try:
        from doc_tool.application.prepared_source import _RESOLVE_FAILURES

        failures = len([item for item in _RESOLVE_FAILURES if item])
    except Exception:  # noqa: BLE001
        failures = 0
    expanded = int(getattr(resolver, "changed", 0) or 0)
    if failures:
        return "；正文展开 {0} 章、{1} 处失败（已保留原文）".format(expanded, failures)
    if expanded:
        return "；已按项目声明展开正文模块引用 {0} 章".format(expanded)
    return ""


def _run_pipeline_inner(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    skip_word_refresh: bool,
    baseline: bool,
    cancel_token: Optional[CancellationToken],
    result: PipelineResult,
    log: RuntimeLog,
    build_with_project,
    refresh_with_project,
    validate_with_project,
    on_progress: ProgressCallback = _noop_progress,
    revision_sync: Optional[dict] = None,
    *,
    merge_policy=None,
    chapter_scope: Optional[List[str]] = None,
    variant_id: Optional[str] = None,
    output_override: Optional[str] = None,
    fixed_document_version: bool = False,
    document_properties: Optional[Dict[str, str]] = None,
    render_mermaid: bool = False,
) -> PipelineResult:
    """管线内部执行（锁已获取），分离以便 finally 释放锁。

    ``on_progress`` 在每个阶段状态变更（started/succeeded/skipped/failed）
    时被调用一次，把进度实时回传给调用方。

    任务 7.3：构建产物先写入临时文件（与正式输出同目录，保证 ``os.replace``
    原子）。前校验、Word 刷新、后校验全部在临时文件上进行。只有后校验
    通过后才原子发布到正式输出路径，并写入状态元数据。任意阶段失败都
    不修改正式输出，仅清理临时文件。
    """
    from doc_tool.domain.output_state import state_file_for, write_state as _write_state
    from doc_tool.domain.version import get_commit_id

    token = cancel_token or CancellationToken()
    # 出错位置归一到「相对内容根」的 rel_path：问题面板据此打开文件并定位。
    try:
        content_root: Optional[Path] = paths.resolve(manifest.relative_content_root())
    except Exception:  # noqa: BLE001 - 定位辅助信息不得影响管线主流程
        content_root = None

    def write_state(*args, **kwargs):
        """成功状态写入失败需触发发布回滚；失败诊断写入失败只记日志。"""
        try:
            return _write_state(*args, **kwargs)
        except Exception as exc:
            if kwargs.get("failure_code"):
                log.warn(STAGE_PUBLISH, "failure_state_write_failed", {
                    "errorType": type(exc).__name__,
                })
                return None
            raise

    def _emit(stage: str, status: str, detail: str = "") -> None:
        """把阶段状态实时转发给进度回调（线程安全由调用方保证）。"""
        try:
            on_progress(stage, status, detail)
        except Exception:
            # 进度回调失败不得影响管线主流程
            pass

    class _EmitList(list):
        """``result.events`` 的发出式列表：每次 append 同步转发进度。"""

        def append(self, event: StageEvent) -> None:  # type: ignore[override]
            super().append(event)
            _emit(event.stage, event.status, event.detail)

    result.events = _EmitList()

    # 用于状态元数据的阶段摘要
    stage_summary: list = []

    def _record_stage(stage: str, status: str) -> None:
        stage_summary.append({"stage": stage, "status": status})

    # --- 阶段 0：按 _revision_record.md 末行同步文档版本号（锁内执行） ---
    # 必须在构建之前：版本号决定封面「版本号」与输出文件名。
    _record_stage(
        STAGE_REVISION,
        _sync_revision_version(revision_sync, manifest, result, log),
    )

    # --- 解析变体与章节合并范围 ---
    effective_scope: List[str] = list(chapter_scope or [])
    effective_order: Optional[List[str]] = (
        list(manifest.chapters) if getattr(manifest, "chapters", None) else None
    )
    effective_vars: Dict[str, str] = dict(getattr(manifest, "variables", None) or {})
    if variant_id:
        from doc_tool.application.content.variants import (
            VariantsConfig,
            effective_chapters,
            effective_variables,
            unknown_variant_message,
        )

        variants_cfg = VariantsConfig.load(paths.root)
        variant = variants_cfg.get(variant_id)
        if variant is None:
            msg = unknown_variant_message(variants_cfg, variant_id)
            err = BuildError(user_message=msg)
            result.error_code = err.code
            result.events.append(
                StageEvent(STAGE_PREPARE, "failed", detail=msg, error_code=err.code)
            )
            _record_stage(STAGE_PREPARE, "failed")
            return result
        discovered_rels = []
        if content_root is not None and content_root.is_dir():
            for md_p in collect_chapter_markdown_paths(content_root):
                try:
                    discovered_rels.append(Path(md_p).relative_to(content_root).as_posix())
                except ValueError:
                    discovered_rels.append(Path(md_p).name)
        kept_chapters, excluded_chapters, _var_warns = effective_chapters(
            discovered_rels, manifest.chapters, variant
        )
        for warning in _var_warns:
            result.events.append(StageEvent(STAGE_PREPARE, "warning", detail=warning))
        if effective_scope:
            from doc_tool.domain.merge_policy import matches_chapter_scope

            kept_chapters = [path for path in kept_chapters if matches_chapter_scope(path, effective_scope)]
            if not kept_chapters:
                msg = "变体与指定章节范围没有交集，未生成文档。"
                err = BuildError(user_message=msg)
                result.error_code = err.code
                result.events.append(StageEvent(STAGE_PREPARE, "failed", detail=msg, error_code=err.code))
                _record_stage(STAGE_PREPARE, "failed")
                return result
        effective_order = kept_chapters
        if excluded_chapters or effective_scope:
            effective_scope = kept_chapters
        effective_vars, _ = effective_variables(effective_vars, variant)

    # 局部范围合并或排除章节的变体构建不与整本原 Word 基线强制对比
    effective_baseline = baseline and not bool(effective_scope)

    # --- 计算正式输出路径与临时输出路径 ---
    output_name = build_output_filename(
        manifest.documentNo,
        manifest.documentName,
        manifest.documentVersion,
        manifest.documentType,
    )
    if output_override:
        formal_output = Path(output_override)
    elif variant_id:
        formal_output = paths.output_dir / "variants" / variant_id / output_name
    else:
        formal_output = paths.output_dir / output_name
    formal_output.parent.mkdir(parents=True, exist_ok=True)
    paths.output_dir.mkdir(parents=True, exist_ok=True)
    # 临时文件与正式输出同目录，保证 os.replace 在同一卷上原子。
    # 必须以 ``.docx`` 结尾：validate_pre/post 会经统一安全入口
    # ``read_docx_package`` 打开它做严格校验，该入口硬校验扩展名（拒绝非
    # ``.docx``），旧命名 ``.<名>.tmp`` 会让每次校验都报「文件扩展名不是
    # .docx」，管线永远无法发布。隐藏点前缀 + ``.tmp-`` 标记仍标示临时性。
    temp_output = formal_output.parent / (".tmp-" + formal_output.name)

    def _cleanup_temp() -> None:
        try:
            if temp_output.exists():
                temp_output.unlink()
        except OSError:
            pass

    def _preserve_pending_output() -> str:
        """把当前临时 DOCX 保留到独立安全路径，返回副本路径。

        无 Word、刷新失败或正式登记失败时，产物仍必须可打开；但不能覆盖
        已有正式文件与历史记录，因此写到独立的待刷新目录。任何写入失败都不会
        影响管线本身的错误结论。
        """
        if not temp_output.exists():
            return ""
        target_dir = paths.output_dir / "待刷新"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / formal_output.name
            if target.exists():
                target = target_dir / "{0}.pending-{1}{2}".format(
                    target.stem, os.getpid(), target.suffix
                )
            shutil.copy2(str(temp_output), str(target))
        except OSError as exc:
            log.warn(STAGE_WORD_REFRESH, "pending_copy_failed", {"message": str(exc)})
            return ""
        return str(target)

    def _check_cancel() -> None:
        """阶段边界取消，并保证任何已生成的临时 DOCX 被清理。"""
        try:
            token.check_cancel()
        except CancelledError:
            _cleanup_temp()
            raise

    # --- 阶段 0：内容预处理（仅操作任务临时目录） ---
    _check_cancel()
    # 事件状态沿用既有词汇表（started/succeeded/failed/skipped/warning）；
    # 预处理不做成独立订阅源，宿主界面只按已有状态渲染。
    prepared_sources: List[object] = []
    prepare_temp_dir = ""
    asset_overrides: dict = {}
    prepared_texts: dict = {}
    try:
        from doc_tool.application.prepared_source import prepare_documents

        markdown_paths = collect_chapter_markdown_paths(paths.content_root)
        # V3.0 3.4：项目声明了正文模块引用时，在 Mermaid/资源预处理之前展开，
        # 使预览/检查/Word/HTML 使用同一份解析结果；无声明时为 None（零开销）。
        reuse_resolver = _project_reuse_resolver(paths, variables=effective_vars)
        prepared_sources, prepare_temp_dir = prepare_documents(
            markdown_paths,
            cancel_check=lambda: token.is_cancelled,
            resolver=reuse_resolver,
            render_mermaid=render_mermaid,
        )
        prepare_warnings = []
        for prepared in prepared_sources:
            prepare_warnings.extend(prepared.warnings)
        for warning in prepare_warnings:
            log.warn(STAGE_PREPARE, "content_prepare", {"message": str(warning.get("message", ""))})
            _emit(STAGE_PREPARE, "warning", str(warning.get("message", "")))
        for item in prepared_sources:
            if getattr(item, "assets", None) and getattr(item, "asset_root", ""):
                asset_overrides[os.path.abspath(item.source_path)] = item.asset_root
            if getattr(item, "prepared_path", ""):
                prepared_texts[os.path.abspath(item.source_path)] = item.read_prepared_text()
        # 固定模块资源来自 reuse/，先复制到任务资源目录，保持宿主资源目录只读。
        module_resources = getattr(reuse_resolver, "resources", {})
        if module_resources:
            if prepare_temp_dir is None:
                import tempfile
                prepare_temp_dir = tempfile.mkdtemp(prefix="doc-tool-module-assets-")
            from doc_tool.application.effective_snapshot import collect_resource_paths, _resolve_resource_file
            for index, item in enumerate(prepared_sources):
                key = os.path.abspath(item.source_path)
                targets = collect_resource_paths([item.read_prepared_text()])
                if not any(target in module_resources for target in targets):
                    continue
                asset_root = Path(asset_overrides.get(key) or (Path(prepare_temp_dir) / "module-assets" / str(index)))
                for target in targets:
                    source = module_resources.get(target) or _resolve_resource_file(
                        paths.resolve(manifest.relative_asset_root()), "", target,
                    )
                    destination = _resolve_resource_file(asset_root, "", target)
                    if source is not None and destination is not None and source.is_file():
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, destination)
                asset_overrides[key] = str(asset_root)
                item.asset_root = str(asset_root)
        generated = sum(1 for item in prepared_sources for asset in item.assets if asset.image_path)
        reuse_detail = _reuse_stage_detail(reuse_resolver)
        result.events.append(StageEvent(
            STAGE_PREPARE, "succeeded",
            detail="预处理 {0} 份内容，生成图 {1} 张{2}".format(
                len(prepared_sources), generated, reuse_detail
            ),
        ))
        log.info(STAGE_PREPARE, "succeeded", {"documents": len(prepared_sources), "generatedImages": generated})
        _record_stage(STAGE_PREPARE, "succeeded")
    except CancelledError:
        _cleanup_temp()
        raise
    except Exception as exc:  # noqa: BLE001 - 预处理失败降级为警告，不阻断构建
        err = _map_exception(exc)
        log.warn(STAGE_PREPARE, "content_prepare_failed", {"message": err.user_message})
        _emit(STAGE_PREPARE, "warning", "内容预处理已跳过：{0}".format(err.user_message))
        prepared_sources = []
        _record_stage(STAGE_PREPARE, "warning")

    # 配置/执行失败不能被“零发现”或提示模式掩盖；普通内容提醒保持原策略。
    _check_cancel()
    from doc_tool.application.content.lint import LintRunReport
    quality = None
    lint_failure = ""
    try:
        raw = _run_prebuild_lint(manifest, paths)
        if isinstance(raw, LintRunReport):
            quality = raw.to_dict()
            issues = raw.issues
            if raw.configuration_failed:
                lint_failure = "规则配置或执行未完成，不能继续出稿"
        else:
            issues = list(raw)  # 兼容现有私有钩子的列表返回。
        if any(item.rule_id == "rule_configuration" and item.severity == "error" for item in issues):
            lint_failure = "规则配置或执行未完成，不能继续出稿"
    except CancelledError:
        raise
    except Exception as exc:
        issues = []
        lint_failure = "质量检查无法完成：{0}".format(exc)
    metrics = {"issueCount": len(issues)}
    if quality is not None:
        metrics["quality"] = quality
    for issue in issues[:50]:
        detail = "{0}:{1} {2}".format(issue.rel_path, issue.line_no, issue.message)
        _emit(STAGE_LINT, "warning", detail)
        log.warn(STAGE_LINT, issue.rule_id or issue.rule, {"message": detail})
    if lint_failure:
        result.error_code = ValidationError.code
        result.events.append(StageEvent(STAGE_LINT, "failed", detail=lint_failure, error_code=result.error_code, metrics=metrics))
        _record_stage(STAGE_LINT, "failed")
        _cleanup_temp()
        # 不替换任何既有输出；默认规则回退只用于诊断列表，不作为出稿放行依据。
        return result
    no_execution = quality is not None and not quality["executedCount"]
    status = "skipped" if no_execution else "succeeded"
    detail = "未实际执行适用规则，不代表规范通过" if no_execution else "质量检查执行完成，内容提醒按现有策略处理"
    result.events.append(StageEvent(STAGE_LINT, status, detail=detail, metrics=metrics))
    _record_stage(STAGE_LINT, status)

    # --- 阶段 1：构建到临时文件 ---
    _check_cancel()
    result.events.append(StageEvent(STAGE_BUILD, "started"))
    log.info(STAGE_BUILD, "started")
    try:
        build_policy = merge_policy
        if not skip_word_refresh:
            # Word will regenerate the TOC. A synthetic TOC containing PAGEREFs
            # to chapter bookmarks makes Word discard those bookmarks on update.
            from dataclasses import replace
            from doc_tool.domain.merge_policy import resolve_merge_policy

            raw_policy = merge_policy if merge_policy is not None else getattr(manifest, "mergePolicy", None)
            build_policy = replace(
                resolve_merge_policy({"mergePolicy": raw_policy, "chapterScope": effective_scope}),
                synthesize_static_fields=False,
            )
        # 先删除可能残留的临时文件，避免上次失败遗留
        _cleanup_temp()
        expression_warnings: List[str] = []
        build_options = {"fixed_document_version": True} if fixed_document_version else {}
        if document_properties:
            build_options["export_properties"] = document_properties
        built_path = build_with_project(
            manifest, paths, output_override=str(temp_output),
            on_warning=expression_warnings.append,
            prepared=prepared_sources or None,
            merge_policy=build_policy,
            chapter_scope=effective_scope or None,
            chapter_order=effective_order,
            **build_options,
        )
        if Path(built_path).resolve() != temp_output.resolve() or not temp_output.is_file():
            raise BuildError(
                "构建内核未按约定生成项目临时输出。",
                details={"returnedFile": Path(built_path).name},
            )
        # 不阻断构建的表达式警告（缺失链接目标/未定义脚注）记录并透出到日志。
        for warning in expression_warnings:
            log.warn(STAGE_BUILD, "expression_warning", {"message": warning})
            # 与 _emit 一致：进度回调异常不得影响管线主流程（否则 UI 桥在
            # 窗口销毁/任务取消竞态下抛异常会被误判为构建失败 E2001）。
            _emit(STAGE_BUILD, "warning", warning)
        result.output_path = str(formal_output)  # 返回正式路径，而非临时
        result.events.append(StageEvent(
            STAGE_BUILD, "succeeded",
            detail="构建到临时文件：{0}".format(temp_output.name),
        ))
        log.info(STAGE_BUILD, "succeeded", {"output": temp_output.name})
        _record_stage(STAGE_BUILD, "succeeded")
    except CancelledError:
        _cleanup_temp()
        raise
    except Exception as exc:
        err = _map_exception(exc)
        metrics = _failure_metrics(exc, content_root)
        locations = metrics.get("locations") or []
        result.events.append(StageEvent(
            STAGE_BUILD, "failed",
            detail=locations_summary(locations, err.user_message),
            metrics=metrics,
            error_code=err.code,
        ))
        log.error(STAGE_BUILD, exception=exc, metrics={
            "issueCount": len(locations),
        } if locations else None)
        result.error_code = err.code
        _record_stage(STAGE_BUILD, "failed")
        _cleanup_temp()
        # 写入失败状态（不计算正式输出哈希，因为正式输出未更新）
        write_state(
            str(formal_output),
            formal=False,
            diagnostic=skip_word_refresh,
            app_version=log.app_version,
            commit=get_commit_id(),
            schema_version=manifest.schemaVersion,
            stages=stage_summary,
            failure_code=err.code,
            compute_hash=False,
        )
        return result

    # --- 阶段 2：刷新前严格校验（临时文件） ---
    _check_cancel()
    result.events.append(StageEvent(STAGE_VALIDATE_PRE, "started"))
    log.info(STAGE_VALIDATE_PRE, "started")
    try:
        pre_report_path = paths.logs_dir / "{0}-validation-pre.md".format(manifest.documentType)
        ok = validate_with_project(
            manifest,
            paths,
            output_override=str(temp_output),
            baseline=effective_baseline,
            require_refreshed=False,
            report_override=str(pre_report_path),
            asset_overrides=asset_overrides,
            prepared_texts=prepared_texts,
            merge_policy=merge_policy,
            chapter_scope=effective_scope or None,
            chapter_order=effective_order,
        )
        expanded = int(getattr(reuse_resolver, "changed", 0) or 0)
        failures = _validation_failure_lines(manifest, paths, report_path=pre_report_path) if not ok and expanded else []
        baseline_checks = {"原 Word 与重建 Word 业务元素顺序/文本严格一致", "原 Word Heading 层次未改变"}
        only_baseline_changed = bool(failures) and all(
            line.split(" — ", 1)[0].strip() in baseline_checks for line in failures
        )
        validation_warned = False
        if not ok and expanded and only_baseline_changed:
            # V3.0 3.4：使用正文模块引用的项目，构建结果按设计比原始 Word 多出
            # 展开内容，仅原 Word 的基线差异可带提醒完成；Markdown 与产物的
            # 一致性、结构、资源及模板校验失败仍然阻断。
            detail = "正文模块已展开 {0} 章：源/重建一致性按带提醒处理".format(expanded)
            if failures:
                detail += "；差异项：{0}".format("；".join(failures[:3]))
            result.events.append(StageEvent(
                STAGE_VALIDATE_PRE, "warning", detail=detail,
                metrics={"reuseExpansions": expanded, "validationFailures": failures[:10]},
            ))
            log.warn(STAGE_VALIDATE_PRE, "reuse_expanded", {
                "expansions": expanded, "failures": failures[:10],
            })
            _record_stage(STAGE_VALIDATE_PRE, "skipped")
            result.warnings = getattr(result, "warnings", [])
            ok = True
            validation_warned = True
        if not validation_warned:
            if ok:
                result.events.append(StageEvent(
                    STAGE_VALIDATE_PRE, "succeeded", detail="校验通过",
                ))
            else:
                fail_detail, fail_metrics = _validation_failure_details(
                    manifest,
                    paths,
                    report_path=pre_report_path,
                    content_root=content_root,
                    prefix="校验未通过",
                )
                result.events.append(StageEvent(
                    STAGE_VALIDATE_PRE,
                    "failed",
                    detail=fail_detail,
                    metrics=fail_metrics,
                    error_code=ValidationError.code,
                ))
            log.info(STAGE_VALIDATE_PRE, "succeeded" if ok else "failed")
            _record_stage(STAGE_VALIDATE_PRE, "succeeded" if ok else "failed")
        if not ok:
            result.error_code = ValidationError.code
            _cleanup_temp()
            write_state(
                str(formal_output),
                formal=False,
                diagnostic=skip_word_refresh,
                app_version=log.app_version,
                commit=get_commit_id(),
                schema_version=manifest.schemaVersion,
                stages=stage_summary,
                failure_code=ValidationError.code,
                compute_hash=False,
            )
            return result
    except CancelledError:
        _cleanup_temp()
        raise
    except Exception as exc:
        err = _map_exception(exc)
        metrics = _failure_metrics(exc, content_root)
        result.events.append(StageEvent(
            STAGE_VALIDATE_PRE, "failed",
            detail=locations_summary(metrics.get("locations") or [], err.user_message),
            metrics=metrics,
            error_code=err.code,
        ))
        log.error(STAGE_VALIDATE_PRE, exception=exc)
        result.error_code = err.code
        _record_stage(STAGE_VALIDATE_PRE, "failed")
        _cleanup_temp()
        write_state(
            str(formal_output),
            formal=False,
            diagnostic=skip_word_refresh,
            app_version=log.app_version,
            commit=get_commit_id(),
            schema_version=manifest.schemaVersion,
            stages=stage_summary,
            failure_code=err.code,
            compute_hash=False,
        )
        return result

    # --- 阶段 3：Word 实机刷新（可选，临时文件） ---
    _check_cancel()
    if skip_word_refresh:
        skip_detail = "已显式跳过 Word 实机刷新"
        if getattr(result, "word_skip_reason", "") == "wps":
            skip_detail = (
                "检测到 Word.Application 由 WPS 接管，已跳过 Word 刷新"
                "（目录按编号生成，页码待刷新）"
            )
        result.events.append(StageEvent(
            STAGE_WORD_REFRESH, "skipped", detail=skip_detail,
        ))
        log.info(STAGE_WORD_REFRESH, "skipped", {"reason": skip_detail})
        _record_stage(STAGE_WORD_REFRESH, "skipped")
    else:
        result.events.append(StageEvent(STAGE_WORD_REFRESH, "started"))
        log.info(STAGE_WORD_REFRESH, "started")
        try:
            # Word 刷新跑在独立专用进程/线程里：取消必须能立刻终止它，
            # 不能整体包在 critical_section 里（否则用户要等满刷新预算）。
            word_report: Dict[str, object] = {}
            ok, refresh_reason = refresh_with_project(
                manifest, paths, output_override=str(temp_output),
                report=word_report, cancel_token=token,
            )
            # V4.0 40-B：把本轮真实阶段/归属/清理事实附到事件上（缺字段为未知）。
            if word_report:
                result.wordRefresh = word_report
            if ok:
                result.events.append(StageEvent(
                    STAGE_WORD_REFRESH, "succeeded",
                    detail="TOC、NUMPAGES 与全部 story 域刷新完成",
                    metrics=_word_stage_metrics(word_report),
                ))
                log.info(STAGE_WORD_REFRESH, "succeeded")
                _record_stage(STAGE_WORD_REFRESH, "succeeded")
            else:
                if refresh_reason == "cancelled" or token.is_cancelled:
                    raise CancelledError(
                        "任务已被取消（Word 刷新已终止，临时产物已清理）。",
                        suggested_action="可在安全阶段后重新启动任务；上次有效输出已保留。",
                    )
                err = _refresh_error(refresh_reason, manifest.refreshTimeoutSeconds)
                result.events.append(StageEvent(
                    STAGE_WORD_REFRESH, "failed",
                    detail=_word_failure_detail(err.user_message, word_report),
                    error_code=err.code,
                    metrics=_word_stage_metrics(word_report),
                ))
                log.error(STAGE_WORD_REFRESH, exception=err)
                result.error_code = err.code
                _record_stage(STAGE_WORD_REFRESH, "failed")
                pending = _preserve_pending_output()
                if pending:
                    result.events.append(StageEvent(
                        STAGE_WORD_REFRESH, "warning",
                        detail="已保留可打开的待刷新副本：{0}".format(pending),
                    ))
                    result.pending_output_path = pending
                _cleanup_temp()
                write_state(
                    str(formal_output),
                    formal=False,
                    diagnostic=False,
                    app_version=log.app_version,
                    commit=get_commit_id(),
                    schema_version=manifest.schemaVersion,
                    stages=stage_summary,
                    failure_code=err.code,
                    compute_hash=False,
                )
                return result
        except CancelledError:
            _cleanup_temp()
            raise
        except Exception as exc:
            err = _map_exception(exc)
            result.events.append(StageEvent(
                STAGE_WORD_REFRESH, "failed", detail=err.user_message, error_code=err.code,
            ))
            log.error(STAGE_WORD_REFRESH, exception=exc)
            result.error_code = err.code
            _record_stage(STAGE_WORD_REFRESH, "failed")
            pending = _preserve_pending_output()
            if pending:
                result.events.append(StageEvent(
                    STAGE_WORD_REFRESH, "warning",
                    detail="已保留可打开的待刷新副本：{0}".format(pending),
                ))
                result.pending_output_path = pending
            _cleanup_temp()
            write_state(
                str(formal_output),
                formal=False,
                diagnostic=False,
                app_version=log.app_version,
                commit=get_commit_id(),
                schema_version=manifest.schemaVersion,
                stages=stage_summary,
                failure_code=err.code,
                compute_hash=False,
            )
            return result

    # --- 阶段 4：刷新后严格校验（临时文件） ---
    # 诊断模式跳过后校验（无 Word 刷新，require_refreshed 无意义）
    if skip_word_refresh:
        result.events.append(StageEvent(
            STAGE_VALIDATE_POST, "skipped",
            detail="诊断模式跳过刷新后校验",
        ))
        log.info(STAGE_VALIDATE_POST, "skipped")
        _record_stage(STAGE_VALIDATE_POST, "skipped")
        post_ok = True
    else:
        _check_cancel()
        result.events.append(StageEvent(STAGE_VALIDATE_POST, "started"))
        log.info(STAGE_VALIDATE_POST, "started")
        try:
            ok = validate_with_project(
                manifest, paths, output_override=str(temp_output),
                baseline=effective_baseline, require_refreshed=True,
                asset_overrides=asset_overrides,
                prepared_texts=prepared_texts,
                merge_policy=merge_policy,
                chapter_scope=effective_scope or None,
                chapter_order=effective_order,
            )
            if ok:
                result.events.append(StageEvent(
                    STAGE_VALIDATE_POST, "succeeded", detail="刷新后校验通过",
                ))
            else:
                post_report_path = paths.logs_dir / "{0}-validation.md".format(manifest.documentType)
                post_detail, post_metrics = _validation_failure_details(
                    manifest,
                    paths,
                    report_path=post_report_path,
                    content_root=content_root,
                    prefix="刷新后校验未通过",
                )
                result.events.append(StageEvent(
                    STAGE_VALIDATE_POST,
                    "failed",
                    detail=post_detail,
                    metrics=post_metrics,
                    error_code=ValidationError.code,
                ))
            log.info(STAGE_VALIDATE_POST, "succeeded" if ok else "failed")
            _record_stage(STAGE_VALIDATE_POST, "succeeded" if ok else "failed")
            post_ok = ok
            if not ok:
                result.error_code = ValidationError.code
        except CancelledError:
            _cleanup_temp()
            raise
        except Exception as exc:
            err = _map_exception(exc)
            result.events.append(StageEvent(
                STAGE_VALIDATE_POST, "failed", detail=err.user_message, error_code=err.code,
            ))
            log.error(STAGE_VALIDATE_POST, exception=exc)
            result.error_code = err.code
            _record_stage(STAGE_VALIDATE_POST, "failed")
            preserved = _preserve_pending_output()
            if preserved:
                result.events.append(StageEvent(
                    STAGE_VALIDATE_POST, "warning",
                    detail="已保留可打开的待确认副本：{0}".format(preserved),
                ))
                result.pending_output_path = preserved
                result.output_path = str(preserved)
            _cleanup_temp()
            write_state(
                str(formal_output),
                formal=False,
                diagnostic=False,
                app_version=log.app_version,
                commit=get_commit_id(),
                schema_version=manifest.schemaVersion,
                stages=stage_summary,
                failure_code=err.code,
                compute_hash=False,
            )
            return result

    # --- 阶段 5：原子发布（临界区，不可取消） ---
    if not post_ok:
        preserved = _preserve_pending_output()
        if preserved:
            result.events.append(StageEvent(
                STAGE_VALIDATE_POST, "warning",
                detail="已保留可打开的待确认副本：{0}".format(preserved),
            ))
            result.pending_output_path = preserved
            result.output_path = str(preserved)
        _cleanup_temp()
        write_state(
            str(formal_output),
            formal=False,
            diagnostic=skip_word_refresh,
            app_version=log.app_version,
            commit=get_commit_id(),
            schema_version=manifest.schemaVersion,
            stages=stage_summary,
            failure_code=ValidationError.code,
            compute_hash=False,
        )
        return result

    _check_cancel()
    result.events.append(StageEvent(STAGE_PUBLISH, "started"))
    log.info(STAGE_PUBLISH, "started")
    formal_state = state_file_for(formal_output)
    previous_output = paths.output_dir / ("." + output_name + ".previous.bak")
    previous_state = paths.output_dir / ("." + formal_state.name + ".previous.bak")
    had_previous_output = formal_output.exists()
    had_previous_state = formal_state.exists()
    # 发布回滚失败时保留上一版快照：否则 finally 会清掉唯一可恢复的
    # 上一版状态元数据（旧 DOCX + 新/无状态的不一致就永久固化了）。
    publish_restore_failed = False

    def _cleanup_publish_backups() -> None:
        for backup in (previous_output, previous_state):
            try:
                backup.unlink()
            except FileNotFoundError:
                pass

    def _restore_previous_publish() -> None:
        """状态写入失败时恢复发布前的 DOCX 与状态文件。"""
        if had_previous_output and previous_output.exists():
            os.replace(str(previous_output), str(formal_output))
        elif not had_previous_output:
            try:
                formal_output.unlink()
            except FileNotFoundError:
                pass
        if had_previous_state and previous_state.exists():
            os.replace(str(previous_state), str(formal_state))
        elif not had_previous_state:
            try:
                formal_state.unlink()
            except FileNotFoundError:
                pass

    try:
        with token.critical_section():
            _cleanup_publish_backups()
            if had_previous_output:
                shutil.copy2(str(formal_output), str(previous_output))
            if had_previous_state:
                shutil.copy2(str(formal_state), str(previous_state))

            # DOCX 与状态是两个文件，不能用一次 rename 同时提交。先保留上一版
            # 快照，任一后续步骤失败时回滚二者，避免“新 DOCX + 旧/无状态”。
            os.replace(str(temp_output), str(formal_output))
            is_formal = not skip_word_refresh
            write_state(
                str(formal_output),
                formal=is_formal,
                diagnostic=skip_word_refresh,
                app_version=log.app_version,
                commit=get_commit_id(),
                schema_version=manifest.schemaVersion,
                stages=stage_summary + [{"stage": STAGE_PUBLISH, "status": "succeeded"}],
                failure_code="",
                compute_hash=True,
            )

        _cleanup_publish_backups()
        result.events.append(StageEvent(
            STAGE_PUBLISH, "succeeded",
            detail="已原子发布到：{0}".format(formal_output.name),
        ))
        log.info(STAGE_PUBLISH, "succeeded", {"output": formal_output.name})
        _record_stage(STAGE_PUBLISH, "succeeded")
        result.success = True
        result.output_path = str(formal_output)

        # 成功版本写回清单。输出与状态已经一致提交，清单备份/写入失败只记录
        # 警告，不把有效产物误报为失败。
        manifest.mark_successful_build(log.app_version)
        try:
            manifest.save(paths.root)
        except Exception as exc:
            log.warn(STAGE_PUBLISH, "manifest_update_failed", {
                "errorType": type(exc).__name__,
            })
        log.info(STAGE_PUBLISH, "state_written", {
            "formal": is_formal,
            "diagnostic": skip_word_refresh,
        })
        if not skip_word_refresh:
            try:
                baseline_count = _refresh_content_baseline(paths)
                from doc_tool.application.content.writer import ChangeManifest
                ChangeManifest(paths.state_dir).clear()
                log.info(STAGE_PUBLISH, "content_baseline_refreshed", {
                    "files": baseline_count,
                })
            except Exception as exc:
                log.warn(STAGE_PUBLISH, "content_baseline_refresh_failed", {
                    "errorType": type(exc).__name__,
                })
                result.events.append(StageEvent(
                    STAGE_PUBLISH, "warning",
                    detail="内容基线刷新失败（不影响本次发布）：{0}".format(
                        type(exc).__name__
                    ),
                ))
        try:
            from doc_tool.application.content.history import BuildHistoryStore

            BuildHistoryStore(paths.state_dir).archive(
                manifest,
                paths.resolve(manifest.relative_content_root()),
                paths.resolve(manifest.relative_template_docx()),
                paths.resolve(manifest.relative_asset_root()),
                formal_output,
                diagnostic=skip_word_refresh,
            )
        except Exception as exc:
            log.warn(STAGE_PUBLISH, "history_archive_failed", {
                "errorType": type(exc).__name__,
            })
            # 归档失败不阻断发布，但必须对用户可见，否则追溯链断裂无提示。
            result.events.append(StageEvent(
                STAGE_PUBLISH, "warning",
                detail="历史归档失败（不影响本次发布）：{0}".format(type(exc).__name__),
            ))
    except CancelledError:
        # 临界区内取消不中断，但这里已经是发布临界区
        _cleanup_temp()
        raise
    except Exception as exc:
        try:
            with token.critical_section():
                _restore_previous_publish()
        except OSError as restore_exc:
            publish_restore_failed = True
            log.error(STAGE_PUBLISH, status="rollback_failed", exception=restore_exc)
            # 恢复失败时保留 .previous.bak 快照（finally 不再清理），
            # 并透出可见提示，供用户手动恢复上一版状态元数据。
            result.events.append(StageEvent(
                STAGE_PUBLISH, "warning",
                detail=(
                    "发布回滚失败，已保留上一版快照：{0} / {1}。".format(
                        previous_output.name, previous_state.name
                    )
                ),
            ))
        err = _map_exception(exc)
        result.events.append(StageEvent(
            STAGE_PUBLISH, "failed", detail=err.user_message, error_code=err.code,
        ))
        log.error(STAGE_PUBLISH, exception=exc)
        result.error_code = err.code
        _record_stage(STAGE_PUBLISH, "failed")
        _cleanup_temp()
        write_state(
            str(formal_output),
            formal=False,
            diagnostic=skip_word_refresh,
            app_version=log.app_version,
            commit=get_commit_id(),
            schema_version=manifest.schemaVersion,
            stages=stage_summary,
            failure_code=err.code,
            compute_hash=False,
        )
    finally:
        if not publish_restore_failed:
            _cleanup_publish_backups()

    return result
