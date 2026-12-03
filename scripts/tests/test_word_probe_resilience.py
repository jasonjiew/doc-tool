# -*- coding: utf-8 -*-
"""Word COM 探测韧性、注册表校验与待刷新诊断文案回归测试。"""

from __future__ import annotations

import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "scripts" / "tests")):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)


class _FakeQueue:
    """模拟 multiprocessing.Queue，顺序弹出预设消息并在空时抛 queue.Empty。"""

    def __init__(self, items):
        self._items = list(items)
        self.closed = False

    def get(self, timeout=None):
        if self._items:
            return self._items.pop(0)
        raise queue.Empty()

    def close(self):
        self.closed = True


class _FakeProcess:
    """模拟 spawn 子进程，支持“存活超时”和“崩溃退出”两种路径。"""

    def __init__(self, *, alive_after_join=False, exitcode=0, pid=43210):
        self._alive_after_join = alive_after_join
        self._alive = False
        self.exitcode = exitcode
        self.pid = pid
        self.join_timeouts = []

    def start(self):
        self._alive = True

    def join(self, timeout=None):
        self.join_timeouts.append(timeout)
        if timeout == 2:
            self._alive = False
        else:
            self._alive = self._alive_after_join

    def is_alive(self):
        return self._alive


class RegistryAndReadinessTests(unittest.TestCase):
    def test_parse_local_server_exe_variants(self):
        from doc_tool.application.word_check import _parse_local_server_exe

        self.assertEqual(
            _parse_local_server_exe(
                r"C:\Program Files\Microsoft Office\Root\Office16\WINWORD.EXE /Automation"
            ),
            r"C:\Program Files\Microsoft Office\Root\Office16\WINWORD.EXE",
        )
        self.assertEqual(
            _parse_local_server_exe(
                r'"C:\Program Files (x86)\Microsoft Office\Office15\WINWORD.EXE" /n'
            ),
            r"C:\Program Files (x86)\Microsoft Office\Office15\WINWORD.EXE",
        )
        self.assertEqual(
            _parse_local_server_exe(r"D:\Office\WINWORD.EXE"),
            r"D:\Office\WINWORD.EXE",
        )
        self.assertIsNone(_parse_local_server_exe(""))
        self.assertIsNone(_parse_local_server_exe(None))

    def test_is_ms_word_registered_checks_clsid_and_binary(self):
        from doc_tool.application.word_check import MS_WORD_CLSID, is_ms_word_registered

        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as tmp:
            exe_path = tmp.name
        try:
            self.assertTrue(
                is_ms_word_registered(clsid=MS_WORD_CLSID.lower(), local_server=exe_path)
            )
            self.assertFalse(
                is_ms_word_registered(clsid=MS_WORD_CLSID, local_server=exe_path + ".missing")
            )
            self.assertFalse(
                is_ms_word_registered(
                    clsid="{DB6D5A2B-1111-2222-3333-444455556666}",
                    local_server=exe_path,
                )
            )
            self.assertFalse(is_ms_word_registered(clsid="", local_server=exe_path))
            self.assertFalse(
                is_ms_word_registered(clsid=MS_WORD_CLSID, local_server="")
            )
        finally:
            try:
                os.unlink(exe_path)
            except OSError:
                pass

    def test_readiness_skips_dispatch_when_ms_word_registered(self):
        from doc_tool.application import project_export, word_check

        ok_report = SimpleNamespace(available=True, reasons=[])
        with patch.object(word_check, "is_wps_replacing_word", return_value=False), patch.object(
            word_check, "is_ms_word_registered", return_value=True
        ), patch.object(
            word_check, "check_word_available", return_value=ok_report
        ) as mock_probe:
            available, reason = project_export._word_refresh_readiness()

        self.assertTrue(available)
        self.assertEqual(reason, "")
        mock_probe.assert_called_once_with(
            dispatch_check=False,
            dispatch_timeout_seconds=project_export.CORE_WORD_PROBE_SECONDS,
        )

    def test_readiness_runs_60s_dispatch_when_not_registered(self):
        from doc_tool.application import project_export, word_check

        self.assertEqual(project_export.CORE_WORD_PROBE_SECONDS, 60.0)
        fail_report = SimpleNamespace(
            available=False, reasons=["Word COM 启动探测超时（60 秒内未响应）"]
        )
        with patch.object(word_check, "is_wps_replacing_word", return_value=False), patch.object(
            word_check, "is_ms_word_registered", return_value=False
        ), patch.object(
            word_check, "check_word_available", return_value=fail_report
        ) as mock_probe:
            available, reason = project_export._word_refresh_readiness()

        self.assertFalse(available)
        self.assertIn("60", reason)
        mock_probe.assert_called_once_with(
            dispatch_check=True,
            dispatch_timeout_seconds=60.0,
        )

    def test_readiness_short_circuits_wps_hijack(self):
        from doc_tool.application import project_export, word_check

        with patch.object(word_check, "is_wps_replacing_word", return_value=True), patch.object(
            word_check, "is_ms_word_registered"
        ) as mock_reg, patch.object(word_check, "check_word_available") as mock_probe:
            available, reason = project_export._word_refresh_readiness()

        self.assertFalse(available)
        self.assertIn("WPS", reason)
        mock_reg.assert_not_called()
        mock_probe.assert_not_called()


