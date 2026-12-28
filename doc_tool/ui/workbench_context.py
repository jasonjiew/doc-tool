# -*- coding: utf-8 -*-
"""应用级工作台上下文：跨文档内存会话注册表（SessionRegistry）与后台任务中心（TaskHub）。

职责：
- SessionRegistry：同窗热切换文档时暂存当前文档的页签、未保存内存草稿、光标、
  滚动位置、分支归属与选中轮次，不强写正式磁盘文件；切回时秒级恢复。
- TaskHub：按发起项目根（project_root）托管后台导出任务，切换文档不中断运行，
  进度与完成事件始终归属发起项目，不串账到其他文档。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from time import monotonic
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from doc_tool.ui.export_rounds import RoundStore
from doc_tool.ui.task_bridge import TaskRunner, TaskSpec


def normalize_project_key(path: Any) -> str:
    """将项目/工作树路径归一化为大小写不敏感键。"""
    if not path:
        return ""
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        resolved = Path(str(path))
    return os.path.normcase(str(resolved))


@dataclass
class ArchivedDocumentSession:
    """同窗切换后保存在内存中的文档编辑现场。"""

    project_root: str
    summary: Any = None
    git_worktree_root: Optional[Path] = None
    branch_name: str = ""
    open_tabs: List[str] = field(default_factory=list)
    current_file: Optional[str] = None
    cursor_positions: Dict[str, int] = field(default_factory=dict)
    scroll_positions: Dict[str, int] = field(default_factory=dict)
    preview_enabled: Dict[str, bool] = field(default_factory=dict)
    dirty_buffers: Dict[str, str] = field(default_factory=dict)
    disk_baselines: Dict[str, Optional[str]] = field(default_factory=dict)
    selected_round_id: str = ""
    view_mode: str = "write"
    font_step: float = 1.0
    needs_branch_sync: bool = False
    branch_synced_to: str = ""
    reading_positions: Dict[str, int] = field(default_factory=dict)

    @property
    def has_dirty(self) -> bool:
        return bool(self.dirty_buffers)


class SessionRegistry:
    """应用级内存文档会话注册表（按解析后的项目根索引）。"""

    def __init__(self) -> None:
        self._sessions: Dict[str, ArchivedDocumentSession] = {}

    def park(self, session: ArchivedDocumentSession) -> None:
        key = normalize_project_key(session.project_root)
        if not key:
            return
        self._sessions[key] = session

    def take(self, project_root: Any) -> Optional[ArchivedDocumentSession]:
        key = normalize_project_key(project_root)
        if not key:
            return None
        return self._sessions.pop(key, None)

    def get(self, project_root: Any) -> Optional[ArchivedDocumentSession]:
        key = normalize_project_key(project_root)
        if not key:
            return None
        return self._sessions.get(key)

    def remove(self, project_root: Any) -> None:
        key = normalize_project_key(project_root)
        if key:
            self._sessions.pop(key, None)

    def all_sessions(self) -> List[ArchivedDocumentSession]:
        return list(self._sessions.values())

    def sessions_for_worktree(self, worktree_root: Any) -> List[ArchivedDocumentSession]:
        target = normalize_project_key(worktree_root)
        if not target:
            return []
        result = []
        for session in self._sessions.values():
            if session.git_worktree_root is not None and normalize_project_key(session.git_worktree_root) == target:
                result.append(session)
        return result

    def mark_worktree_branch_changed(self, worktree_root: Any, new_branch: str) -> List[ArchivedDocumentSession]:
        affected = self.sessions_for_worktree(worktree_root)
        for session in affected:
            session.needs_branch_sync = True
            session.branch_synced_to = str(new_branch or "")
        return affected

    def clear_worktree_drafts(self, worktree_root: Any) -> None:
        for session in self.sessions_for_worktree(worktree_root):
            session.dirty_buffers.clear()

    def dirty_sessions(self) -> List[ArchivedDocumentSession]:
        return [s for s in self._sessions.values() if s.has_dirty]

    def clear(self) -> None:
        self._sessions.clear()


@dataclass
class ProjectExportJob:
    """单个文档项目正在运行的后台导出任务。"""

    project_key: str
    project_root: str
    git_worktree_root: Optional[Path]
    spec: TaskSpec
    runner: TaskRunner
    progress_queue: SimpleQueue
    stage_queue: SimpleQueue
    started_at: float = field(default_factory=monotonic)
    stage_events: List[tuple] = field(default_factory=list)
    latest_report: Any = None
    finished: bool = False
    terminal_result: Any = None
    staging_dirs: List[Path] = field(default_factory=list)


class TaskHub(QObject):
    """应用级后台导出任务中心：按项目根解耦后台运行与 UI 呈现。"""

    job_progress = Signal(str, object)         # project_key, ExportReport snapshot
    job_stage = Signal(str, str, str, str)     # project_key, stage, status, detail
    job_finished = Signal(str, object)         # project_key, ExportReport | BaseException | None

    def __init__(self, rounds: Optional[RoundStore] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._rounds = rounds
        self._jobs: Dict[str, ProjectExportJob] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._poll_all)

    def start_export(
        self,
        *,
        project_root: str,
        git_worktree_root: Optional[Path],
        spec: TaskSpec,
        progress_queue: SimpleQueue,
        stage_queue: SimpleQueue,
        staging_dirs: Optional[List[Path]] = None,
    ) -> ProjectExportJob:
        key = normalize_project_key(project_root)
        runner = TaskRunner()
        job = ProjectExportJob(
            project_key=key,
            project_root=str(project_root),
            git_worktree_root=git_worktree_root,
            spec=spec,
            runner=runner,
            progress_queue=progress_queue,
            stage_queue=stage_queue,
            staging_dirs=list(staging_dirs or []),
        )
        self._jobs[key] = job

        def _on_done(result: Any) -> None:
            self._drain_job(job)
            job.finished = True
            job.terminal_result = result
            # 仅移除本任务；同项目若已启动新任务，不得误删新任务。
            if self._jobs.get(key) is job:
                self._jobs.pop(key, None)
            self._cleanup_staging(job)
            if self._rounds is not None and result is not None and not isinstance(result, BaseException):
                try:
                    from doc_tool.ui.export_rounds import round_view_from_report
                    if hasattr(result, "roundId"):
                        self._rounds.record(round_view_from_report(result))
                except Exception:
                    pass
            self.job_finished.emit(key, result)
            if not self._jobs and self._timer.isActive():
                self._timer.stop()

        runner.start(spec, on_done=_on_done)
        if not self._timer.isActive():
            self._timer.start()
        return job

    def active_job(self, project_root: Any) -> Optional[ProjectExportJob]:
        key = normalize_project_key(project_root)
        job = self._jobs.get(key)
        if job is not None and not job.finished and job.runner.is_running:
            return job
        return None

    def is_project_running(self, project_root: Any) -> bool:
        return self.active_job(project_root) is not None

    def is_worktree_running(self, worktree_root: Any) -> bool:
        target = normalize_project_key(worktree_root)
        if not target:
            return False
        for job in list(self._jobs.values()):
            if job.finished or not job.runner.is_running:
                continue
            if job.git_worktree_root is not None and normalize_project_key(job.git_worktree_root) == target:
                return True
        return False

    def active_project_roots(self) -> List[str]:
        return [
            job.project_root
            for job in self._jobs.values()
            if not job.finished and job.runner.is_running
        ]

    def cancel_project(self, project_root: Any) -> bool:
        job = self.active_job(project_root)
        if job is None:
            return False
        job.runner.cancel()
        return True

    def has_running_jobs(self) -> bool:
        return any(not job.finished and job.runner.is_running for job in self._jobs.values())

    def poll_now(self) -> None:
        self._poll_all()

    def _poll_all(self) -> None:
        for job in list(self._jobs.values()):
            self._drain_job(job)
            job.runner.poll()
        if not self._jobs and self._timer.isActive():
            self._timer.stop()

    def _drain_job(self, job: ProjectExportJob) -> None:
        latest = None
        while True:
            try:
                latest = job.progress_queue.get_nowait()
            except Empty:
                break
        if latest is not None:
            job.latest_report = latest
            self.job_progress.emit(job.project_key, latest)
        while True:
            try:
                stage, status, detail = job.stage_queue.get_nowait()
            except Empty:
                break
            job.stage_events.append((stage, status, detail, None))
            self.job_stage.emit(job.project_key, stage, status, detail)

    @staticmethod
    def _cleanup_staging(job: ProjectExportJob) -> None:
        if not job.staging_dirs:
            return
        try:
            from doc_tool.application.export_template import cleanup_template_staging_dir
        except Exception:
            return
        for directory in job.staging_dirs:
            try:
                cleanup_template_staging_dir(directory)
            except Exception:
                pass
        job.staging_dirs.clear()


class WorkbenchContext:
    """应用级共享工作台上下文（归属 WindowRegistry，多窗共享）。"""

    def __init__(self) -> None:
        self.sessions = SessionRegistry()
        self.rounds = RoundStore()
        self.tasks = TaskHub(rounds=self.rounds)
