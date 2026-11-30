# -*- coding: utf-8 -*-
"""Word 互转适配器：DOCX/DOC → PDF、PDF → DOCX、HTML → DOCX/PDF、RTF/ODT 导入，
全部由本机 Word 完成。

两条设计约束都来自真机实测，改动前请先复现：

1. **不用 ``scripts/refresh_fields.py`` 的子进程 worker 模式**。那里的命令是
   ``[sys.executable, __file__, "--worker"]``，冻结态下 ``sys.executable`` 是
   ``DocTool.exe`` 本身，重新拉起会进 GUI 而不是脚本入口。这里改成后台线程执行
   COM，超时后按 PID 终止本次专用 Word 进程树（``DispatchEx`` 保证是我们自己的
   Word，绝不影响用户已打开的会话）。
2. **不能用解析字节的方式校验 PDF 产物**。亿赛通 DocGuard 环境下 Word 写出的
   PDF 密文落盘，非信任进程（本应用、python、pdftotext）读到的都是密文，
   ``pypdf`` 必然报 ``invalid pdf header``。因此 PDF 侧只校验「存在且非零字节」，
   DOCX 侧仍沿用 Word 只读复打开验证。

真机探针结论（scripts/probes/probe_group_a.py，2026-08 实测）：

- RTF、ODT 都能被 Word 静默打开并 ``SaveAs2`` 成 DOCX（wdFormatXMLDocument=12）；
  MHT 三种规范变体全部被本机 Word 拒绝打开（com_error「命令失败」），因此
  MHT 方向不提供。
- ``ExportAsFixedFormat`` 的页范围导出走 ``Range=wdExportFromTo(3) + From/To``
  关键字参数，HTML 与 DOCX 源均实测通过。
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple, Union

from doc_tool.domain.word_operations import (
    STAGE_BUSY_LOCK,
    STAGE_LABELS,
    STAGE_OPEN,
    STAGE_PENDING,
    STAGE_PROCESS,
    STAGE_QUIT,
    STAGE_SAVE,
    STAGE_START,
    WordOperationReport,
    budgets_for_timeout,
    stop_and_cleanup,
)

MODE_DOCX_TO_PDF = "docx_to_pdf"
MODE_PDF_TO_DOCX = "pdf_to_docx"
MODE_HTML_TO_DOCX = "html_to_docx"
MODE_HTML_TO_PDF = "html_to_pdf"
MODE_IMPORT_TO_DOCX = "import_to_docx"
MODE_IMPORT_TO_PDF = "import_to_pdf"
CONVERT_MODES = (
    MODE_DOCX_TO_PDF,
    MODE_PDF_TO_DOCX,
    MODE_HTML_TO_DOCX,
    MODE_HTML_TO_PDF,
    MODE_IMPORT_TO_DOCX,
    MODE_IMPORT_TO_PDF,
)
# 产出 PDF 的模式（ExportAsFixedFormat），支持页范围。
PDF_EXPORT_MODES = (MODE_DOCX_TO_PDF, MODE_HTML_TO_PDF, MODE_IMPORT_TO_PDF)

REASON_OK = "ok"
REASON_TIMEOUT = "timeout"
REASON_WORD_UNAVAILABLE = "word_unavailable"
REASON_CONVERT_FAILED = "convert_failed"
REASON_OUTPUT_MISSING = "output_missing"
CONVERT_REASONS = (
    REASON_OK,
    REASON_TIMEOUT,
    REASON_WORD_UNAVAILABLE,
    REASON_CONVERT_FAILED,
    REASON_OUTPUT_MISSING,
)

# Word 常量：wdExportFormatPDF / wdFormatXMLDocument / wdStatisticPages /
# wdPaperA4 / wdPortrait / wdExportFromTo。页边距一律按点数设置（72pt = 2.54cm）。
_WD_EXPORT_PDF = 17
_WD_EXPORT_FROM_TO = 3
_WD_FORMAT_DOCX = 12
_WD_STATISTIC_PAGES = 2
_WD_PAPER_A4 = 7
_WD_PORTRAIT = 0
_WD_LANDSCAPE = 1
_MARGIN_TOP_PT = 72.0
_MARGIN_BOTTOM_PT = 72.0
_MARGIN_SIDE_PT = 85.05

# 各方向的默认单文件超时（秒）。量级差别来自实测（同一 21 页模板）：
# DOCX→PDF 导出约 6 秒；PDF→Word 预热后 7.5 秒、Word 首次冷启动重排引擎要 84 秒；
# HTML→Word 与导出同量级。默认值按最坏情况留量。
DOCX_TO_PDF_TIMEOUT_SECONDS = 300
PDF_TO_DOCX_TIMEOUT_SECONDS = 900
HTML_TO_DOCX_TIMEOUT_SECONDS = 300
HTML_TO_PDF_TIMEOUT_SECONDS = 300
IMPORT_TO_DOCX_TIMEOUT_SECONDS = 300
IMPORT_TO_PDF_TIMEOUT_SECONDS = 300
_DEFAULT_TIMEOUTS = {
    MODE_DOCX_TO_PDF: DOCX_TO_PDF_TIMEOUT_SECONDS,
    MODE_PDF_TO_DOCX: PDF_TO_DOCX_TIMEOUT_SECONDS,
    MODE_HTML_TO_DOCX: HTML_TO_DOCX_TIMEOUT_SECONDS,
    MODE_HTML_TO_PDF: HTML_TO_PDF_TIMEOUT_SECONDS,
    MODE_IMPORT_TO_DOCX: IMPORT_TO_DOCX_TIMEOUT_SECONDS,
    MODE_IMPORT_TO_PDF: IMPORT_TO_PDF_TIMEOUT_SECONDS,
}
DEFAULT_TIMEOUT_SECONDS = DOCX_TO_PDF_TIMEOUT_SECONDS


def default_timeout_seconds(mode: str) -> int:
    """该方向的建议默认超时（秒）。"""
    return _DEFAULT_TIMEOUTS.get(mode, DOCX_TO_PDF_TIMEOUT_SECONDS)


@dataclass
class WordConversionOutcome:
    """一次互转的结果。``detail`` 面向用户，不含堆栈。

    ``error_code`` 仅在失败且原因键映射不出更精确的错误码时由适配器给出
    （如页范围越界 → E6008）；批量层优先采用它，否则按 ``reason`` 映射。
    """

    mode: str
    source: str
    target: str
    ok: bool = False
    reason: str = REASON_CONVERT_FAILED
    detail: str = ""
    elapsed_seconds: float = 0.0
    pages: int = 0
    error_code: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "source": self.source,
            "target": self.target,
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "elapsedSeconds": round(self.elapsed_seconds, 2),
            "pages": self.pages,
            "errorCode": self.error_code,
        }


class _WordHandle:
    """在工作线程与应用线程之间传递本次 Word 进程 PID，供超时后清理。

    V4.0 40-B：同时记录**当前阶段**和**归属证据**，超时后由监督者据此判断
    能否安全清理，以及“卡在哪一步”的真实事实（不假称已停止）。
    """

    def __init__(self) -> None:
        self._pid: Optional[int] = None
        self._lock = threading.RLock()
        self._busy = False
        self._stage = ""
        self._owned_proven = False

    # --- 阶段（供 UI 显示“现在在做什么”、超时归类） ---

    @property
    def stage(self) -> str:
        with self._lock:
            return self._stage

    @property
    def busy(self) -> bool:
        """是否正处于一次 Word 会话中（忙锁的真实所有者）。"""
        with self._lock:
            return self._busy

    def begin(self, stage: str) -> None:
        with self._lock:
            self._busy = True
            self._stage = stage

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self._stage = stage

    def end(self) -> None:
        with self._lock:
            self._busy = False
            self._stage = ""

    # --- 归属 ---

    def attach(self, word, pids_before: Optional[set] = None) -> None:
        pid = _word_pid(word, pids_before)
        with self._lock:
            self._pid = pid
            if pid:
                self._owned_proven = True

    def detach(self) -> None:
        with self._lock:
            self._pid = None

    def ownership(self, report=None):
        """本次实例的归属证据；无法证明时返回未知（不清理用户 Word）。"""
        from doc_tool.domain.word_operations import (
            ownership_from_object, ownership_from_pid_diff,
        )

        with self._lock:
            pid = self._pid
            proven = self._owned_proven
        if pid and proven:
            before = report.ownership.pidsBefore if report is not None else None
            return ownership_from_pid_diff(pid, before)
        return ownership_from_object(None, None)

    def kill(self) -> None:
        with self._lock:
            pid = self._pid
            self._pid = None
        _kill_process_tree(pid)


def _get_winword_pids() -> set:
    """获取系统当前所有 WINWORD.EXE 进程的 PID 集合。"""
    if os.name != "nt":
        return set()
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        TH32CS_SNAPPROCESS = 0x00000002

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_char * 260),
            ]

        h_snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if h_snap == -1 or h_snap == 0xFFFFFFFF:
            return set()
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        pids = set()
        try:
            if kernel32.Process32First(h_snap, ctypes.byref(pe)):
                while True:
                    if pe.szExeFile.lower() == b"winword.exe":
                        pids.add(int(pe.th32ProcessID))
                    if not kernel32.Process32Next(h_snap, ctypes.byref(pe)):
                        break
        finally:
            kernel32.CloseHandle(h_snap)
        return pids
    except Exception:
        return set()


def _word_pid(word, pids_before: Optional[set] = None) -> Optional[int]:
    """精准获取 Word 进程的 PID。
    
    Word.Application 对象没有 .Hwnd 属性；通过启动前后差集与 ActiveWindow 提取 PID。
    """
    if pids_before is not None:
        try:
            pids_after = _get_winword_pids()
            diff = pids_after - pids_before
            if len(diff) == 1:
                return next(iter(diff))
        except Exception:
            pass
    try:
        import win32process

        if hasattr(word, "ActiveWindow") and word.ActiveWindow is not None:
            return int(win32process.GetWindowThreadProcessId(int(word.ActiveWindow.Hwnd))[1])
    except Exception:
        pass
    try:
        import win32process

        hwnd = getattr(word, "Hwnd", None)
        if hwnd:
            return int(win32process.GetWindowThreadProcessId(int(hwnd))[1])
    except Exception:
        pass
    return None


def _kill_process_tree(pid: Optional[int]) -> None:
    if not pid:
        return
    try:
        import subprocess

        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    except Exception:
        # 清理失败不遮蔽原始结果：挂起的工作线程会在 Word 消失后自行抛错退出。
        pass


def _outcome(
    mode: str,
    source: Path,
    target: Path,
    ok: bool,
    reason: str,
    detail: str = "",
    pages: int = 0,
    elapsed_seconds: float = 0.0,
    error_code: Optional[str] = None,
) -> WordConversionOutcome:
    return WordConversionOutcome(
        mode=mode,
        source=str(source),
        target=str(target),
        ok=ok,
        reason=reason,
        detail=detail,
        pages=pages,
        elapsed_seconds=elapsed_seconds,
        error_code=error_code,
    )


def _open_word_document(word, path: Path, mode: str):
    """按方向打开源文件。入参组合都经真机探针验证。

    - DOCX→PDF 走与 refresh_fields 同套只读入参：互转绝不改动源文档；
    - HTML/RTF/ODT 导入与 HTML→PDF 需要可写打开：排版收口、页边距或另存
      都发生在打开后的文档对象上；
    - PDF 侧必须关掉格式转换确认框，否则无头 Word 会永久等待用户应答。
    """
    if mode == MODE_DOCX_TO_PDF:
        return word.Documents.Open(
            FileName=os.path.abspath(str(path)),
            ConfirmConversions=False,
            ReadOnly=True,
            AddToRecentFiles=False,
            Revert=False,
            Visible=False,
            OpenAndRepair=False,
            NoEncodingDialog=True,
        )
    if mode in (MODE_HTML_TO_DOCX, MODE_HTML_TO_PDF, MODE_IMPORT_TO_DOCX, MODE_IMPORT_TO_PDF):
        # 需要可写打开：导入后还要设纸张页边距、按需插入目录或另存新文件。
        return word.Documents.Open(
            FileName=os.path.abspath(str(path)),
            ConfirmConversions=False,
            ReadOnly=False,
            AddToRecentFiles=False,
            Visible=False,
        )
    # PDF 侧必须关掉格式转换确认框，否则无头 Word 会永久等待用户应答。
    return word.Documents.Open(
        FileName=os.path.abspath(str(path)),
        ConfirmConversions=False,
        ReadOnly=True,
        AddToRecentFiles=False,
        Visible=False,
    )


def _page_count(document) -> int:
    try:
        return int(document.ComputeStatistics(_WD_STATISTIC_PAGES))
    except Exception:
        return 0


def _export_pdf(document, target: Path, page_range: Optional[Tuple[int, int]]) -> Optional[str]:
    """ExportAsFixedFormat，支持可选页范围。返回错误说明，正常返回空串。

    页范围走 ``Range=wdExportFromTo + From/To`` 关键字（真机探针实测可用）。
    上界超出文档页数时按页数收口；下界超页才报错。
    """
    if page_range is None:
        document.ExportAsFixedFormat(str(target), _WD_EXPORT_PDF)
        return ""
    pages = _page_count(document)
    from_page, to_page = page_range
    if pages and from_page > pages:
        return "页范围 {0}-{1} 超出文档页数（共 {2} 页）".format(from_page, to_page, pages)
    if pages and to_page > pages:
        to_page = pages
    document.ExportAsFixedFormat(
        str(target), _WD_EXPORT_PDF,
        Range=_WD_EXPORT_FROM_TO, From=from_page, To=to_page,
    )
    return ""


def _embed_linked_pictures(document) -> str:
    """把 HTML 导入产生的「链接图片」转为内嵌，返回给用户看的说明。

    实测 Word 从 HTML 导入 ``<img>`` 时默认只建外部链接（``word/media`` 是空的），
    产物发给别人就丢图；必须 ``SavePictureWithDocument = True`` 再 ``BreakLink``
    才真正进包。逆序遍历：BreakLink 会改动 InlineShapes 集合。
    """
    try:
        total = int(document.InlineShapes.Count)
    except Exception:
        return ""
    if total <= 0:
        return ""
    embedded = 0
    failed = 0
    for index in range(total, 0, -1):
        try:
            link = document.InlineShapes.Item(index).LinkFormat
        except Exception:
            continue
        if link is None:
            continue
        try:
            link.SavePictureWithDocument = True
            link.BreakLink()
            embedded += 1
        except Exception:
            failed += 1
    note = "图片已内嵌 {0} 张".format(embedded) if embedded else ""
    if failed:
        note += "{0}未能内嵌 {1} 张（换机可能丢图）".format("，" if note else "", failed)
    return note


def _html_requests_landscape(source: Path) -> bool:
    """检测临时 HTML 是否声明了宽表横向输出（``doc-tool-landscape``）。"""
    if source.suffix.lower() not in (".html", ".htm"):
        return False
    try:
        head = source.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return False
    return 'name="doc-tool-landscape"' in head and 'content="1"' in head


def _apply_word_layout(document, with_toc: bool, *, landscape: bool = False) -> str:
    """HTML 导入后的排版收口：图片内嵌、纸张与页边距、（可选）自动目录。

    CSS 的 ``@page`` 在 Word 的 HTML 导入器里不可靠，纸张与页边距一律在这里显式
    设置；目录用内置标题样式（1~3 级）生成，插入后立即刷新域，避免出现
    「错误!未定义书签」。宽表（>6 列）自动切换 A4 横向并自适应表格列宽。
    """
    notes: List[str] = []
    pictures = _embed_linked_pictures(document)
    if pictures:
        notes.append(pictures)
    try:
        setup = document.PageSetup
        setup.PaperSize = _WD_PAPER_A4
        setup.Orientation = _WD_LANDSCAPE if landscape else _WD_PORTRAIT
        if landscape:
            setup.TopMargin = 54.0
            setup.BottomMargin = 54.0
            setup.LeftMargin = 54.0
            setup.RightMargin = 54.0
            notes.append("宽表已自动切换 A4 横向")
        else:
            setup.TopMargin = _MARGIN_TOP_PT
            setup.BottomMargin = _MARGIN_BOTTOM_PT
            setup.LeftMargin = _MARGIN_SIDE_PT
            setup.RightMargin = _MARGIN_SIDE_PT
    except Exception as exc:
        notes.append("页面设置未生效（{0}）".format(_classify_failure(exc)))
    if landscape:
        try:
            for idx in range(1, int(document.Tables.Count) + 1):
                document.Tables.Item(idx).AutoFitBehavior(2)  # wdAutoFitWindow
        except Exception:
            pass
    if with_toc:
        try:
            document.TablesOfContents.Add(
                document.Range(0, 0),
                UseHeadingStyles=True,
                UpperHeadingLevel=1,
                LowerHeadingLevel=3,
            )
            document.Repaginate()
            document.Fields.Update()
            notes.append("已插入 1~3 级目录")
        except Exception as exc:
            notes.append("目录插入失败：{0!r}".format(exc))
    return "；".join(notes)


def _verify_docx_output(word, target: Path) -> Tuple[str, int]:
    """产物 DOCX 的存在性 + Word 只读复打开校验。

    返回 ``(失败说明, 段落数)``；说明为空串表示校验通过。
    """
    missing = _missing_output(target)
    if missing:
        return (missing, 0)
    reopened = _open_word_document(word, target, MODE_DOCX_TO_PDF)
    try:
        paragraphs = int(reopened.Paragraphs.Count)
    except Exception:
        paragraphs = 0
    reopened.Close(SaveChanges=False)
    if paragraphs <= 0:
        return ("Word 复打开后文档不含任何段落", 0)
    return ("", paragraphs)


def _run_session(
    source: Path,
    target: Path,
    mode: str,
    handle: _WordHandle,
    with_toc: bool = False,
    page_range: Optional[Tuple[int, int]] = None,
    report=None,
    progress_cb=None,
) -> WordConversionOutcome:
    def _stage(name: str, detail: str = "") -> None:
        """记录阶段开始（40-B）：UI 与超时分类读同一份真实事实。"""
        handle.set_stage(name)
        if report is not None:
            report.stage(name, detail, outcome=STAGE_PENDING)
        if progress_cb is not None:
            # 进度回调只用于展示真实阶段；回调本身失败不影响 Word 动作。
            try:
                progress_cb(name, detail)
            except Exception:  # noqa: BLE001
                pass

    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        return _outcome(
            mode, source, target, False, REASON_WORD_UNAVAILABLE,
            "未安装 pywin32，无法调用 Word：{0}".format(exc),
        )

    word = None
    opened = None
    try:
        pythoncom.CoInitialize()
        try:
            _stage(STAGE_BUSY_LOCK, "等待可用的 Word 会话")
            started_busy = time.monotonic()
            pids_before = _get_winword_pids()
            if report is not None:
                report.ownership.pidsBefore = sorted(pids_before)
            _stage(STAGE_START, "启动专用 Word 实例")
            started_start = time.monotonic()
            word = win32com.client.DispatchEx("Word.Application")
            handle.attach(word, pids_before)
            if report is not None:
                report.timed(STAGE_START, started_start, "专用 Word 实例已建立")
            word.Visible = False
            word.DisplayAlerts = 0  # wdAlertsNone
            try:
                word.AutomationSecurity = 3  # 绝不执行文档宏
            except Exception:
                pass
            parent = os.path.dirname(os.path.abspath(str(target)))
            if parent:
                os.makedirs(parent, exist_ok=True)

            return _execute_with_word(
                word,
                source,
                target,
                mode,
                handle,
                with_toc=with_toc,
                page_range=page_range,
                report=report,
                stage_fn=_stage,
            )
        finally:
            if opened is not None:
                try:
                    opened.Close(SaveChanges=False)
                except Exception:
                    pass
            if word is not None:
                # 先 Quit、失败才按 PID 杀进程树；不能先 detach——pid 一旦
                # 清空，Quit 失败分支的 kill 就拿不到目标，Word 进程会泄漏。
                _stage(STAGE_QUIT, "退出 Word")
                started_quit = time.monotonic()
                try:
                    word.Quit(SaveChanges=False)
                    if report is not None:
                        report.timed(STAGE_QUIT, started_quit, "Word 已退出")
                except Exception:
                    handle.kill()
                handle.detach()
                handle.end()
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
    except Exception as exc:
        reason = _classify_failure(exc)
        return _outcome(mode, source, target, False, reason, repr(exc)[:300])


def _execute_with_word(
    word,
    source: Path,
    target: Path,
    mode: str,
    handle: _WordHandle,
    *,
    with_toc: bool = False,
    page_range: Optional[Tuple[int, int]] = None,
    report=None,
    stage_fn=None,
) -> WordConversionOutcome:
    """在已就绪的 Word 实例上执行单文件 Open → 导出/另存 → Close。"""
    def _stage(name: str, detail: str = "") -> None:
        if stage_fn is not None:
            stage_fn(name, detail)

    opened = None
    try:
        parent = os.path.dirname(os.path.abspath(str(target)))
        if parent:
            os.makedirs(parent, exist_ok=True)
        _stage(STAGE_OPEN, "打开 {0}".format(source.name))
        started_open = time.monotonic()
        opened = _open_word_document(word, source, mode)
        if handle._pid is None:
            handle.attach(word)
        if report is not None:
            report.timed(STAGE_OPEN, started_open, "已打开源文档")

        if mode in PDF_EXPORT_MODES:
            _stage(STAGE_PROCESS, "刷新分页并导出 PDF")
            started_process = time.monotonic()
            pages = _page_count(opened)
            try:
                opened.Repaginate()
            except Exception:
                pass
            notes = ""
            if mode == MODE_HTML_TO_PDF:
                notes = _apply_word_layout(
                    opened, with_toc, landscape=_html_requests_landscape(source)
                )
            problem = _export_pdf(opened, target, page_range)
            opened.Close(SaveChanges=False)
            opened = None
            if report is not None:
                report.timed(STAGE_SAVE, started_process, "已写出 PDF")
            if problem:
                return _outcome(
                    mode, source, target, False, REASON_CONVERT_FAILED, problem,
                    pages=pages, error_code="E6008",
                )
            missing = _missing_output(target)
            if missing:
                return _outcome(mode, source, target, False, REASON_OUTPUT_MISSING, missing)
            detail = "源文档 {0} 页，PDF 已生成".format(pages) if pages else "PDF 已生成"
            if page_range is not None:
                effective_to = page_range[1]
                if pages and effective_to > pages:
                    effective_to = pages
                detail += "（第 {0}-{1} 页）".format(page_range[0], effective_to)
            if notes:
                detail += "；{0}".format(notes)
            return _outcome(
                mode, source, target, True, REASON_OK, detail, pages=pages
            )

        if mode == MODE_IMPORT_TO_DOCX:
            _stage(STAGE_SAVE, "另存为 DOCX")
            started_save = time.monotonic()
            opened.SaveAs2(str(target), FileFormat=_WD_FORMAT_DOCX)
            opened.Close(SaveChanges=False)
            opened = None
            if report is not None:
                report.timed(STAGE_SAVE, started_save, "已写出 DOCX")
            problem, paragraphs = _verify_docx_output(word, target)
            if problem:
                return _outcome(mode, source, target, False, REASON_OUTPUT_MISSING, problem)
            return _outcome(
                mode, source, target, True, REASON_OK,
                "导入 Word 完成，{0} 段".format(paragraphs),
            )

        if mode == MODE_PDF_TO_DOCX:
            _stage(STAGE_SAVE, "另存为 DOCX")
            started_save = time.monotonic()
            opened.SaveAs2(str(target), FileFormat=_WD_FORMAT_DOCX)
            opened.Close(SaveChanges=False)
            opened = None
            if report is not None:
                report.timed(STAGE_SAVE, started_save, "已写出 DOCX")
            problem, paragraphs = _verify_docx_output(word, target)
            if problem:
                return _outcome(mode, source, target, False, REASON_OUTPUT_MISSING, problem)
            return _outcome(
                mode, source, target, True, REASON_OK,
                "PDF → Word {0} 段".format(paragraphs),
            )

        _stage(STAGE_PROCESS, "排版收口（图片内嵌、纸张页边距、目录）")
        started_process = time.monotonic()
        notes = _apply_word_layout(opened, with_toc)
        _stage(STAGE_SAVE, "另存为 DOCX")
        started_save = time.monotonic()
        opened.SaveAs2(str(target), FileFormat=_WD_FORMAT_DOCX)
        opened.Close(SaveChanges=False)
        opened = None
        if report is not None:
            report.timed(STAGE_PROCESS, started_process, notes or "排版收口完成")
            report.timed(STAGE_SAVE, started_save, "已写出 DOCX")
        problem, paragraphs = _verify_docx_output(word, target)
        if problem:
            return _outcome(mode, source, target, False, REASON_OUTPUT_MISSING, problem)
        detail = "HTML → Word {0} 段".format(paragraphs)
        if notes:
            detail += "；{0}".format(notes)
        return _outcome(mode, source, target, True, REASON_OK, detail)
    finally:
        if opened is not None:
            try:
                opened.Close(SaveChanges=False)
            except Exception:
                pass


def _is_rpc_fatal(exc: BaseException) -> bool:
    """判断异常是否为 COM RPC 断开/进程崩溃类错误（需要销毁并重建 Word 实例）。"""
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "0x800706be",
            "-2147023170",
            "0x800706ba",
            "-2147023174",
            "0x80010108",
            "-2147417848",
            "0x80010100",
            "rpc",
            "被调用方拒绝",
            "服务器出现意外情况",
        )
    )


class WordConvertSession:
    """批内 Word COM 会话复用器：同批多文件复用单一专用 Word 实例并在故障后自愈。

    用法::

        with WordConvertSession() as session:
            for src, dst in jobs:
                outcome = session.convert_document(src, dst, mode)
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job_queue: Optional[queue.Queue] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._handle: Optional[_WordHandle] = None
        self._closed = False

    def __enter__(self) -> "WordConvertSession":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _start_worker(self) -> None:
        job_q: queue.Queue = queue.Queue()
        handle = _WordHandle()

        def _worker() -> None:
            try:
                import pythoncom
                import win32com.client
            except ImportError as exc:
                while True:
                    item = job_q.get()
                    if item is None:
                        break
                    job, done_ev, box = item
                    box.append(_outcome(
                        job["mode"], job["source"], job["target"],
                        False, REASON_WORD_UNAVAILABLE,
                        "未安装 pywin32，无法调用 Word：{0}".format(exc),
                    ))
                    done_ev.set()
                return

            word = None
            pythoncom.CoInitialize()
            try:
                while True:
                    item = job_q.get()
                    if item is None:
                        break
                    job, done_ev, box = item
                    source = job["source"]
                    target = job["target"]
                    mode = job["mode"]
                    report = job["report"]
                    progress_cb = job["progress_cb"]

                    def _stage(name: str, detail: str = "") -> None:
                        handle.set_stage(name)
                        if report is not None:
                            report.stage(name, detail, outcome=STAGE_PENDING)
                        if progress_cb is not None:
                            try:
                                progress_cb(name, detail)
                            except Exception:
                                pass

                    try:
                        if word is None:
                            _stage(STAGE_BUSY_LOCK, "等待可用的 Word 会话")
                            pids_before = _get_winword_pids()
                            if report is not None:
                                report.ownership.pidsBefore = sorted(pids_before)
                            _stage(STAGE_START, "启动专用 Word 实例")
                            started_start = time.monotonic()
                            word = win32com.client.DispatchEx("Word.Application")
                            handle.attach(word, pids_before)
                            if report is not None:
                                report.timed(STAGE_START, started_start, "专用 Word 实例已建立")
                            word.Visible = False
                            word.DisplayAlerts = 0
                            try:
                                word.AutomationSecurity = 3
                            except Exception:
                                pass
                        outcome = _execute_with_word(
                            word,
                            source,
                            target,
                            mode,
                            handle,
                            with_toc=job["with_toc"],
                            page_range=job["page_range"],
                            report=report,
                            stage_fn=_stage,
                        )
                        box.append(outcome)
                    except Exception as exc:
                        reason = _classify_failure(exc)
                        if _is_rpc_fatal(exc):
                            # 熔断：RPC 断开时立即按归属销毁当前实例，下个文件冷启干净实例
                            handle.kill()
                            handle.detach()
                            word = None
                        box.append(_outcome(mode, source, target, False, reason, repr(exc)[:300]))
                    finally:
                        handle.end()
                        done_ev.set()
            finally:
                if word is not None:
                    try:
                        word.Quit(SaveChanges=False)
                    except Exception:
                        handle.kill()
                handle.detach()
                handle.end()
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        thread = threading.Thread(
            target=_worker, name="doc-tool-word-session", daemon=True
        )
        # 调用方已持有 self._lock；先绑定句柄再启动线程，避免重复加锁死锁
        self._job_queue = job_q
        self._worker_thread = thread
        self._handle = handle
        thread.start()

    def _reset_worker_after_fault(self) -> None:
        with self._lock:
            old_q = self._job_queue
            old_handle = self._handle
            self._job_queue = None
            self._worker_thread = None
            self._handle = None
        if old_handle is not None:
            old_handle.kill()
            old_handle.detach()
            old_handle.end()
        if old_q is not None:
            try:
                old_q.put(None)
            except Exception:
                pass

    def convert_document(
        self,
        source: Path,
        target: Path,
        mode: str,
        timeout_seconds: Optional[float] = None,
        with_toc: bool = False,
        page_range: Optional[Tuple[int, int]] = None,
        report: Optional[WordOperationReport] = None,
        budgets=None,
        progress_cb: Optional[Callable[[str, str], None]] = None,
        cancel_token=None,
    ) -> WordConversionOutcome:
        if mode not in CONVERT_MODES:
            raise ValueError("未知转换方向: {0}".format(mode))
        if timeout_seconds is None:
            timeout_seconds = float(default_timeout_seconds(mode))
        source = Path(source)
        target = Path(target)
        if not source.is_file():
            return _outcome(mode, source, target, False, REASON_CONVERT_FAILED, "源文件不存在")

        if report is None:
            report = WordOperationReport(
                operation="word-convert:{0}".format(mode),
                source=str(source), target=str(target),
                budgets=budgets if budgets is not None else budgets_for_timeout(timeout_seconds),
            )
        elif budgets is not None:
            report.budgets = budgets

        with self._lock:
            if self._closed:
                return _outcome(mode, source, target, False, REASON_CONVERT_FAILED, "Word 会话已关闭")
            if self._job_queue is None or self._worker_thread is None or not self._worker_thread.is_alive():
                self._start_worker()
            job_q = self._job_queue
            handle = self._handle

        def _abort_owned_word() -> None:
            if handle is not None and handle._owned_proven:
                handle.kill()

        if cancel_token is not None and hasattr(cancel_token, "register_abort_hook"):
            cancel_token.register_abort_hook(_abort_owned_word)

        done_ev = threading.Event()
        box: list = []
        started = time.monotonic()
        try:
            job_q.put((
                {
                    "source": source,
                    "target": target,
                    "mode": mode,
                    "with_toc": with_toc,
                    "page_range": page_range,
                    "report": report,
                    "progress_cb": progress_cb,
                },
                done_ev,
                box,
            ))
            finished = done_ev.wait(timeout=max(1.0, float(timeout_seconds)))
        finally:
            if cancel_token is not None and hasattr(cancel_token, "unregister_abort_hook"):
                cancel_token.unregister_abort_hook(_abort_owned_word)

        elapsed = time.monotonic() - started
        if not finished:
            stage = (handle.stage if handle is not None else None) or STAGE_PROCESS
            if handle is not None:
                report.set_ownership(handle.ownership(report))
                stop = stop_and_cleanup(handle, report.budgets.stop, report=report)
            else:
                stop = None
            self._reset_worker_after_fault()
            detail = "Word「{0}」超过 {1:g} 秒，{2}".format(
                STAGE_LABELS.get(stage, stage),
                float(timeout_seconds),
                stop.summary_line() if stop else "已销毁当前 Word 实例",
            )
            return _outcome(mode, source, target, False, REASON_TIMEOUT, detail, elapsed_seconds=elapsed)

        outcome = box[0] if box else _outcome(
            mode, source, target, False, REASON_CONVERT_FAILED, "Word 会话未返回结果"
        )
        outcome.elapsed_seconds = elapsed
        if not outcome.ok and _is_rpc_fatal(RuntimeError(outcome.detail)):
            self._reset_worker_after_fault()
        return outcome

    def close(self) -> None:
        with self._lock:
            self._closed = True
            job_q = self._job_queue
            thread = self._worker_thread
            handle = self._handle
            self._job_queue = None
            self._worker_thread = None
            self._handle = None
        if job_q is not None:
            try:
                job_q.put(None)
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=8.0)
            if thread.is_alive() and handle is not None:
                handle.kill()
                thread.join(timeout=2.0)