class DispatchProbeBehaviorTests(unittest.TestCase):
    def tearDown(self):
        from doc_tool.application import word_check

        word_check._set_dispatch_detail("", "")

    def test_dispatch_ready_before_quit_timeout_succeeds_and_cleans_up(self):
        from doc_tool.application import word_check

        fake_queue = _FakeQueue([("pid", 9876), ("ready", True, "16.0")])
        fake_proc = _FakeProcess(alive_after_join=True, pid=43210)
        fake_ctx = SimpleNamespace(
            Queue=lambda: fake_queue,
            Process=lambda **_kwargs: fake_proc,
        )

        with patch.object(word_check, "check_pywin32", return_value=True), patch(
            "multiprocessing.get_context", return_value=fake_ctx
        ), patch.object(word_check, "_get_winword_pids", return_value=set()), patch.object(
            word_check, "_kill_process_tree"
        ) as mock_kill, patch.object(
            word_check, "_sweep_new_word_pids", return_value=0
        ) as mock_sweep:
            ok, version = word_check.check_word_dispatchable(timeout_seconds=5.0)

        self.assertTrue(ok)
        self.assertEqual(version, "16.0")
        self.assertTrue(fake_queue.closed)
        mock_kill.assert_any_call(9876)
        mock_kill.assert_any_call(43210)
        mock_sweep.assert_called_once_with(set(), known_pid=9876)

    def test_worker_early_crash_falls_back_to_threaded_probe(self):
        from doc_tool.application import word_check

        fake_queue = _FakeQueue([])
        fake_proc = _FakeProcess(alive_after_join=False, exitcode=1, pid=43211)
        fake_ctx = SimpleNamespace(
            Queue=lambda: fake_queue,
            Process=lambda **_kwargs: fake_proc,
        )

        with patch.object(word_check, "check_pywin32", return_value=True), patch(
            "multiprocessing.get_context", return_value=fake_ctx
        ), patch.object(word_check, "_get_winword_pids", return_value=set()), patch.object(
            word_check, "_sweep_new_word_pids", return_value=0
        ), patch.object(
            word_check, "_dispatch_check_threaded", return_value=(True, "16.0")
        ) as mock_threaded:
            ok, version = word_check.check_word_dispatchable(timeout_seconds=5.0)

        self.assertTrue(ok)
        self.assertEqual(version, "16.0")
        mock_threaded.assert_called_once_with(5.0)

    def test_true_timeout_without_ready_sets_timeout_detail(self):
        from doc_tool.application import word_check

        fake_queue = _FakeQueue([("pid", 9877)])
        fake_proc = _FakeProcess(alive_after_join=True, pid=43212)
        fake_ctx = SimpleNamespace(
            Queue=lambda: fake_queue,
            Process=lambda **_kwargs: fake_proc,
        )

        with patch.object(word_check, "check_pywin32", return_value=True), patch(
            "multiprocessing.get_context", return_value=fake_ctx
        ), patch.object(word_check, "_get_winword_pids", return_value=set()), patch.object(
            word_check, "_kill_process_tree"
        ) as mock_kill, patch.object(
            word_check, "_sweep_new_word_pids", return_value=1
        ):
            ok, version = word_check.check_word_dispatchable(timeout_seconds=30.0)

        self.assertFalse(ok)
        self.assertEqual(version, "")
        kind, detail = word_check._get_dispatch_detail()
        self.assertEqual(kind, "timeout")
        self.assertIn("30", detail)
        mock_kill.assert_any_call(9877)
        mock_kill.assert_any_call(43212)

    def test_sweep_kills_orphan_automation_pid_but_spares_user_visible_word(self):
        from doc_tool.application import word_check

        # baseline={100}; 探测已知启动 PID=200，期间用户自己打开了可见窗口 PID=300
        pid_snapshots = [{100, 200, 300}, {100, 300}]
        with patch.object(
            word_check, "_get_winword_pids", side_effect=pid_snapshots
        ), patch.object(
            word_check,
            "_has_visible_top_level_window",
            side_effect=lambda pid: pid == 300,
        ), patch.object(word_check, "_kill_process_tree") as mock_kill, patch(
            "time.sleep", return_value=None
        ):
            killed = word_check._sweep_new_word_pids({100}, known_pid=200)

        self.assertEqual(killed, 1)
        mock_kill.assert_called_once_with(200)


