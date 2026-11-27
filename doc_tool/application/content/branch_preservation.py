# -*- coding: utf-8 -*-
"""Git 工作树级分支切换保护与保留记录管理（3.2 / 3.3 / 3.4）。

纯应用层服务（无 Qt 依赖）：
- 统一核查工作树真实 HEAD、目标引用/多工作树占用、任务占用、跨文档草稿与全工作树 Git 改动；
- 按工作树根串行加锁执行“保留草稿 → 登记 Git 保留记录（含未跟踪文件）→ 检出目标分支”；
- 检出失败保留对应记录与真实分支，支持切回原分支后按记录安全恢复（先 apply 再 drop，
  遇冲突保留原记录并报告冲突文件）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from doc_tool.application.content.vcs_changes import (
    _decode,
    _git_unmerged_paths,
    _run,
    list_git_branches,
    parse_git_status_z,
    switch_git_branch,
)
from doc_tool.application.content.writer import atomic_write

_WORKTREE_LOCKS_GUARD = threading.Lock()
_WORKTREE_LOCKS: Dict[str, threading.Lock] = {}


def _norm_key(path: Path | str) -> str:
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        resolved = Path(str(path))
    return os.path.normcase(str(resolved))


def get_worktree_lock(worktree_root: Path | str) -> threading.Lock:
    key = _norm_key(worktree_root)
    with _WORKTREE_LOCKS_GUARD:
        lock = _WORKTREE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WORKTREE_LOCKS[key] = lock
        return lock


def is_worktree_locked(worktree_root: Path | str) -> bool:
    return get_worktree_lock(worktree_root).locked()


@contextmanager
def worktree_serial_lock(worktree_root: Path | str):
    lock = get_worktree_lock(worktree_root)
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def _default_store_root() -> Path:
    from doc_tool.application.project_service import _config_dir

    return _config_dir() / "branch-preservations"


def _is_internal_state_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    parts = norm.split("/")
    return ".state" in parts or norm.startswith(".git/")


@dataclass
class BranchPreservationRecord:
    """一次按工作树保留草稿与 Git 改动的持久化记录。"""

    record_id: str
    worktree_root: str
    source_branch: str
    target_branch: str
    created_at: str
    stash_ref: str = ""
    stash_message: str = ""
    git_files: List[str] = field(default_factory=list)
    untracked_files: List[str] = field(default_factory=list)
    drafts: Dict[str, Dict[str, str]] = field(default_factory=dict)
    status: str = "preserved"  # preserved | restored | conflict

    def to_dict(self) -> dict:
        return {
            "recordId": self.record_id,
            "worktreeRoot": self.worktree_root,
            "sourceBranch": self.source_branch,
            "targetBranch": self.target_branch,
            "createdAt": self.created_at,
            "stashRef": self.stash_ref,
            "stashMessage": self.stash_message,
            "gitFiles": list(self.git_files),
            "untrackedFiles": list(self.untracked_files),
            "drafts": {k: dict(v) for k, v in self.drafts.items()},
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BranchPreservationRecord":
        return cls(
            record_id=str(data.get("recordId") or ""),
            worktree_root=str(data.get("worktreeRoot") or ""),
            source_branch=str(data.get("sourceBranch") or ""),
            target_branch=str(data.get("targetBranch") or ""),
            created_at=str(data.get("createdAt") or ""),
            stash_ref=str(data.get("stashRef") or ""),
            stash_message=str(data.get("stashMessage") or ""),
            git_files=[str(x) for x in (data.get("gitFiles") or [])],
            untracked_files=[str(x) for x in (data.get("untrackedFiles") or [])],
            drafts={
                str(proj): {str(rel): str(txt) for rel, txt in files.items()}
                for proj, files in (data.get("drafts") or {}).items()
                if isinstance(files, dict)
            },
            status=str(data.get("status") or "preserved"),
        )


class BranchPreservationStore:
    """工作树保留记录持久化（存放在用户配置目录，不污染 Git 仓库）。"""

    def __init__(self, store_root: Optional[Path] = None) -> None:
        self._root = Path(store_root) if store_root is not None else _default_store_root()

    def _file_for(self, worktree_root: Path | str) -> Path:
        digest = hashlib.sha1(_norm_key(worktree_root).encode("utf-8")).hexdigest()[:16]
        return self._root / f"{digest}.json"

    def list_records(self, worktree_root: Path | str) -> List[BranchPreservationRecord]:
        path = self._file_for(worktree_root)
        if not path.is_file():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(payload, list):
            return []
        records = []
        for item in payload:
            if isinstance(item, dict) and item.get("recordId"):
                records.append(BranchPreservationRecord.from_dict(item))
        return records

    def save_record(self, record: BranchPreservationRecord) -> None:
        """写入/更新单条保留记录（软上限 24 条，只淘汰已恢复的最旧记录）。

        preserved/conflict 记录是尚未保存草稿的唯一副本；即使总数超过 24 条，
        也只淘汰 status == "restored" 的记录，绝不丢弃仍在生效的记录。
        """
        records = [r for r in self.list_records(record.worktree_root) if r.record_id != record.record_id]
        records.append(record)
        if len(records) > 24:
            restored_ids = [r.record_id for r in records if r.status == "restored"]
            drop_ids = set(restored_ids[: len(records) - 24])
            if drop_ids:
                records = [r for r in records if r.record_id not in drop_ids]
        self._root.mkdir(parents=True, exist_ok=True)
        atomic_write(
            self._file_for(record.worktree_root),
            json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2),
        )

    def delete_record(self, worktree_root: Path | str, record_id: str) -> None:
        """删除指定保留记录（不存在时静默返回）。"""
        path = self._file_for(worktree_root)
        if not path.is_file():
            return
        records = [r for r in self.list_records(worktree_root) if r.record_id != record_id]
        atomic_write(
            path,
            json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2),
        )

    def get_record(self, worktree_root: Path | str, record_id: str) -> Optional[BranchPreservationRecord]:
        for record in self.list_records(worktree_root):
            if record.record_id == record_id:
                return record
        return None

    def pending_for_branch(self, worktree_root: Path | str, branch_name: str) -> List[BranchPreservationRecord]:
        return [
            r
            for r in self.list_records(worktree_root)
            if r.source_branch == branch_name and r.status in ("preserved", "conflict")
        ]


@dataclass
class WorktreePreflight:
    """分支切换/新建/远端跟踪前的工作树核查结果。"""

    worktree_root: Path
    current_branch: str
    target_branch: str
    create: bool = False
    base_branch: Optional[str] = None
    track: bool = False
    target_occupied_by: str = ""
    target_invalid_reason: str = ""
    busy_reason: str = ""
    git_files: List[str] = field(default_factory=list)
    untracked_files: List[str] = field(default_factory=list)
    drafts_by_project: Dict[str, Dict[str, str]] = field(default_factory=dict)
    affected_documents: List[str] = field(default_factory=list)
    status_error: str = ""

    @property
    def draft_count(self) -> int:
        return sum(len(files) for files in self.drafts_by_project.values())

    @property
    def git_file_count(self) -> int:
        return len(self.git_files)

    @property
    def has_changes(self) -> bool:
        return self.draft_count > 0 or self.git_file_count > 0

    @property
    def block_reason(self) -> str:
        if self.status_error:
            return self.status_error
        if self.busy_reason:
            return self.busy_reason
        if self.target_occupied_by:
            return f"目标分支「{self.target_branch}」已在另一工作树检出：{self.target_occupied_by}"
        if self.target_invalid_reason:
            return self.target_invalid_reason
        return ""

    @property
    def can_proceed(self) -> bool:
        return not self.block_reason


@dataclass
class BranchSwitchResult:
    """一次工作树串行分支切换的执行结果。"""

    ok: bool
    actual_branch: str
    target_branch: str
    preserved_record: Optional[BranchPreservationRecord] = None
    error: str = ""
    unpreserved_files: List[str] = field(default_factory=list)
    worktree_busy: bool = False


@dataclass
class RestorePreservationResult:
    """从保留记录恢复草稿与 Git 改动的结果。"""

    ok: bool
    actual_branch: str
    record: Optional[BranchPreservationRecord] = None
    restored_drafts: Dict[str, Dict[str, str]] = field(default_factory=dict)
    conflict_files: List[str] = field(default_factory=list)
    error: str = ""


def _read_current_branch(repo_root: Path, *, runner=None) -> str:
    git = shutil.which("git") or "git"
    proc = _run([git, "symbolic-ref", "--short", "HEAD"], cwd=repo_root, timeout=5.0, runner=runner)
    if proc.returncode == 0:
        name = _decode(proc.stdout).strip()
        if name:
            return name
    proc_rev = _run([git, "rev-parse", "--short", "HEAD"], cwd=repo_root, timeout=5.0, runner=runner)
    if proc_rev.returncode == 0:
        sha = _decode(proc_rev.stdout).strip()
        if sha:
            return f"HEAD@{sha}"
    return ""


def _read_worktree_checkouts(repo_root: Path, *, runner=None) -> Dict[str, str]:
    """返回 {branch_name: worktree_path}（排除当前工作树本身）。"""
    git = shutil.which("git") or "git"
    proc = _run([git, "worktree", "list", "--porcelain"], cwd=repo_root, timeout=5.0, runner=runner)
    if proc.returncode != 0:
        return {}
    current_key = _norm_key(repo_root)
    occupied: Dict[str, str] = {}
    cur_wt = ""
    for line in _decode(proc.stdout).splitlines():
        if line.startswith("worktree "):
            cur_wt = line[len("worktree "):].strip()
        elif line.startswith("branch refs/heads/") and cur_wt:
            bname = line[len("branch refs/heads/"):].strip()
            if _norm_key(cur_wt) != current_key:
                occupied[bname] = cur_wt
    return occupied


def _read_worktree_status(repo_root: Path, *, runner=None) -> Tuple[List[str], List[str], str]:
    """读取工作树的全部 Git 改动。

    返回 ``(git_files, untracked, error)``。重命名条目同时收录新路径与旧路径，
    否则 ``git stash push -- <新路径>`` 会漏掉旧路径的删除、导致随后检出分支被中断；
    未跟踪语义仍以新路径的 ``?`` 状态为准。读取失败时返回可读错误（fail closed）。
    """
    git = shutil.which("git") or "git"
    proc = _run([git, "status", "--porcelain=v1", "-z", "-uall"], cwd=repo_root, timeout=10.0, runner=runner)
    if proc.returncode != 0:
        detail = _decode(proc.stderr).strip() or _decode(proc.stdout).strip() or f"退出码 {proc.returncode}"
        return [], [], f"无法读取工作树 Git 状态：{detail}"
    parsed = parse_git_status_z(proc.stdout)
    git_files: List[str] = []
    untracked: List[str] = []
    seen: set = set()
    for rel, (x_code, y_code, old_path) in sorted(parsed.items()):
        for candidate in (rel, old_path):
            if not candidate or candidate in seen or _is_internal_state_path(candidate):
                continue
            seen.add(candidate)
            git_files.append(candidate)
        if x_code == "?" and y_code == "?" and rel not in untracked:
            untracked.append(rel)
    return git_files, untracked, ""


def _ref_exists(repo_root: Path, full_ref: str, *, runner=None) -> bool:
    git = shutil.which("git") or "git"
    proc = _run([git, "show-ref", "--verify", "--quiet", full_ref], cwd=repo_root, timeout=5.0, runner=runner)
    return proc.returncode == 0


def _resolve_affected_documents(
    repo_root: Path,
    git_files: Sequence[str],
    drafts_by_project: Dict[str, Dict[str, str]],
    project_labels: Optional[Dict[str, str]] = None,
) -> List[str]:
    labels = dict(project_labels or {})
    docs: List[str] = []
    seen = set()

    def _add(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            docs.append(name)

    for proj_root, files in drafts_by_project.items():
        if files:
            _add(labels.get(_norm_key(proj_root)) or Path(proj_root).name or proj_root)

    for rel in git_files:
        norm = rel.replace("\\", "/").strip("/")
        parts = norm.split("/")
        matched_label = ""
        for pkey, label in labels.items():
            try:
                rel_proj = Path(pkey).relative_to(Path(_norm_key(repo_root))).as_posix().strip("/")
            except ValueError:
                rel_proj = ""
            if rel_proj and (norm.casefold().startswith(rel_proj.casefold() + "/") or norm.casefold() == rel_proj.casefold()):
                matched_label = label
                break
        if matched_label:
            _add(matched_label)
        elif len(parts) > 1:
            _add(parts[0])
        else:
            _add(repo_root.name)
    return docs


def inspect_worktree_switch(
    worktree_root: Path | str,
    target_branch: str,
    *,
    create: bool = False,
    base_branch: Optional[str] = None,
    track: bool = False,
    exact_local: bool = False,
    drafts_by_project: Optional[Dict[str, Dict[str, str]]] = None,
    project_labels: Optional[Dict[str, str]] = None,
    busy_reason: str = "",
    runner=None,
) -> WorktreePreflight:
    """在执行切换/新建/远端跟踪前核查整个工作树的真实状态。"""
    try:
        repo_root = Path(worktree_root).resolve()
        clean_drafts = {
            str(k): dict(v)
            for k, v in (drafts_by_project or {}).items()
            if isinstance(v, dict) and v
        }
        current_branch = _read_current_branch(repo_root, runner=runner)
        git_files, untracked, status_error = _read_worktree_status(repo_root, runner=runner)
        affected = _resolve_affected_documents(repo_root, git_files, clean_drafts, project_labels)

        effective_busy = busy_reason
        if not effective_busy and is_worktree_locked(repo_root):
            effective_busy = "同一工作树已有另一项分支操作正在执行，请稍后再试。"

        occupied_by = ""
        invalid_reason = ""
        target = target_branch.strip()
        if not target:
            invalid_reason = "目标分支名称不能为空。"
        elif create:
            if _ref_exists(repo_root, f"refs/heads/{target}", runner=runner):
                invalid_reason = f"本地分支「{target}」已存在，无法重复创建。"
            elif track:
                if not base_branch or not base_branch.startswith("refs/remotes/"):
                    invalid_reason = "远端跟踪分支必须指定完整的 refs/remotes/ 引用。"
                elif not _ref_exists(repo_root, base_branch, runner=runner):
                    invalid_reason = f"远端引用已失效：{base_branch}（当前仍在「{current_branch}」）"
            elif base_branch and base_branch != "HEAD":
                if not (
                    _ref_exists(repo_root, f"refs/heads/{base_branch}", runner=runner)
                    or _ref_exists(repo_root, f"refs/remotes/{base_branch}", runner=runner)
                    or _ref_exists(repo_root, base_branch, runner=runner)
                ):
                    invalid_reason = f"基准分支已失效：{base_branch}"
        else:
            checkouts = _read_worktree_checkouts(repo_root, runner=runner)
            if target in checkouts:
                occupied_by = checkouts[target]
            elif exact_local and not _ref_exists(repo_root, f"refs/heads/{target}", runner=runner):
                invalid_reason = f"目标分支已失效：{target}（当前仍在「{current_branch}」）"
            elif not exact_local:
                branches, _ = list_git_branches(repo_root, runner=runner)
                known = {b.name for b in branches}
                if known and target not in known and not _ref_exists(repo_root, f"refs/heads/{target}", runner=runner):
                    invalid_reason = f"目标分支已失效：{target}（当前仍在「{current_branch}」）"

        return WorktreePreflight(
            worktree_root=repo_root,
            current_branch=current_branch,
            target_branch=target,
            create=create,
            base_branch=base_branch,
            track=track,
            target_occupied_by=occupied_by,
            target_invalid_reason=invalid_reason,
            busy_reason=effective_busy,
            git_files=git_files,
            untracked_files=untracked,
            drafts_by_project=clean_drafts,
            affected_documents=affected,
            status_error=status_error,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # 读取工作树状态失败必须 fail closed，不能当作“无改动”继续切换。
        return WorktreePreflight(
            worktree_root=Path(worktree_root),
            current_branch="",
            target_branch=str(target_branch or "").strip(),
            create=create,
            base_branch=base_branch,
            track=track,
            status_error=f"无法读取工作树状态：{exc}",
        )


def _find_stash_entry(repo_root: Path, stash_ref: str, *, runner=None) -> Optional[str]:
    git = shutil.which("git") or "git"
    proc = _run([git, "stash", "list", "--format=%H %gd"], cwd=repo_root, timeout=10.0, runner=runner)
    if proc.returncode != 0:
        return None
    for line in _decode(proc.stdout).splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[0] == stash_ref:
            return parts[1].strip()
    return None


def _find_stash_entry_by_message(repo_root: Path, stash_message: str, *, runner=None) -> Optional[str]:
    """按 stash 消息匹配暂存栈条目，返回 ``stash@{n}`` 形式的引用。"""
    if not stash_message:
        return None
    git = shutil.which("git") or "git"
    proc = _run([git, "stash", "list", "--format=%H %gd %s"], cwd=repo_root, timeout=10.0, runner=runner)
    if proc.returncode != 0:
        return None
    for line in _decode(proc.stdout).splitlines():
        parts = line.strip().split(" ", 2)
        if len(parts) == 3 and stash_message in parts[2]:
            return parts[1].strip()
    return None


def _resolve_stash_entry(
    repo_root: Path, record: BranchPreservationRecord, *, runner=None
) -> Optional[str]:
    """解析记录对应的暂存条目：优先提交哈希，缺失时回退到保留消息。"""
    if record.stash_ref:
        entry_ref = _find_stash_entry(repo_root, record.stash_ref, runner=runner)
        if entry_ref:
            return entry_ref
    return _find_stash_entry_by_message(repo_root, record.stash_message, runner=runner)


def _stash_push(
    repo_root: Path,
    git: str,
    message: str,
    paths: Sequence[str],
    *,
    runner=None,
) -> subprocess.CompletedProcess:
    """对工作树执行 ``git stash push``（保留全部非内部状态改动）。

    使用整树 pathspec 并排除应用内部状态目录（``.state`` / ``.git``）：
    - 重命名是“删除旧路径 + 新增新路径”的复合状态，按单条路径 stash 会因
      旧路径已不在索引中而报 ``pathspec did not match``，整树 pathspec 才能
      同时保留两侧；
    - 也避免 Windows 命令行 32767 字符上限（大量改动文件时 WinError 206）。

    ``paths`` 保留为调用方契约（当前用于记录/提示），实际 stash 范围由
    ``.`` + 排除规则决定，确保工作树切换后没有残留脏状态。
    """
    del paths  # 整树 pathspec 已覆盖；保留参数以兼容调用方与测试
    return _run(
        [
            git,
            "stash",
            "push",
            "-u",
            "-m",
            message,
            "--",
            ".",
            ":(exclude,glob)**/.state/**",
            ":(exclude,glob)**/.git/**",
        ],
        cwd=repo_root,
        timeout=30.0,
        runner=runner,
    )


def _discard_record(store: BranchPreservationStore, worktree_root: Path, record_id: str) -> None:
    """删除 pending 记录；清理失败不得覆盖原始错误。"""
    try:
        store.delete_record(worktree_root, record_id)
    except OSError:
        pass


def preserve_and_switch_branch(
    worktree_root: Path | str,
    target_branch: str,
    *,
    create: bool = False,
    base_branch: Optional[str] = None,
    track: bool = False,
    exact_local: bool = False,
    drafts_by_project: Optional[Dict[str, Dict[str, str]]] = None,
    project_labels: Optional[Dict[str, str]] = None,
    preserve_changes: bool = True,
    busy_reason: str = "",
    store: Optional[BranchPreservationStore] = None,
    runner=None,
) -> BranchSwitchResult:
    """按工作树串行锁执行：核查 → 保留草稿与 Git 改动 → 检出分支。"""
    repo_root = Path(worktree_root).resolve()
    store = store or BranchPreservationStore()

    with worktree_serial_lock(repo_root) as acquired:
        if not acquired:
            return BranchSwitchResult(
                ok=False,
                actual_branch=_read_current_branch(repo_root, runner=runner),
                target_branch=target_branch,
                error="同一工作树已有另一项分支切换正在执行，请等待完成后重试。",
                worktree_busy=True,
            )

        preflight = inspect_worktree_switch(
            repo_root,
            target_branch,
            create=create,
            base_branch=base_branch,
            track=track,
            exact_local=exact_local,
            drafts_by_project=drafts_by_project,
            project_labels=project_labels,
            busy_reason=busy_reason,
            runner=runner,
        )
        # 注意：此处锁已由本调用持有，需跳过自身的 is_worktree_locked 判定
        if busy_reason:
            return BranchSwitchResult(
                ok=False,
                actual_branch=preflight.current_branch,
                target_branch=preflight.target_branch,
                error=busy_reason,
                worktree_busy=True,
            )
        if preflight.status_error:
            # 读取工作树状态失败必须 fail closed，不能当作“无改动”继续切换。
            return BranchSwitchResult(
                ok=False,
                actual_branch=preflight.current_branch,
                target_branch=preflight.target_branch,
                error=preflight.status_error,
            )
        if preflight.target_occupied_by:
            return BranchSwitchResult(
                ok=False,
                actual_branch=preflight.current_branch,
                target_branch=preflight.target_branch,
                error=preflight.block_reason,
            )
        if preflight.target_invalid_reason:
            return BranchSwitchResult(
                ok=False,
                actual_branch=preflight.current_branch,
                target_branch=preflight.target_branch,
                error=preflight.target_invalid_reason,
            )

        record: Optional[BranchPreservationRecord] = None
        if preserve_changes and preflight.has_changes:
            record_id = uuid.uuid4().hex[:12]
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            stash_msg = f"doc-tool:preserve:{preflight.current_branch}:{record_id}"
            record = BranchPreservationRecord(
                record_id=record_id,
                worktree_root=str(repo_root),
                source_branch=preflight.current_branch,
                target_branch=preflight.target_branch,
                created_at=created_at,
                stash_ref="",
                stash_message=stash_msg,
                git_files=list(preflight.git_files),
                untracked_files=list(preflight.untracked_files),
                drafts={k: dict(v) for k, v in preflight.drafts_by_project.items()},
                # 有 Git 改动时先落 pending（stash 后转 preserved）；仅草稿时直接标记 preserved。
                status="pending" if preflight.git_files else "preserved",
            )
            # 草稿只存在于内存与记录中：必须先落盘，再执行会改动工作树的 git stash。
            try:
                store.save_record(record)
            except Exception as exc:  # noqa: BLE001 - 任何写入失败都不得继续改动工作树
                return BranchSwitchResult(
                    ok=False,
                    actual_branch=preflight.current_branch,
                    target_branch=preflight.target_branch,
                    error=f"无法写入分支保留记录：{exc}（工作树未改动）",
                )
            if preflight.git_files:
                git = shutil.which("git") or "git"
                proc = _stash_push(repo_root, git, stash_msg, preflight.git_files, runner=runner)
                if proc.returncode != 0:
                    err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip() or "保留工作树改动失败"
                    _discard_record(store, repo_root, record_id)
                    return BranchSwitchResult(
                        ok=False,
                        actual_branch=_read_current_branch(repo_root, runner=runner),
                        target_branch=preflight.target_branch,
                        error=err,
                        unpreserved_files=list(preflight.untracked_files or preflight.git_files),
                    )
                sha_proc = _run([git, "rev-parse", "--verify", "stash@{0}"], cwd=repo_root, timeout=5.0, runner=runner)
                stash_ref = _decode(sha_proc.stdout).strip() if sha_proc.returncode == 0 else ""
                if not stash_ref:
                    # 无法确认暂存引用：立即回滚工作树并撤销 pending 记录，避免用户改动悬空。
                    _run([git, "stash", "pop"], cwd=repo_root, timeout=30.0, runner=runner)
                    _discard_record(store, repo_root, record_id)
                    return BranchSwitchResult(
                        ok=False,
                        actual_branch=_read_current_branch(repo_root, runner=runner),
                        target_branch=preflight.target_branch,
                        error="已保留工作树改动，但无法确认 Git 暂存引用（git rev-parse 失败），已尝试恢复工作树，请人工核对。",
                        unpreserved_files=list(preflight.untracked_files or preflight.git_files),
                    )
                record.stash_ref = stash_ref
                record.status = "preserved"
                try:
                    store.save_record(record)
                except Exception as exc:  # noqa: BLE001 - 尽力恢复工作树并告知暂存信息
                    _run([git, "stash", "pop"], cwd=repo_root, timeout=30.0, runner=runner)
                    return BranchSwitchResult(
                        ok=False,
                        actual_branch=_read_current_branch(repo_root, runner=runner),
                        target_branch=preflight.target_branch,
                        preserved_record=record,
                        error=(
                            f"无法更新分支保留记录：{exc}；已尝试恢复工作树，"
                            f"若工作树仍有改动，可凭暂存消息「{stash_msg}」（记录 {record_id}）手动恢复。"
                        ),
                    )

        ok, err = switch_git_branch(
            repo_root,
            preflight.target_branch,
            create=create,
            base_branch=base_branch,
            track=track,
            exact_local=exact_local,
            runner=runner,
        )
        actual_branch = _read_current_branch(repo_root, runner=runner)
        if not ok:
            return BranchSwitchResult(
                ok=False,
                actual_branch=actual_branch,
                target_branch=preflight.target_branch,
                preserved_record=record,
                error=err or "切换分支失败",
            )
        return BranchSwitchResult(
            ok=True,
            actual_branch=actual_branch or preflight.target_branch,
            target_branch=preflight.target_branch,
            preserved_record=record,
        )


def _restore_untracked_backups(repo_root: Path, backups: Dict[str, bytes]) -> None:
    """把恢复前移开的未跟踪文件按原始字节写回（尽力而为，不覆盖恢复失败信息）。"""
    for rel, raw in backups.items():
        disk_path = repo_root / rel
        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            disk_path.write_bytes(raw)
        except OSError:
            continue


def restore_preservation_record(
    worktree_root: Path | str,
    record_id: str,
    *,
    store: Optional[BranchPreservationStore] = None,
    runner=None,
) -> RestorePreservationResult:
    """切回原分支后按记录恢复 Git 改动与草稿；遇冲突保持原记录 intact。"""
    repo_root = Path(worktree_root).resolve()
    store = store or BranchPreservationStore()

    with worktree_serial_lock(repo_root) as acquired:
        actual_branch = _read_current_branch(repo_root, runner=runner)
        if not acquired:
            return RestorePreservationResult(
                ok=False,
                actual_branch=actual_branch,
                error="同一工作树正在执行其他分支操作，请稍后再试。",
            )
        record = store.get_record(repo_root, record_id)
        if record is None:
            return RestorePreservationResult(
                ok=False,
                actual_branch=actual_branch,
                error=f"未找到保留记录：{record_id}",
            )
        if _norm_key(record.worktree_root) != _norm_key(repo_root):
            return RestorePreservationResult(
                ok=False,
                actual_branch=actual_branch,
                record=record,
                error="保留记录不属于当前工作树，已拒绝恢复。",
            )
        if actual_branch != record.source_branch:
            return RestorePreservationResult(
                ok=False,
                actual_branch=actual_branch,
                record=record,
                error=f"请先切回原分支「{record.source_branch}」再恢复（当前位于「{actual_branch}」）。",
            )

        git = shutil.which("git") or "git"
        if record.git_files:
            # 有 Git 改动就必须找到对应的暂存条目；stash_ref 为空时按保留消息解析，
            # 找不到则保持 preserved（绝不把未恢复的记录标记为 restored）。
            entry_ref = _resolve_stash_entry(repo_root, record, runner=runner)
            if entry_ref is None:
                return RestorePreservationResult(
                    ok=False,
                    actual_branch=actual_branch,
                    record=record,
                    error=(
                        f"未在 Git 暂存栈中找到对应保留项（记录 {record.record_id}，"
                        f"暂存引用「{record.stash_ref or '无'}」，暂存消息「{record.stash_message or '无'}」），"
                        "原记录已保留。"
                    ),
                )
            # 若上次尝试恢复因跟踪文件冲突而中止，Git 可能已将完全一致的未跟踪文件解包到工作树；
            # 重试前仅对“与 stash^3 字节完全一致”的未跟踪文件暂存至内存并移开，避免阻塞本次重试；
            # 若磁盘文件与 stash^3 内容不同，绝不覆盖，交给 git stash apply 报冲突保留用户内容。
            identical_untracked_backups: Dict[str, bytes] = {}
            for rel in record.untracked_files:
                disk_path = repo_root / rel
                if not disk_path.is_file():
                    continue
                show_proc = _run(
                    [git, "show", f"{entry_ref}^3:{rel}"],
                    cwd=repo_root,
                    timeout=10.0,
                    runner=runner,
                )
                if show_proc.returncode == 0:
                    try:
                        disk_bytes = disk_path.read_bytes()
                    except OSError:
                        continue
                    # 已存在且内容与 stash^3 等价（允许 CRLF/LF 差异）时才移开：
                    # 仅移开“同一内容”的文件，绝不覆盖用户的不同内容；恢复成功
                    # 后再写回原始字节，避免 core.autocrlf 把 CRLF 悄悄改成 LF。
                    if disk_bytes == show_proc.stdout or (
                        disk_bytes.replace(b"\r\n", b"\n")
                        == show_proc.stdout.replace(b"\r\n", b"\n")
                    ):
                        identical_untracked_backups[rel] = disk_bytes
                        try:
                            disk_path.unlink()
                        except OSError:
                            identical_untracked_backups.pop(rel, None)

            proc = _run([git, "stash", "apply", entry_ref], cwd=repo_root, timeout=30.0, runner=runner)
            unmerged = _git_unmerged_paths(repo_root, git, 10.0, runner=runner)
            if proc.returncode != 0 or unmerged:
                _restore_untracked_backups(repo_root, identical_untracked_backups)
                err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip() or "恢复保留改动存在冲突"
                conflicts = list(unmerged)
                if not conflicts:
                    for line in err.splitlines():
                        for candidate in record.git_files:
                            if candidate in line and candidate not in conflicts:
                                conflicts.append(candidate)
                if not conflicts:
                    conflicts = list(record.git_files)
                record.status = "conflict"
                store.save_record(record)
                return RestorePreservationResult(
                    ok=False,
                    actual_branch=actual_branch,
                    record=record,
                    conflict_files=conflicts,
                    error=err,
                )
            # apply 成功后把被移开的原始未跟踪文件按原字节写回，避免
            # core.autocrlf 把用户的 CRLF 版本替换成 stash 中的 LF。
            _restore_untracked_backups(repo_root, identical_untracked_backups)
            _run([git, "stash", "drop", entry_ref], cwd=repo_root, timeout=10.0, runner=runner)

        record.status = "restored"
        store.save_record(record)
        return RestorePreservationResult(
            ok=True,
            actual_branch=actual_branch,
            record=record,
            restored_drafts={k: dict(v) for k, v in record.drafts.items()},
        )
