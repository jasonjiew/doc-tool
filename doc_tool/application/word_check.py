# -*- coding: utf-8 -*-
"""Microsoft Word 可用性与交互式会话检查。

任务 7.1：在 GUI 合并前增加 Microsoft Word 可用性和交互式会话检查。

正式合并必须在本机交互式 Windows 会话中拥有可启动的 Microsoft Word；
缺失、不可启动或运行在非交互式会话（如系统服务、计划任务、CI runner）
时 MUST 阻断正式发布，并提示用户使用诊断构建。

检查策略（不打开文档，不修改用户已打开的 Word）：

1. ``check_pywin32``：``win32com.client`` 是否可导入。
2. ``check_interactive_session``：当前进程是否位于交互式 Windows 桌面会话。
3. ``check_word_dispatchable``：能否通过 ``DispatchEx("Word.Application")``
   启动一个专用 Word 进程并立即退出。该检查不复用、不关闭用户已有的 Word。
4. ``check_word_available``：组合上述检查，返回 ``WordAvailability`` 报告。

所有检查都不抛异常——失败被记录到 ``WordAvailability`` 报告中，便于界面
展示具体原因（pywin32 缺失 / 非交互式会话 / Word 启动失败）。
"""

from __future__ import annotations

import logging
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

logger = logging.getLogger("doc_tool.word_check")
_LAST_DISPATCH_DETAIL = threading.local()


def _set_dispatch_detail(kind: str, detail: str = "") -> None:
    """记录最近一次 COM 探测失败分类（按线程隔离）。"""
    _LAST_DISPATCH_DETAIL.kind = str(kind or "")
    _LAST_DISPATCH_DETAIL.detail = str(detail or "")


def _get_dispatch_detail() -> tuple:
    """读取最近一次 COM 探测失败分类 ``(kind, detail)``。"""
    return (
        str(getattr(_LAST_DISPATCH_DETAIL, "kind", "") or ""),
        str(getattr(_LAST_DISPATCH_DETAIL, "detail", "") or ""),
    )


@dataclass
class WordAvailability:
    """Word 可用性诊断报告。

    Attributes:
        available: 是否可用于正式合并（pywin32 + 交互式会话 + 可启动 Word）。
        pywin32_available: ``win32com.client`` 是否可导入。
        interactive_session: 当前是否为交互式 Windows 桌面会话。
        word_dispatchable: 能否启动专用 Word 进程并立即退出。
        version: Word 版本字符串（如 ``"16.0"``），不可用时为空。
        reasons: 不可用原因列表（面向用户，脱敏）。
    """

    available: bool = False
    pywin32_available: bool = False
    interactive_session: bool = False
    word_dispatchable: bool = False
    version: str = ""
    #: ``Word.Application`` 是否被 WPS 接管（不是 Microsoft Word）。
    wps_replacing_word: bool = False
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "available": self.available,
            "pywin32Available": self.pywin32_available,
            "interactiveSession": self.interactive_session,
            "wordDispatchable": self.word_dispatchable,
            "version": self.version,
            "wpsReplacingWord": self.wps_replacing_word,
            "reasons": list(self.reasons),
        }


#: Microsoft Word 的 COM 类标识。``Word.Application`` 的 CLSID 与它不一致时，
#: 说明该 ProgID 已被其它办公软件（典型是 WPS Office）接管——此时
#: ``DispatchEx("Word.Application")`` 启动的其实是 WPS，域刷新容易卡在不可见弹窗。
MS_WORD_CLSID = "{000209FF-0000-0000-C000-000000000046}"