def _missing_output(target: Path) -> str:
    """返回产物缺失/不可用的说明，正常时返回空串。"""
    if not os.path.isfile(str(target)):
        return "Word 未生成输出文件：{0}".format(Path(target).name)
    try:
        if os.path.getsize(str(target)) <= 0:
            return "Word 生成的输出文件为空：{0}".format(Path(target).name)
    except OSError as exc:
        return "无法确认输出文件状态：{0}".format(exc)
    return ""


def _classify_failure(exc: BaseException) -> str:
    text = str(exc)
    lower = text.lower()
    if (
        "pywin32" in lower
        or "win32com" in lower
        or "word.application" in lower
        or "没有注册类" in text
    ):
        return REASON_WORD_UNAVAILABLE
    # 权限/占用错误（拒绝访问、文件被锁定）不是「没装 Word」，保留为转换失败，
    # 让用户按输出文件/源文件权限处理，而不是去装 Word。
    return REASON_CONVERT_FAILED


def convert_document(
    source: Path,
    target: Path,
    mode: str,
    timeout_seconds: Optional[float] = None,
    with_toc: bool = False,
    page_range: Optional[Tuple[int, int]] = None,
    report: Optional[WordOperationReport] = None,
    budgets=None,
    progress_cb: Optional[Callable[[str, str], None]] = None,
    cancel_token=None,
) -> WordConversionOutcome:
    """把 ``source`` 转成 ``target``。方向由 ``mode`` 指定。

    始终在独立线程里跑一次 Word COM：COM 调用不可中断，超时只能终止本次专用
    Word 进程，让挂起的调用抛错自行结束（daemon 线程随之退出）。
    ``page_range`` 仅对 PDF 导出模式生效，形如 ``(起始页, 结束页)``（1 起）。

    V4.0 40-B：``report`` 为可选的阶段/预算/归属记录；``budgets`` 可显式覆盖
    阶段预算（默认按既有单值超时换算，保持历史调用方语义）。超时后按
    **停止预算**确认终止并登记清理事实，无法证明归属时不清理用户 Word。
    """
    if mode not in CONVERT_MODES:
        raise ValueError("未知转换方向: {0}".format(mode))
    if timeout_seconds is None:
        timeout_seconds = float(default_timeout_seconds(mode))
    source = Path(source)
    target = Path(target)
    if not source.is_file():
        return _outcome(mode, source, target, False, REASON_CONVERT_FAILED, "源文件不存在")

    own_report = report is None
    if report is None:
        report = WordOperationReport(
            operation="word-convert:{0}".format(mode),
            source=str(source), target=str(target),
            budgets=budgets if budgets is not None else budgets_for_timeout(timeout_seconds),
        )
    elif budgets is not None:
        report.budgets = budgets

    handle = _WordHandle()
    box: list = []

    def _worker() -> None:
        try:
            box.append(_run_session(
                source, target, mode, handle, with_toc, page_range,
                report=report, progress_cb=progress_cb,
            ))
        finally:
            handle.end()

    def _abort_owned_word() -> None:
        if handle._owned_proven:
            handle.kill()

    if cancel_token is not None and hasattr(cancel_token, "register_abort_hook"):
        cancel_token.register_abort_hook(_abort_owned_word)

    started = time.monotonic()
    thread = threading.Thread(target=_worker, name="doc-tool-word-convert", daemon=True)
    thread.start()
    try:
        thread.join(max(1.0, float(timeout_seconds)))
    finally:
        if cancel_token is not None and hasattr(cancel_token, "unregister_abort_hook"):
            cancel_token.unregister_abort_hook(_abort_owned_word)
    elapsed = time.monotonic() - started

    if thread.is_alive():
        stage = handle.stage or STAGE_PROCESS
        report.set_ownership(handle.ownership(report))
        report.note_timeout(
            stage,
            "阶段「{0}」超过预算，已按停止预算终止本次专用进程".format(
                STAGE_LABELS.get(stage, stage)
            ),
        )
        stop = stop_and_cleanup(report, kill=handle.kill)
        thread.join(max(0.0, float(report.budgets.cleanup)))
        if thread.is_alive():
            report.note_residual(
                "转换线程在停止预算内仍在回收中（Word 已按归属证据处理）"
            )
            return _outcome(
                mode, source, target, False, REASON_TIMEOUT,
                "Word 进程未响应，已按归属清理，但转换线程仍在回收中",
                elapsed_seconds=elapsed,
            )
        detail = "Word「{0}」超过 {1:g} 秒，{2}".format(
            STAGE_LABELS.get(stage, stage), float(timeout_seconds), stop.summary_line(),
        )
        return _outcome(
            mode, source, target, False, REASON_TIMEOUT, detail,
            elapsed_seconds=elapsed,
        )
    handle.end()
    outcome = box[0] if box else _outcome(
        mode, source, target, False, REASON_CONVERT_FAILED, "Word 转换线程未返回结果"
    )
    outcome.elapsed_seconds = elapsed
    # 失败且未记录阶段时补一条真实事实，避免诊断出现“未知阶段”。
    if not outcome.ok and not report.stages:
        report.stage(
            STAGE_START if outcome.reason == REASON_WORD_UNAVAILABLE else STAGE_PROCESS,
            outcome.detail,
            outcome="failed",
        )
    return outcome