class FailureDiagnosisAndBudgetTests(unittest.TestCase):
    def tearDown(self):
        from doc_tool.application import word_check

        word_check._set_dispatch_detail("", "")

    def _clean_env(self):
        env = dict(os.environ)
        env.pop("DOC_TOOL_SKIP_WORD_PROBE", None)
        return env

    def test_timeout_with_ms_word_clsid_reports_timeout_not_missing_install(self):
        from doc_tool.application import word_check

        def fake_dispatch(timeout_seconds=10.0):
            word_check._set_dispatch_detail("timeout", "Word COM 探测超过 60 秒未响应")
            return False, ""

        with patch.dict(os.environ, self._clean_env(), clear=True), patch.object(
            word_check, "check_pywin32", return_value=True
        ), patch.object(
            word_check, "check_interactive_session", return_value=True
        ), patch.object(
            word_check, "word_progid_clsid", return_value=word_check.MS_WORD_CLSID
        ), patch.object(
            word_check, "check_word_dispatchable", side_effect=fake_dispatch
        ), patch("doc_tool.application.word_check.time.sleep", return_value=None):
            report = word_check.check_word_available(
                dispatch_check=True, dispatch_timeout_seconds=60.0
            )

        self.assertFalse(report.available)
        joined = "\n".join(report.reasons)
        self.assertIn("启动探测超时", joined)
        self.assertIn("文档恢复", joined)
        self.assertNotIn("请确认 Microsoft Word 已正确安装", joined)

    def test_com_error_detail_is_exposed_in_reasons(self):
        from doc_tool.application import word_check

        def fake_dispatch(timeout_seconds=10.0):
            word_check._set_dispatch_detail(
                "com_error", "com_error: (-2147221005, '无效的类字符串')"
            )
            return False, ""

        with patch.dict(os.environ, self._clean_env(), clear=True), patch.object(
            word_check, "check_pywin32", return_value=True
        ), patch.object(
            word_check, "check_interactive_session", return_value=True
        ), patch.object(
            word_check, "word_progid_clsid", return_value=None
        ), patch.object(
            word_check, "check_word_dispatchable", side_effect=fake_dispatch
        ), patch("doc_tool.application.word_check.time.sleep", return_value=None):
            report = word_check.check_word_available(
                dispatch_check=True, dispatch_timeout_seconds=10.0
            )

        self.assertFalse(report.available)
        joined = "\n".join(report.reasons)
        self.assertIn("-2147221005", joined)
        self.assertIn("Word COM 启动失败", joined)

    def test_60s_total_budget_caps_first_attempt_at_45s_and_retries(self):
        from doc_tool.application import word_check

        budgets = []
        now = {"t": 100.0}

        def fake_monotonic():
            return now["t"]

        def fake_dispatch(timeout_seconds=10.0):
            budgets.append(timeout_seconds)
            if len(budgets) == 1:
                now["t"] += 45.0
                word_check._set_dispatch_detail("timeout", "超时")
                return False, ""
            return True, "16.0"

        with patch.dict(os.environ, self._clean_env(), clear=True), patch.object(
            word_check, "check_pywin32", return_value=True
        ), patch.object(
            word_check, "check_interactive_session", return_value=True
        ), patch.object(
            word_check, "word_progid_clsid", return_value=word_check.MS_WORD_CLSID
        ), patch.object(
            word_check, "check_word_dispatchable", side_effect=fake_dispatch
        ), patch("doc_tool.application.word_check.time.monotonic", side_effect=fake_monotonic), patch(
            "doc_tool.application.word_check.time.sleep", return_value=None
        ):
            report = word_check.check_word_available(
                dispatch_check=True, dispatch_timeout_seconds=60.0
            )

        self.assertTrue(report.available)
        self.assertEqual(report.version, "16.0")
        self.assertEqual(len(budgets), 2)
        self.assertLessEqual(budgets[0], 45.0)
        self.assertAlmostEqual(budgets[0], 45.0, places=3)
        self.assertGreater(budgets[1], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