def word_progid_clsid() -> Optional[str]:
    """读取 ``HKCR\\Word.Application\\CLSID``；读不到（未安装）返回 ``None``。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID") as key:
            value, _ = winreg.QueryValueEx(key, "")
        return str(value).strip()
    except Exception:  # noqa: BLE001 - 注册表不可读按未知处理
        return None


def is_wps_replacing_word(clsid: Optional[str] = None) -> bool:
    """``Word.Application`` 是否被 WPS 接管。

    ``clsid`` 为空时读注册表；读不到就当未知（False），不误报成 WPS。
    """
    value = (clsid if clsid is not None else word_progid_clsid()) or ""
    value = str(value).strip().upper()
    if not value:
        return False
    return value != MS_WORD_CLSID.upper()


def _parse_local_server_exe(command: Optional[str]) -> Optional[str]:
    """从注册表 ``LocalServer32`` 命令串中提取可执行文件路径。"""
    text = str(command or "").strip()
    if not text:
        return None
    quoted = re.match(r'^"([^"]+?\.exe)"(?:\s|$)', text, re.IGNORECASE)
    if quoted:
        return os.path.expandvars(quoted.group(1).strip())
    unquoted = re.match(r'^([^\r\n]+?\.exe)(?:\s|$)', text, re.IGNORECASE)
    if unquoted:
        return os.path.expandvars(unquoted.group(1).strip().strip('"'))
    return None


def word_local_server_path(clsid: Optional[str] = None) -> Optional[str]:
    """读取 Microsoft Word COM ``LocalServer32`` 指向的可执行文件路径。"""
    if os.name != "nt":
        return None
    target = str(clsid or MS_WORD_CLSID).strip()
    if not target:
        return None
    try:
        import winreg

        subkey = r"CLSID\{0}\LocalServer32".format(target)
        for access in (winreg.KEY_READ, winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, subkey, 0, access) as key:
                    value, _ = winreg.QueryValueEx(key, "")
                exe = _parse_local_server_exe(str(value or ""))
                if exe:
                    return exe
            except OSError:
                continue
        return None
    except Exception:  # noqa: BLE001 - 注册表不可读按未知处理
        return None


def is_ms_word_registered(
    clsid: Optional[str] = None,
    local_server: Optional[str] = None,
) -> bool:
    """检查 ``Word.Application`` 是否已准确注册为可执行的 Microsoft Word。"""
    actual_clsid = (clsid if clsid is not None else word_progid_clsid()) or ""
    if str(actual_clsid).strip().upper() != MS_WORD_CLSID.upper():
        return False
    exe = local_server if local_server is not None else word_local_server_path(MS_WORD_CLSID)
    if not exe:
        return False
    return os.path.isfile(str(exe))


def check_pywin32() -> bool:
    """检查 pywin32 / ``win32com.client`` 是否可导入。"""
    try:
        import win32com.client  # noqa: F401

        return True
    except ImportError:
        return False
    except Exception:
        # 任何意外异常都视为不可用，不抛出
        return False


def check_interactive_session() -> bool:
    """检查当前是否为交互式 Windows 桌面会话。

    非交互式会话包括：Windows 服务、计划任务、CI runner（在某些配置下）。
    在非 Windows 平台上始终返回 ``False``，因为 Word 不能在这些平台运行。
    """
    if os.name != "nt":
        return False

    # 1. sys.flags 检查：被服务/计划任务托管时常有特殊标志
    # （保守起见，仅作辅助判断，不阻断）

    # 2. 检查环境变量：服务/会话 0 中通常没有 USERPROFILE 或它指向 system
    user_profile = os.environ.get("USERPROFILE", "")
    if not user_profile:
        return False
    lower_profile = user_profile.lower().replace("\\", "/")
    # 服务账号的 profile 通常是 C:\\Windows\\system32\\config\\systemprofile
    # 或 C:\\Windows\\ServiceProfiles\\*
    if "windows/system32/config/systemprofile" in lower_profile:
        return False
    if "windows/serviceprofiles" in lower_profile:
        return False

    # 3. 检查 SESSIONNAME 环境变量（RDP/Console 会话有此变量，服务没有）
    session_name = os.environ.get("SESSIONNAME", "")
    # Services 和无会话进程通常 SESSIONNAME 为空或 "Services"
    if session_name and session_name.lower() == "services":
        return False

    # 4. 尝试调用 GetDesktopWindow / user32 是否可见（保守判断）
    try:
        import ctypes

        user32 = ctypes.windll.user32
        # GetDesktopWindow 在交互式会话中返回有效句柄
        desktop = user32.GetDesktopWindow()
        if not desktop:
            return False
        # 在会话 0 中，GetForegroundWindow 通常返回 0
        # （但用户当前未交互时也可能为 0，所以仅作辅助）
    except Exception:
        # 无法判断时保守返回 True，由 DispatchEx 检查兜底
        return True

    return True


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


def _extract_word_pid(word, pids_before: Optional[set] = None) -> Optional[int]:
    """精准获取 Word 进程的 PID。
    
    Word.Application 对象本身没有 .Hwnd 属性，直接访问会抛 AttributeError。
    这里通过启动前后进程快照差集以及 ActiveWindow.Hwnd 准确提取 PID。
    """
    if pids_before is not None:
        try:
            pids_after = _get_winword_pids()
            diff = pids_after - pids_before
            if diff:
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


def _has_visible_top_level_window(pid: int) -> Optional[bool]:
    """判断指定进程是否拥有可见顶层窗口；无法判断时返回 ``None``。"""
    try:
        import win32gui
        import win32process
    except Exception:  # noqa: BLE001 - 缺少 pywin32 按未知处理
        return None

    found: list = []

    def _visit(hwnd, _param):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _thread_id, owner = win32process.GetWindowThreadProcessId(hwnd)
            if int(owner) == int(pid):
                found.append(hwnd)
                return False
        except Exception:  # noqa: BLE001
            return True
        return True

    try:
        win32gui.EnumWindows(_visit, None)
    except Exception:  # noqa: BLE001
        return None
    return bool(found)


def _sweep_new_word_pids(baseline_pids: set, known_pid: Optional[int] = None) -> int:
    """清理本次探测新增的孤儿 Word 进程（绝不误杀用户手动打开的 Word）。"""
    killed: set = set()
    spared: set = set()
    for _round in range(5):
        new_pids = _get_winword_pids() - baseline_pids - killed - spared
        if not new_pids:
            if _round == 0:
                # 冷启动迟到进程可能晚于子进程被杀时出现，短等一轮确认。
                time.sleep(0.5)
                continue
            break
        for _pid in sorted(new_pids):
            if _pid != known_pid and _has_visible_top_level_window(_pid) is True:
                spared.add(_pid)
                continue
            _kill_process_tree(_pid)
            killed.add(_pid)
        time.sleep(0.5)
    return len(killed)


def _configure_probe_word(word) -> None:
    """把探针启动的 Word 实例设为静默无事件模式，减少退出阻塞。"""
    word.Visible = False
    word.DisplayAlerts = 0
    for attr, val in (
        ("ScreenUpdating", False),
        ("EnableEvents", False),
        ("AutomationSecurity", 3),
    ):
        try:
            setattr(word, attr, val)
        except Exception:
            pass


def _run_dispatch_probe(
    on_pid: Optional[Callable[[int], None]] = None,
    on_ready: Optional[Callable[[str], None]] = None,
) -> tuple:
    """执行一次 Word ``DispatchEx`` 探测并尽量安静退出。

    Returns:
        ``(success, ready, version, error)`` 四元组。``ready`` 在成功拿到
        ``Word.Application`` 并读取版本后立即置为 ``True``，防止 ``Quit()``
        被外部加载项或文档恢复卡住时误判为未安装 Word。
    """
    word = None
    word_pid = None
    ready = False
    version = ""
    com_initialized = False
    try:
        try:
            import pythoncom

            pythoncom.CoInitialize()
            com_initialized = True
        except Exception:
            pass
        import win32com.client

        pids_before = _get_winword_pids()
        word = win32com.client.DispatchEx("Word.Application")
        word_pid = _extract_word_pid(word, pids_before)
        if word_pid and on_pid is not None:
            on_pid(int(word_pid))

        _configure_probe_word(word)
        try:
            version = str(word.Version)
        except Exception:
            version = ""
        ready = True
        if on_ready is not None:
            on_ready(version)

        try:
            word.NormalTemplate.Saved = True
        except Exception:
            pass
        word.Quit(SaveChanges=False)
        word = None
        return True, True, version, ""
    except Exception as exc:  # noqa: BLE001 - 探测异常按失败返回，由上层诊断
        detail = "{0}: {1}".format(type(exc).__name__, str(exc)[:200])
        return False, ready, version, detail
    finally:
        if word is not None:
            try:
                word.NormalTemplate.Saved = True
            except Exception:
                pass
            try:
                word.Quit(SaveChanges=False)
            except Exception:
                _kill_process_tree(word_pid)
        if com_initialized:
            try:
                import pythoncom

                pythoncom.CoUninitialize()
            except Exception:
                pass


def _dispatch_check_worker(result_queue) -> None:
    """子进程内执行 Word DispatchEx，确保父进程可以施加真实超时。"""

    def _on_pid(pid: int) -> None:
        result_queue.put(("pid", pid))

    def _on_ready(version: str) -> None:
        # 拿到版本即报告就绪，后续 Quit 卡住不误判为未安装 Word。
        result_queue.put(("ready", True, version))

    success, _ready, version, detail = _run_dispatch_probe(
        on_pid=_on_pid,
        on_ready=_on_ready,
    )
    if success:
        result_queue.put(("result", True, version))
    else:
        result_queue.put(("result", False, version, detail))


def _dispatch_check_threaded(timeout_seconds: float = 10.0) -> tuple:
    """在工作线程内执行 Word DispatchEx 探针。

    用于 PyInstaller 冻结环境（排除了 multiprocessing 避免触发安全软件拦截）
    或系统限制 spawn 子进程时的轻量物理探针，同样施加真实超时并负责清理。
    """
    _set_dispatch_detail("", "")
    baseline_pids = _get_winword_pids()
    res = {"success": False, "ready": False, "version": "", "error": ""}
    holder = {"pid": None}

    def _on_pid(pid: int) -> None:
        holder["pid"] = pid

    def _on_ready(version: str) -> None:
        res["ready"] = True
        res["version"] = str(version)

    def _worker() -> None:
        success, ready, version, detail = _run_dispatch_probe(
            on_pid=_on_pid,
            on_ready=_on_ready,
        )
        res["success"] = bool(success)
        if ready:
            res["ready"] = True
        if version:
            res["version"] = str(version)
        if detail:
            res["error"] = str(detail)

    thread = threading.Thread(
        target=_worker, name="doc-tool-word-check-thread", daemon=True
    )
    thread.start()
    thread.join(timeout_seconds)

    if thread.is_alive():
        _kill_process_tree(holder.get("pid"))
        thread.join(2.0)
        _sweep_new_word_pids(baseline_pids, known_pid=holder.get("pid"))
        if res["ready"]:
            logger.warning(
                "Word COM 线程探针已就绪但退出超时（version=%s）",
                res["version"],
            )
            return True, str(res["version"])
        _set_dispatch_detail(
            "timeout",
            "Word COM 探测超过 {0:.0f} 秒未响应".format(timeout_seconds),
        )
        logger.warning("Word COM 线程探针超时（timeout=%.1fs）", timeout_seconds)
        return False, ""

    _sweep_new_word_pids(baseline_pids, known_pid=holder.get("pid"))
    if res["success"]:
        return True, str(res["version"])
    if res["ready"]:
        logger.warning(
            "Word COM 线程探针已就绪但退出异常（version=%s, detail=%s）",
            res["version"],
            res["error"],
        )
        return True, str(res["version"])
    if res["error"]:
        _set_dispatch_detail("com_error", res["error"])
        logger.warning("Word COM 线程探针失败: %s", res["error"])
    return False, ""


def _parse_worker_messages(
    messages: list,
    *,
    word_pid: Optional[int] = None,
    ready_version: Optional[str] = None,
    final_result: Optional[tuple] = None,
) -> tuple:
    for message in messages:
        if not message:
            continue
        kind = message[0]
        if kind == "pid" and len(message) > 1 and message[1]:
            word_pid = int(message[1])
        elif kind == "ready":
            ready_version = str(message[2]) if len(message) > 2 else ""
        elif kind == "result":
            ok = bool(message[1]) if len(message) > 1 else False
            ver = str(message[2]) if len(message) > 2 else ""
            err = str(message[3]) if len(message) > 3 else ""
            final_result = (ok, ver, err)
    return word_pid, ready_version, final_result


def check_word_dispatchable(timeout_seconds: float = 10.0) -> tuple:
    """尝试启动专用 Word 进程并立即退出。

    Returns:
        (success: bool, version: str)：成功启动并退出时返回 (True, 版本字符串)；
        失败时返回 (False, "")。
    """
    _set_dispatch_detail("", "")
    if not check_pywin32():
        return False, ""

    timeout_seconds = max(0.1, float(timeout_seconds))
    try:
        import multiprocessing

        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue()
        process = context.Process(
            target=_dispatch_check_worker,
            args=(result_queue,),
            name="doc-tool-word-check",
        )
        process.daemon = True
    except (ImportError, OSError, ValueError):
        # 冻结环境下（如 PyInstaller 排除了 multiprocessing 规避安全软件拦截）
        # 或 spawn 句柄受限：自动降级为线程级物理 DispatchEx 探针
        return _dispatch_check_threaded(timeout_seconds)

    # 超时强杀时子进程来不及 Quit：先记录基线，事后清理**新增**的 Word 进程，
    # 否则每次探测超时都会在系统里留下一个孤儿 WINWORD。
    baseline_pids = _get_winword_pids()
    word_pid = None
    ready_version = None
    final_result = None

    def _drain_queue(initial_wait: float) -> list:
        drained = []
        wait = initial_wait
        while True:
            try:
                drained.append(result_queue.get(timeout=wait))
                wait = 0.01
            except (queue.Empty, EOFError):
                # 子进程被强杀/崩溃导致管道关闭时 get 抛 EOFError，与超时同等
                # 视为"无更多消息"，不能让异常穿透 check_word_available 破坏
                # run_pipeline 的不抛异常契约。
                break
        return drained

    try:
        process.start()
        process.join(timeout_seconds)
        # multiprocessing.Queue may still be flushing just after the child
        # exits.  Keep the wait bounded, but do not let get_nowait() turn that
        # small race into a false negative.
        messages = _drain_queue(0.05 if process.is_alive() else 0.2)
        word_pid, ready_version, final_result = _parse_worker_messages(
            messages,
            word_pid=word_pid,
            ready_version=ready_version,
            final_result=final_result,
        )

        if process.is_alive():
            # 超时：子进程来不及 Quit，按本次专用进程归属强杀（含其 Word 子进程）。
            _kill_process_tree(word_pid)
            _kill_process_tree(process.pid)
            process.join(2)
            extra = _drain_queue(0.05)
            if extra:
                word_pid, ready_version, final_result = _parse_worker_messages(
                    extra,
                    word_pid=word_pid,
                    ready_version=ready_version,
                    final_result=final_result,
                )
            _sweep_new_word_pids(baseline_pids, known_pid=word_pid)
            if final_result is not None and final_result[0]:
                return True, str(final_result[1] or ready_version or "")
            if ready_version is not None:
                logger.warning(
                    "Word COM 子进程探针已就绪但退出超时（pid=%s, version=%s）",
                    word_pid,
                    ready_version,
                )
                return True, str(ready_version)
            _set_dispatch_detail(
                "timeout",
                "Word COM 探测超过 {0:.0f} 秒未响应".format(timeout_seconds),
            )
            logger.warning(
                "Word COM 子进程探针超时（timeout=%.1fs, pid=%s）",
                timeout_seconds,
                word_pid,
            )
            return False, ""

        exitcode = getattr(process, "exitcode", 0)
        if not messages and exitcode not in (0, None):
            # spawn 启动本身失败（如 <stdin> 或受限环境）时自动回退线程探针。
            _sweep_new_word_pids(baseline_pids, known_pid=word_pid)
            logger.warning(
                "Word COM 探测子进程异常退出（exitcode=%s），回退到线程探针",
                exitcode,
            )
            return _dispatch_check_threaded(timeout_seconds)

        # worker 的 Quit 是异步的：成功路径同样可能短暂残留本次探测的 Word 进程，
        # 因此无论成败都只清扫「本次探测新增」的进程（baseline 内的用户 Word 绝不动）。
        _sweep_new_word_pids(baseline_pids, known_pid=word_pid)
        if final_result is not None:
            success_now, ver_now, err_detail = final_result
            if success_now:
                return True, str(ver_now)
            if ready_version is not None:
                logger.warning(
                    "Word COM 子进程探针已就绪但退出异常（version=%s, detail=%s）",
                    ready_version,
                    err_detail,
                )
                return True, str(ready_version)
            if err_detail:
                _set_dispatch_detail("com_error", err_detail)
                logger.warning("Word COM 子进程探针失败: %s", err_detail)
            return False, ""
        if ready_version is not None:
            logger.warning(
                "Word COM 子进程探针已就绪但未收到退出确认（version=%s）",
                ready_version,
            )
            return True, str(ready_version)
        _set_dispatch_detail(
            "worker_crash",
            "探测子进程未返回结果（exitcode={0}）".format(exitcode),
        )
        logger.warning("Word COM 探测子进程未返回结果（exitcode=%s）", exitcode)
        return False, ""
    except (OSError, RuntimeError):
        if process.is_alive():
            _kill_process_tree(process.pid)
        # 如果子进程启动异常（例如在受限环境中拒绝 fork/spawn），回退到线程探针
        return _dispatch_check_threaded(timeout_seconds)
    finally:
        result_queue.close()


def _format_dispatch_failure_reason(
    detail_kind: str,
    detail_msg: str,
    clsid: Optional[str],
    timeout_seconds: float,
) -> str:
    is_ms_clsid = bool(clsid) and str(clsid).strip().upper() == MS_WORD_CLSID.upper()
    if detail_kind == "timeout" and is_ms_clsid:
        return (
            "Word COM 启动探测超时（{0:.0f} 秒内未响应，可能受冷启动、安全/加密插件或"
            " Word 文档恢复影响）；建议重试导出，或手动打开一次 Word 清理恢复面板。".format(
                timeout_seconds
            )
        )
    if detail_kind == "com_error" and detail_msg:
        return "Word COM 启动失败（{0}），请确认 Microsoft Word 可正常启动。".format(
            detail_msg
        )
    if detail_kind == "timeout":
        return (
            "Word COM 启动探测超时（{0:.0f} 秒内未响应），"
            "请确认 Microsoft Word 已正确安装且未弹窗阻塞。".format(timeout_seconds)
        )
    return "Word COM 启动失败，请确认 Microsoft Word 已正确安装。"


def check_word_available(
    dispatch_check: bool = True,
    dispatch_timeout_seconds: float = 10.0,
) -> WordAvailability:
    if os.environ.get("DOC_TOOL_SKIP_WORD_PROBE") == "1":
        report = WordAvailability()
        report.reasons.append("CI 或测试环境显式跳过 Word COM 探测")
        return report
    """组合检查 Microsoft Word 是否可用于正式合并。

    Args:
        dispatch_check: 是否实际启动一次 Word 进程验证（默认 True）。
            诊断对话框可在用户已确认 Word 启动较慢时设为 False 仅做静态检查。
        dispatch_timeout_seconds: DispatchEx 检查的最大等待秒数。

    Returns:
        ``WordAvailability`` 报告。``available`` 为 True 当且仅当
        pywin32 可用、当前为交互式会话、Word 可启动。
    """
    report = WordAvailability()
    reasons: List[str] = []

    report.pywin32_available = check_pywin32()
    if not report.pywin32_available:
        reasons.append("未安装 pywin32（Python Windows COM 支持）。")

    report.interactive_session = check_interactive_session()
    if not report.interactive_session:
        reasons.append("当前不是交互式 Windows 桌面会话（可能在服务或计划任务中运行）。")

    report.wps_replacing_word = is_wps_replacing_word()
    if report.wps_replacing_word:
        # 只提示不阻断：WPS 也能打开/另存，但域刷新不可靠，必须让用户知道。
        reasons.append(
            "当前 Word.Application 由 WPS Office 接管（注册表 CLSID 不是 Microsoft Word），"
            "字段刷新可能卡在不可见弹窗；建议取消「Word 字段刷新」或改用 Microsoft Word。"
        )

    if dispatch_check and report.pywin32_available and report.interactive_session:
        # 给一个总超时保护：DispatchEx 在某些机器上首次启动可能慢
        deadline = time.monotonic() + dispatch_timeout_seconds
        success = False
        version = ""
        attempts = 0
        last_kind = ""
        last_detail = ""
        while time.monotonic() < deadline and attempts < 2:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # 冷启动时首次 Word COM Dispatch 实测可能耗时 5～50+ 秒
            # （analysis/v40/probe_word2.py）：短预算下首次尝试独占全部预算；
            # 若总预算充足（> 50s），首次封顶 45s 以便偶发超时后仍可立刻重试。
            budget = (
                min(remaining, 45.0)
                if (attempts == 0 and remaining > 50.0)
                else remaining
            )
            attempts += 1
            success, version = check_word_dispatchable(
                timeout_seconds=max(1.0, budget)
            )
            if success:
                _set_dispatch_detail("", "")
                break
            k, d = _get_dispatch_detail()
            if k:
                last_kind, last_detail = k, d
            if attempts >= 2 or time.monotonic() >= deadline:
                break
            # 首次失败不立即返回，给一次重试机会（COM 启动竞争）
            time.sleep(0.2)
        report.version = version
        report.word_dispatchable = bool(success)
        if not success:
            detail_kind, detail_msg = _get_dispatch_detail()
            if not detail_kind and last_kind:
                detail_kind, detail_msg = last_kind, last_detail
            clsid = word_progid_clsid()
            logger.warning(
                "Word 可用性探测失败: kind=%s clsid=%s timeout=%.1fs detail=%s",
                detail_kind or "unknown",
                clsid or "",
                dispatch_timeout_seconds,
                detail_msg,
            )
            reasons.append(
                _format_dispatch_failure_reason(
                    detail_kind, detail_msg, clsid, dispatch_timeout_seconds
                )
            )
    else:
        # 静态检查模式或前置条件不满足：不实际启动 Word
        report.word_dispatchable = False

    report.available = (
        report.pywin32_available
        and report.interactive_session
        and (not dispatch_check or report.word_dispatchable)
    )
    report.reasons = reasons
    return report


def _kill_process_tree(pid: Optional[int]) -> None:
    """仅清理本应用启动的 Word 进程树，绝不影响用户已打开的 Word。"""
    if not pid:
        return
    try:
        import subprocess

        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except Exception:
        # 清理失败不抛出，避免遮蔽原始错误
        pass