def is_doc_format(file_path: Union[str, Path]) -> bool:
    """判断文件是否为旧版 Word 97-2003 二进制格式 (.doc 或 OLE2 复合格式)。"""
    p = Path(file_path)
    if not p.is_file():
        return p.suffix.lower() == ".doc"
    try:
        with open(str(p), "rb") as f:
            h = f.read(8)
        if h.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return True
        if h.startswith(b"PK\x03\x04"):
            return False
    except Exception:
        pass
    return p.suffix.lower() == ".doc"


def ensure_docx_source(
    source_path: Union[str, Path],
    temp_dir: Optional[Union[str, Path]] = None,
) -> Tuple[Path, Optional[Path]]:
    """若源文件为 .doc（或复合二进制格式），调用 Word 自动转换为 .docx，返回 (docx_path, original_doc_path)。
    若已是标准 .docx，返回 (Path(source_path), None)。
    """
    src = Path(source_path)
    if not is_doc_format(src):
        return src, None

    from doc_tool.domain.errors import InvalidDocxError
    if not src.is_file():
        raise InvalidDocxError(
            "源文件不存在：{0}".format(src.name),
            suggested_action="请检查文件路径是否正确后重试。",
            details={"source": src.name},
        )

    from doc_tool.application.word_check import check_word_available
    from doc_tool.domain.errors import InvalidDocxError

    avail = check_word_available()
    if not avail.available:
        reasons = "；".join(avail.reasons) if avail.reasons else "未检测到可用的 Word.Application"
        raise InvalidDocxError(
            "检测到旧版 Word 97-2003 (.doc) 格式，自动转换为标准 .docx 需要本机具备 Microsoft Word（{0}）。".format(reasons),
            suggested_action="请在本机安装 Microsoft Word 或在办公软件中将文档另存为「Word 文档 (*.docx)」格式后重新导入。",
            details={"source": src.name, "reasons": avail.reasons},
        )

    if temp_dir is not None:
        out_dir = Path(temp_dir)
    else:
        import tempfile
        out_dir = Path(tempfile.gettempdir()) / "doc_tool_doc_converted"
    out_dir.mkdir(parents=True, exist_ok=True)
    import hashlib
    try:
        content_hash = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
        target_docx = out_dir / "{0}_{1}_converted.docx".format(src.stem, content_hash)
    except Exception:
        target_docx = out_dir / "{0}_converted.docx".format(src.stem)

    if not target_docx.exists():
        outcome = convert_document(src, target_docx, mode=MODE_IMPORT_TO_DOCX)
        if not outcome.ok:
            raise InvalidDocxError(
                "自动将 .doc 转换为 .docx 失败：{0}".format(outcome.detail or outcome.reason),
                suggested_action="文件可能已损坏或受密码保护，请使用 Microsoft Word 打开该文件并另存为「Word 文档 (*.docx)」格式后重新导入。",
                details={"source": src.name, "reason": outcome.reason, "detail": outcome.detail},
            )
    return target_docx, src
