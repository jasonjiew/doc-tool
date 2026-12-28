# -*- coding: utf-8 -*-
"""版本控制变更检测：Git > SVN > 本地快照兜底。

本模块是纯 Python 应用层服务（无 Qt、无 CLI 依赖），回答一个问题：

    「当前打开的文档项目里，有哪些尚未提交的实际变化？」

语义约定（需求第十二条）：
- Git 基线 = HEAD：staged + unstaged + untracked 全部算「工作树变化」，
  绝不拿「当前分支 vs main」做比较。
- SVN 基线 = 工作副本的 BASE 修订。
- 检测来源（source）：git / svn / local。local 表示版本控制不可用或
  不在版本控制内，由调用方继续使用原有本地快照机制（不回退删除）。
- 项目目录虽在仓库内、但被 ``.gitignore`` 忽略或从未 add 时，git 对它
  永远报「无变化」；此时同样回退 local，否则真实的新增/修改会被静默
  吞掉（见 ``GitChangeDetector.tracks_path``）。

隔离原则（需求第四条/第五条）：
- Repository Context 可共享：Git/SVN 仓库可能同时包含多个文档子项目。
- Project Context 必须隔离：每个窗口的检测器只保留属于自己
  ``project_root`` 目录内的变更。
- 仓库级状态缓存以 ``repository_root`` 为 key，且缓存内容必须是
  **未按项目过滤的仓库级原始变更**；每个窗口拿到缓存后仍按自己的
  ``project_root`` 过滤。绝不允许把「已按某项目过滤的报告」放进缓存
  供其它窗口复用——那正是多窗口串项目的根因。

数据结构：
- ``ChangedFile``：仓库级文件变更（含重命名旧路径、staged/unstaged/
  untracked 标记），为后续「需求 → 详细设计影响分析」预留干净接口。
- ``ChangedChapter``：映射到章节后的变更（chapter_id/title），
  资源（assets）变更会反查引用它的 Markdown 章节。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from doc_tool.application.content.tree import strip_number_prefix

# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChangedFile:
    """单条仓库级文件变更（相对仓库根的 POSIX 路径）。"""

    path: str  # 相对 repository_root 的 POSIX 路径
    change_type: str  # added | modified | deleted | renamed
    source: str  # git | svn | local
    project_root: str  # 文档项目根目录（绝对路径，检测时所属项目）
    abs_path: str = ""  # 绝对路径（便捷字段，未解析时为空）
    old_path: Optional[str] = None  # 仅 renamed：仓库内旧路径（POSIX）
    staged: bool = False  # git：已暂存到 index
    unstaged: bool = False  # git：工作树相对 index 有改动
    untracked: bool = False  # git/SVN：未跟踪文件（新增）

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "changeType": self.change_type,
            "source": self.source,
            "projectRoot": self.project_root,
            "absPath": self.abs_path,
            "oldPath": self.old_path,
            "staged": self.staged,
            "unstaged": self.unstaged,
            "untracked": self.untracked,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ChangedFile":
        return cls(
            path=str(data.get("path", "")),
            change_type=str(data.get("changeType", "modified")),
            source=str(data.get("source", "local")),
            project_root=str(data.get("projectRoot", "")),
            abs_path=str(data.get("absPath", "")),
            old_path=data.get("oldPath"),
            staged=bool(data.get("staged", False)),
            unstaged=bool(data.get("unstaged", False)),
            untracked=bool(data.get("untracked", False)),
        )


@dataclass(frozen=True)
class ChangedChapter:
    """章节级变更（映射后），供改动面板/后续影响分析消费。"""

    chapter_id: str  # "3.7.28"；项目级（project.yml）为空串
    title: str  # "客户管理"；项目级为 "项目配置"
    path: str  # 相对 content_root 的 POSIX 路径；project.yml 为 "project.yml"
    change_type: str  # added | modified | deleted | renamed
    source: str  # git | svn | local
    old_path: Optional[str] = None  # renamed 时的旧章节路径
    is_asset: bool = False  # 资源变更映射到的章节（章节本身未变）


@dataclass(frozen=True)
class ChangeReport:
    """一次检测的结果。source=local 表示应继续走本地快照兜底。"""

    source: str  # git | svn | local
    repository_root: Optional[str] = None  # 仓库根（git/svn 时）
    project_root: str = ""
    files: Tuple[ChangedFile, ...] = ()
    error: Optional[str] = None  # 检测过程中的非致命错误说明


@dataclass(frozen=True)
class GitBranch:
    """Git 分支信息。"""

    name: str  # 分支名，如 "master", "feat/xxx"
    is_current: bool = False  # 是否为当前检出分支
    is_remote: bool = False  # 是否为远程分支
    upstream: Optional[str] = None  # 关联的上游分支，如 "origin/master"
    uncommitted_count: int = 0  # 当前工作区未提交改动数
    ahead_count: int = 0  # 领先上游提交数
    behind_count: int = 0  # 落后上游提交数


@dataclass(frozen=True)
class PushResult:
    """一次推送的结果（改动面板「推送代码」的反馈）。"""

    ok: bool
    summary: str = ""
    error: Optional[str] = None


@dataclass(frozen=True)
class GitSyncState:
    """当前 Git 工作树的分支同步与工作区状态快照（供拉取/推送前检查与侧栏状态提示）。"""

    branch: str
    detached: bool = False
    upstream: Optional[str] = None
    remote: str = "origin"
    ahead: int = 0
    behind: int = 0
    worktree_changed_files: Tuple[str, ...] = ()
    drafts_count: int = 0
    status: str = "up-to-date"  # detached | no-upstream | dirty-worktree | diverged | fast-forwardable | ahead-only | up-to-date

    @property
    def is_diverged(self) -> bool:
        return bool(self.upstream and self.ahead > 0 and self.behind > 0)

    @property
    def has_local_changes(self) -> bool:
        return bool(self.drafts_count > 0 or self.worktree_changed_files)

    @property
    def can_fast_forward_pull(self) -> bool:
        return bool(
            not self.detached
            and self.upstream
            and not self.has_local_changes
            and not self.is_diverged
        )

    @property
    def push_target_label(self) -> str:
        if self.detached:
            return "游离 HEAD（不可直接推送）"
        if self.upstream:
            return self.upstream
        return f"{self.remote}/{self.branch}（首次建立上游跟踪）"

    @property
    def sync_badge_text(self) -> str:
        if self.detached:
            return "游离 HEAD"
        if not self.upstream:
            return f"{self.branch} · 未关联上游"
        parts = []
        if self.ahead:
            parts.append(f"↑{self.ahead}")
        if self.behind:
            parts.append(f"↓{self.behind}")
        counts = " ".join(parts) if parts else "已同步"
        return f"{self.upstream} · {counts}"

    @property
    def pull_guidance(self) -> str:
        if self.detached:
            return "当前处于游离头指针 (Detached HEAD)，请先切到具体分支后再拉取。"
        if not self.upstream:
            return (
                f"当前分支「{self.branch}」尚未关联远端跟踪分支（无上游）。\n"
                f"可先推送以建立上游跟踪（{self.remote}/{self.branch}），或在分支选择器中切到远端跟踪分支。"
            )
        reasons = []
        if self.drafts_count > 0:
            reasons.append(f"存在 {self.drafts_count} 处未保存草稿（请先保存或处理草稿）")
        if self.worktree_changed_files:
            sample = "、".join(self.worktree_changed_files[:3])
            more = f" 等 {len(self.worktree_changed_files)} 个文件" if len(self.worktree_changed_files) > 3 else ""
            reasons.append(f"工作树存在未提交改动：{sample}{more}（请先提交或暂存）")
        if self.is_diverged:
            reasons.append(
                f"本地分支「{self.branch}」与上游「{self.upstream}」已分歧"
                f"（领先 {self.ahead} 个提交、落后 {self.behind} 个提交），无法直接快进拉取。"
                "请先确认合并/变基策略后再同步。"
            )
        if reasons:
            return "当前无法直接快进拉取：\n- " + "\n- ".join(reasons)
        if self.behind > 0:
            return f"可从「{self.upstream}」快进更新 {self.behind} 个提交。"
        return f"当前分支已与「{self.upstream}」保持最新。"


# 仓库级原始变更条目（未按项目过滤，缓存用）。
# git: (path, change_type, old_path, staged, unstaged, untracked)
# svn: (path, change_type, untracked)
RepoEntry = Tuple

# 项目内部目录（相对 project_root）：不是文档变更，且回滚时绝不能
# 删除应用自身状态（.state）或构建产物（output/logs）。
_PROJECT_INTERNAL_DIRS = (".state", "output", "logs")

# 项目在版本控制视野之外（被忽略/未纳入索引）时的兜底说明。
UNTRACKED_PROJECT_NOTICE = (
    "项目未纳入 Git（被 .gitignore 忽略或从未 add），已回退本地快照检测"
)


def _is_internal_state_path(path_text: str) -> bool:
    """路径是否属于应用内部状态目录（.state / .git），任何范围下都禁止进入待提交或被提交。"""
    norm = str(path_text or "").replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [part for part in norm.split("/") if part]
    return any(part in (".state", ".git") for part in parts)


_PROJECT_MANIFESTS = ("project.yml", "project.yaml")


def _nearest_project_root(repo_root: Path, rel_path: str, cache: Dict[str, str]) -> str:
    """返回仓库内路径所属最近项目根（含 project.yml/project.yaml）的相对路径。

    找不到项目清单时回退到仓库根（``""``）。结果按目录缓存在 ``cache`` 中，
    避免对同一目录的每个文件重复探测；``OSError`` 视为该目录无清单。
    """
    norm = str(rel_path or "").replace("\\", "/").strip("/")
    if not norm:
        return ""
    repo_key = os.path.normcase(str(repo_root))
    parts = norm.split("/")[:-1]
    visited: List[str] = []
    found = ""
    for depth in range(len(parts), -1, -1):
        current = "/".join(parts[:depth])
        key = f"{repo_key}|{current.casefold()}"
        if key in cache:
            found = cache[key]
            break
        visited.append(key)
        hit = False
        for manifest in _PROJECT_MANIFESTS:
            try:
                if (repo_root / current / manifest).is_file():
                    hit = True
                    break
            except OSError:
                break
        if hit:
            found = current
            break
    for key in visited:
        cache[key] = found
    return found


def _project_path_spec(repo_root: Path, project_root: Path) -> str:
    """项目根相对仓库根的 pathspec；项目根即仓库根时返回 ``.``。"""
    rel = Path(project_root).relative_to(Path(repo_root)).as_posix()
    return "." if rel in ("", ".") else rel


def _filter_repo_entries(
    entries: Sequence[RepoEntry],
    repo_root: Path,
    project_root: Path,
    source: str,
    *,
    svn_mode: bool = False,
) -> List[ChangedFile]:
    """按 project_root 过滤仓库级原始变更并构造 ChangedFile 列表。

    这是 Project Context 隔离的唯一过滤点：无论缓存内容来自哪个窗口，
    都只保留属于当前 project_root 目录内的路径。
    """
    project_rel = project_root.relative_to(repo_root).as_posix()
    prefix = project_rel + "/" if project_rel != "." else ""
    project_root_str = str(project_root)
    files: List[ChangedFile] = []
    seen: set = set()
    for entry in entries:
        if svn_mode:
            path, change_type, untracked = entry
            old_path = None
            staged = unstaged = False
        else:
            path, change_type, old_path, staged, unstaged, untracked = entry
        if path in seen or not path.startswith(prefix):
            continue
        if prefix:
            proj_rel = path[len(prefix):]
        else:
            proj_rel = path
        if proj_rel.split("/", 1)[0] in _PROJECT_INTERNAL_DIRS:
            # 应用自身状态/产物目录不出现在报告（也绝不参与回滚）。
            continue
        seen.add(path)
        abs_path = (repo_root / path).resolve()
        files.append(
            ChangedFile(
                path=path,
                change_type=change_type,
                source=source,
                project_root=project_root_str,
                abs_path=str(abs_path),
                old_path=old_path,
                staged=staged,
                unstaged=unstaged,
                untracked=untracked,
            )
        )
    return files


# ---------------------------------------------------------------------------
# 仓库根查找
# ---------------------------------------------------------------------------


def find_git_repo_root(start: Path) -> Optional[Path]:
    """从 start 向父目录查找 .git（目录或 worktree 指针文件），返回仓库根。

    找不到返回 None。仅做文件系统探测，不执行 git 命令。
    """
    current = Path(start).resolve()
    for candidate in (current, *current.parents):
        git_marker = candidate / ".git"
        if git_marker.exists():
            return candidate
    return None


def find_svn_wc_root(start: Path) -> Optional[Path]:
    """从 start 向父目录查找 .svn 元数据目录，返回工作副本根。"""
    try:
        current = Path(start).resolve()
    except (OSError, RuntimeError):
        return None
    for candidate in (current, *current.parents):
        try:
            if (candidate / ".svn").is_dir():
                return candidate
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# Git 解析
# ---------------------------------------------------------------------------

# 状态码 → 变更类型
_GIT_TYPE_FROM_STATUS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}


def _run(
    args: Sequence[str],
    cwd: Path,
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    env: Optional[dict] = None,
) -> subprocess.CompletedProcess:
    """执行子进程（默认 subprocess.run，测试可注入假 runner）。

    ``env`` 只作用于真实子进程；注入 runner 的测试不受影响。
    """
    if runner is not None:
        return runner(list(args), cwd=str(cwd))
    return subprocess.run(
        list(args),
        cwd=str(cwd),
        capture_output=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _decode(bytes_value: bytes) -> str:
    """git 输出按 UTF-8 解码；非法字节以替换符保留，不中断解析。"""
    if bytes_value is None:
        return ""
    return bytes_value.decode("utf-8", errors="replace")


def parse_git_status_z(output: bytes) -> Dict[str, Tuple[str, str, Optional[str]]]:
    """解析 ``git status --porcelain -z --untracked-files=all`` 输出。

    返回 ``{path: (X, Y, old_path)}``；old_path 仅在 rename 条目时非空
    （-z 模式下 rename 的路径顺序是 ``R  new\\0old\\0``，与行模式相反，
    已按实测确认）。
    """
    text = _decode(output)
    chunks = [chunk for chunk in text.split("\0") if chunk]
    result: Dict[str, Tuple[str, str, Optional[str]]] = {}
    index = 0
    while index < len(chunks):
        chunk = chunks[index]
        if len(chunk) < 3 or chunk[2] != " ":
            # 防御：异常格式（如路径含特殊字符）跳过该条目。
            index += 1
            continue
        codes = chunk[:2]
        path = chunk[3:]
        x, y = codes[0], codes[1]
        if x == "R" or y == "R":
            # -z 下 rename 条目为两段：new 在 codes 段，old 为下一 chunk。
            old_path = chunks[index + 1] if index + 1 < len(chunks) else None
            result[path] = (x, y, old_path)
            index += 2
        else:
            result[path] = (x, y, None)
            index += 1
    return result


def parse_git_name_status_z(output: bytes) -> Dict[str, Tuple[str, Optional[str]]]:
    """解析 ``git diff --name-status -z -M`` 输出 → ``{new: (type, old)}``。

    条目格式：``STATUS\\0path\\0`` 或 ``R{score}\\0old\\0new\\0``。
    """
    text = _decode(output)
    chunks = [chunk for chunk in text.split("\0") if chunk]
    result: Dict[str, Tuple[str, Optional[str]]] = {}
    index = 0
    while index < len(chunks):
        token = chunks[index]
        if token.startswith("R"):
            if index + 2 >= len(chunks):
                break
            old_path = chunks[index + 1]
            new_path = chunks[index + 2]
            result[new_path] = ("renamed", old_path)
            index += 3
        else:
            change_type = _GIT_TYPE_FROM_STATUS.get(token, "modified")
            if index + 1 >= len(chunks):
                break
            path = chunks[index + 1]
            result[path] = (change_type, None)
            index += 2
    return result


def _git_type_merge(
    staged: Optional[Tuple[str, Optional[str]]],
    unstaged: Optional[Tuple[str, Optional[str]]],
    status_x: str,
    status_y: str,
    untracked: bool,
) -> Tuple[str, Optional[str]]:
    """合并 staged/unstaged 两条 diff 记录为一个变更类型与旧路径。

    优先级：renamed > added > deleted > modified；staged 的旧路径优先。
    """
    old_path = None
    if staged is not None:
        old_path = staged[1] or old_path
    if unstaged is not None:
        old_path = unstaged[1] or old_path

    staged_type = staged[0] if staged is not None else None
    unstaged_type = unstaged[0] if unstaged is not None else None

    if untracked:
        return "added", old_path
    if staged_type == "renamed" or unstaged_type == "renamed" or status_x == "R" or status_y == "R":
        return "renamed", old_path
    if staged_type == "added" or unstaged_type == "added":
        return "added", old_path
    if staged_type == "deleted" and unstaged_type is None:
        return "deleted", old_path
    if unstaged_type == "deleted" and staged_type is None:
        return "deleted", old_path
    if staged_type == "deleted" or unstaged_type == "deleted":
        # staged 删除 + 工作树又改回（DD/DA 等罕见状态）：视为修改。
        return "modified", old_path
    return "modified", old_path


class GitChangeDetector:
    """基于 Git 的变更检测器（相对 HEAD 的工作树变化）。"""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
        git_executable: Optional[str] = None,
    ) -> None:
        self._timeout = timeout
        self._runner = runner
        self._git = git_executable or shutil.which("git") or "git"

    def is_available(self) -> bool:
        """git 命令是否可执行。"""
        if self._runner is not None:
            return True  # 测试注入
        return shutil.which(self._git) is not None

    def tracks_path(self, repo_root: Path, path_spec: str) -> bool:
        """``path_spec`` 目录下是否存在被 git 跟踪的文件。

        用于区分「项目干净」与「项目在 git 视野之外」：项目目录被
        ``.gitignore`` 忽略（或从未 add 过）时，``git status`` 对它永远
        沉默，于是新增/修改会被静默吞掉、界面显示「无改动」。这种情况下
        必须回退本地快照，而不是相信 git 的沉默。

        命令失败或 git 不可用时返回 True（保守：维持 git 模式，绝不把
        干净且已跟踪的项目误判成「未纳入 git」）。
        """
        if not self.is_available():
            return True
        try:
            proc = _run(
                [self._git, "ls-files", "-z", "--", path_spec or "."],
                cwd=Path(repo_root),
                timeout=self._timeout,
                runner=self._runner,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        if proc.returncode != 0:
            return True
        return bool((proc.stdout or b"").strip(b"\0"))

    def repo_changes(self, repo_root: Path) -> Tuple[List[RepoEntry], Optional[str]]:
        """读取仓库级原始变更（未按项目过滤，可安全缓存共享）。

        返回 ``(entries, error)``；git 不可用/执行异常时 entries 为空列表
        且 error 非空。entries 形如
        ``(path, change_type, old_path, staged, unstaged, untracked)``。
        """
        repo_root = Path(repo_root).resolve()
        if not self.is_available():
            return [], "git 命令不可用"
        try:
            # 1) untracked + staged/unstaged 标记
            status_proc = _run(
                [self._git, "status", "--porcelain", "-z", "--untracked-files=all"],
                cwd=repo_root,
                timeout=self._timeout,
                runner=self._runner,
            )
            if status_proc.returncode != 0:
                # git status 失败（仓库损坏/权限问题）：整体视为不可用，
                # 交由上层回退 SVN/本地快照，避免误报「无变化」。
                return [], "git status 执行失败：{0}".format(
                    _decode(status_proc.stderr)[:120]
                )
            status_map = parse_git_status_z(status_proc.stdout)
            # 2) staged（index vs HEAD）— 权威 rename 检测。
            #    无提交仓库（无 HEAD）等场景下 diff 会失败：此时退回
            #    status 码推导（untracked 全部按新增处理），不整体报错。
            staged_proc = _run(
                [self._git, "diff", "--cached", "--name-status", "-z", "-M", "HEAD"],
                cwd=repo_root,
                timeout=self._timeout,
                runner=self._runner,
            )
            staged_map = (
                parse_git_name_status_z(staged_proc.stdout)
                if staged_proc.returncode == 0
                else {}
            )
            # 3) unstaged（worktree vs index）— 权威 rename 检测
            unstaged_proc = _run(
                [self._git, "diff", "--name-status", "-z", "-M"],
                cwd=repo_root,
                timeout=self._timeout,
                runner=self._runner,
            )
            unstaged_map = (
                parse_git_name_status_z(unstaged_proc.stdout)
                if unstaged_proc.returncode == 0
                else {}
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [], "git 执行失败：{0}".format(str(exc)[:160])

        entries: List[RepoEntry] = []
        seen: set = set()
        for new_path, (x, y, status_old) in status_map.items():
            if new_path in seen:
                continue
            seen.add(new_path)
            if x == "?" and y == "?":
                entries.append((new_path, "added", None, False, False, True))
                continue
            staged_entry = staged_map.get(new_path)
            unstaged_entry = unstaged_map.get(new_path)
            change_type, old_path = _git_type_merge(
                staged_entry, unstaged_entry, x, y, False
            )
            if old_path is None:
                old_path = status_old
            entries.append(
                (
                    new_path,
                    change_type,
                    old_path,
                    x != " ",
                    y != " ",
                    False,
                )
            )
        entries.sort(key=lambda item: item[0])
        return entries, None

    def detect(self, project_root: Path) -> ChangeReport:
        """检测 project_root 内相对 HEAD 的全部变化（含 staged/unstaged/untracked）。"""
        project_root = Path(project_root).resolve()
        repo_root = find_git_repo_root(project_root)
        if repo_root is None:
            return ChangeReport(source="local", project_root=str(project_root))
        entries, error = self.repo_changes(repo_root)
        if not entries and error:
            # git 存在但命令不可用/执行异常：视为本地兜底并记录原因。
            return ChangeReport(
                source="local",
                repository_root=str(repo_root),
                project_root=str(project_root),
                error=error,
            )
        files = _filter_repo_entries(
            entries, repo_root, project_root, "git"
        )
        if not files and not self.tracks_path(
            repo_root, _project_path_spec(repo_root, project_root)
        ):
            # 项目在 git 视野之外：git 的「无变化」不可信，回退本地快照。
            return ChangeReport(
                source="local",
                repository_root=str(repo_root),
                project_root=str(project_root),
                error=UNTRACKED_PROJECT_NOTICE,
            )
        return ChangeReport(
            source="git",
            repository_root=str(repo_root),
            project_root=str(project_root),
            files=tuple(files),
            error=error,
        )


# ---------------------------------------------------------------------------
# SVN 解析
# ---------------------------------------------------------------------------

_SVN_ITEM_TO_TYPE = {
    "modified": "modified",
    "added": "added",
    "deleted": "deleted",
    "replaced": "renamed",
    "missing": "deleted",
    "unversioned": "added",
    "conflicted": "modified",
    "merged": "modified",
    "obstructed": "modified",
    "incomplete": "modified",
}


def parse_svn_status_xml(output: bytes) -> Dict[str, Tuple[str, bool]]:
    """解析 ``svn status --xml`` 输出 → ``{path: (change_type, untracked)}``。

    path 相对执行 svn status 的目录（工作副本根）。
    """
    result: Dict[str, Tuple[str, bool]] = {}
    try:
        root = ET.fromstring(output.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return result
    for entry in root.iter("entry"):
        rel_path = str(entry.get("path", "")).replace("\\", "/")
        if not rel_path:
            continue
        wc_status = entry.find("wc-status")
        if wc_status is None:
            continue
        item = str(wc_status.get("item", "")).strip()
        untracked = item == "unversioned"
        copied = str(wc_status.get("copied", "")).strip().lower() == "true"
        change_type = _SVN_ITEM_TO_TYPE.get(item)
        if change_type is None:
            continue
        if copied and item == "added":
            # SVN 的 copy（含 rename 的"复制+删除"）→ 视作 renamed（旧路径不可得）。
            change_type = "renamed"
        result[rel_path] = (change_type, untracked)
    return result


class SvnChangeDetector:
    """基于 SVN 的变更检测器（相对工作副本 BASE 修订）。"""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
        svn_executable: Optional[str] = None,
    ) -> None:
        self._timeout = timeout
        self._runner = runner
        self._svn = svn_executable or shutil.which("svn") or "svn"

    def is_available(self) -> bool:
        if self._runner is not None:
            return True  # 测试注入
        return shutil.which(self._svn) is not None

    def wc_changes(self, wc_root: Path) -> Tuple[List[RepoEntry], Optional[str]]:
        """读取工作副本原始变更（未按项目过滤，可安全缓存共享）。

        返回 ``(entries, error)``；entries 形如 ``(path, change_type, untracked)``。
        """
        wc_root = Path(wc_root).resolve()
        if not self.is_available():
            return [], "svn 命令不可用"
        try:
            proc = _run(
                [self._svn, "status", "--xml"],
                cwd=wc_root,
                timeout=self._timeout,
                runner=self._runner,
            )
            if proc.returncode != 0:
                return [], "svn status 返回非零：{0}".format(
                    _decode(proc.stderr)[:120]
                )
            status_map = parse_svn_status_xml(proc.stdout)
        except (OSError, subprocess.SubprocessError) as exc:
            return [], "svn 执行失败：{0}".format(str(exc)[:160])
        entries: List[RepoEntry] = []
        for rel_path, (change_type, untracked) in status_map.items():
            entries.append((rel_path, change_type, untracked))
        entries.sort(key=lambda item: item[0])
        return entries, None

    def detect(self, project_root: Path) -> ChangeReport:
        project_root = Path(project_root).resolve()
        wc_root = find_svn_wc_root(project_root)
        if wc_root is None:
            return ChangeReport(source="local", project_root=str(project_root))
        entries, error = self.wc_changes(wc_root)
        if not entries and error:
            # svn 存在但命令不可用/执行异常：视为本地兜底并记录原因。
            return ChangeReport(
                source="local",
                repository_root=str(wc_root),
                project_root=str(project_root),
                error=error,
            )
        files = _filter_repo_entries(
            entries, wc_root, project_root, "svn", svn_mode=True
        )
        return ChangeReport(
            source="svn",
            repository_root=str(wc_root),
            project_root=str(project_root),
            files=tuple(files),
            error=error,
        )


# ---------------------------------------------------------------------------
# 仓库级缓存（以 repository_root 为 key；缓存未过滤的仓库原始变更）
# ---------------------------------------------------------------------------

# {repository_root: (monotonic 时间戳, 原始 entries, error)}
_GIT_CACHE: Dict[str, Tuple[float, Tuple[RepoEntry, ...], Optional[str]]] = {}
_SVN_CACHE: Dict[str, Tuple[float, Tuple[RepoEntry, ...], Optional[str]]] = {}


def clear_vcs_cache() -> None:
    """清空全部仓库级缓存（测试用）。"""
    _GIT_CACHE.clear()
    _SVN_CACHE.clear()


class ChangeDetectionService:
    """窗口级变更检测门面：Git > SVN > local。

    每个窗口持有自己的实例（Project Context 隔离）；仓库级状态缓存
    以 repository_root 为 key 全局共享，且缓存内容为未过滤的原始变更，
    每个窗口取到后按自己的 project_root 过滤（Repository Context 可共享）。
    """

    def __init__(
        self,
        project_root: Path,
        content_root: Path,
        *,
        timeout: float = 20.0,
        cache_ttl: float = 15.0,
        git_runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
        svn_runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    ) -> None:
        self._project_root = Path(project_root).resolve()
        self._content_root = Path(content_root).resolve()
        self._timeout = timeout
        self._cache_ttl = cache_ttl
        self._git_runner = git_runner
        self._svn_runner = svn_runner
        # 「项目是否被 git 跟踪」的窗口级缓存：(monotonic, tracked)。
        # 只在项目零变更时才需要，且跟踪状态几乎不变，用较长 TTL 避免
        # 每次刷新都多起一个 git 进程。
        self._tracked_cache: Optional[Tuple[float, bool]] = None
        self._branches_cache: Optional[Tuple[float, List[GitBranch], Optional[str]]] = None
        # 工作树范围探测「最近项目根」的目录级缓存（目录 → 仓库相对项目根）。
        self._project_root_cache: Dict[str, str] = {}

    # 探测可执行文件会遍历 PATH，仅在命中对应工作树时再执行。
    @cached_property
    def _git(self) -> GitChangeDetector:
        return GitChangeDetector(timeout=self._timeout, runner=self._git_runner)

    @cached_property
    def _svn(self) -> SvnChangeDetector:
        return SvnChangeDetector(timeout=self._timeout, runner=self._svn_runner)

    @property
    def project_root(self) -> Path:
        return self._project_root

    @property
    def content_root(self) -> Path:
        return self._content_root

    @staticmethod
    def _cached(
        cache: Dict[str, Tuple[float, Tuple[RepoEntry, ...], Optional[str]]],
        repo_root: Path,
        ttl: float,
    ) -> Optional[Tuple[Tuple[RepoEntry, ...], Optional[str]]]:
        entry = cache.get(str(repo_root))
        if entry is None:
            return None
        timestamp, entries, error = entry
        if time.monotonic() - timestamp > ttl:
            return None
        return entries, error

    def detect(self) -> ChangeReport:
        """执行检测：Git → SVN → local。

        local 报告不携带文件（文件级状态由调用方用本地快照推导），
        但 source 字段供界面标注「检测来源」。
        """
        # --- Git ---
        repo_root = find_git_repo_root(self._project_root)
        if repo_root is not None:
            cached = self._cached(_GIT_CACHE, repo_root, self._cache_ttl)
            if cached is not None:
                entries, error = cached
            else:
                entries, error = self._git.repo_changes(repo_root)
                _GIT_CACHE[str(repo_root)] = (time.monotonic(), tuple(entries), error)
            if entries or not error:
                files = _filter_repo_entries(
                    entries, repo_root, self._project_root, "git"
                )
                if not files and not self._git_tracks_project(repo_root):
                    # 项目被 .gitignore 忽略/从未 add：git 永远报「无变化」，
                    # 会吞掉真实的新增与修改 → 回退本地快照。
                    return ChangeReport(
                        source="local",
                        repository_root=str(repo_root),
                        project_root=str(self._project_root),
                        error=UNTRACKED_PROJECT_NOTICE,
                    )
                return ChangeReport(
                    source="git",
                    repository_root=str(repo_root),
                    project_root=str(self._project_root),
                    files=tuple(files),
                    error=error,
                )
            # git 存在但命令不可用/执行异常：记录错误，继续尝试 SVN。
            svn_report = self._detect_svn()
            if svn_report.source == "svn":
                return svn_report
            return ChangeReport(
                source="local",
                repository_root=str(repo_root),
                project_root=str(self._project_root),
                error=error,
            )
        # --- SVN ---
        return self._detect_svn()

    def _git_tracks_project(self, repo_root: Path) -> bool:
        """项目目录下是否有被 git 跟踪的文件（带窗口级缓存，TTL 60s）。"""
        cached = self._tracked_cache
        if cached is not None and time.monotonic() - cached[0] <= 60.0:
            return cached[1]
        tracked = self._git.tracks_path(
            repo_root, _project_path_spec(repo_root, self._project_root)
        )
        self._tracked_cache = (time.monotonic(), tracked)
        return tracked

    def detect_worktree(self) -> ChangeReport:
        """返回整个 Git 工作树的可提交改动。

        排除 .state / .git，以及各项目根下的内部目录（output/logs 等，
        与项目级检测的 ``_PROJECT_INTERNAL_DIRS`` 口径一致）。
        非 Git 项目回退到当前项目级 detect()。
        """
        repo_root = find_git_repo_root(self._project_root)
        if repo_root is None:
            return self.detect()
        cached = self._cached(_GIT_CACHE, repo_root, self._cache_ttl)
        if cached is not None:
            entries, error = cached
        else:
            entries, error = self._git.repo_changes(repo_root)
            _GIT_CACHE[str(repo_root)] = (time.monotonic(), tuple(entries), error)
        if not (entries or not error):
            return self.detect()
        files: List[ChangedFile] = []
        seen: set = set()
        for entry in entries:
            path, change_type, old_path, staged, unstaged, untracked = entry
            if path in seen or _is_internal_state_path(path):
                continue
            project_rel = _nearest_project_root(repo_root, path, self._project_root_cache)
            rel_in_project = path[len(project_rel) + 1 :] if project_rel else path
            if rel_in_project.split("/", 1)[0] in _PROJECT_INTERNAL_DIRS:
                # 项目内部状态/产物目录（output/logs/.state）不是文档变更。
                continue
            seen.add(path)
            abs_path = (repo_root / path).resolve()
            files.append(
                ChangedFile(
                    path=path,
                    change_type=change_type,
                    source="git",
                    project_root=str(repo_root),
                    abs_path=str(abs_path),
                    old_path=old_path,
                    staged=staged,
                    unstaged=unstaged,
                    untracked=untracked,
                )
            )
        return ChangeReport(
            source="git",
            repository_root=str(repo_root),
            project_root=str(repo_root),
            files=tuple(files),
            error=error,
        )

    def inspect_sync_state(self, *, drafts_count: int = 0) -> Optional[GitSyncState]:
        """检查当前 Git 工作树的同步状态（上游跟踪、领先/落后提交数、工作树非空/分歧）。"""
        repo_root = find_git_repo_root(self._project_root)
        if repo_root is None:
            return None
        return inspect_git_sync_state(
            repo_root, drafts_count=drafts_count, runner=self._git_runner
        )

    def _detect_svn(self) -> ChangeReport:
        wc_root = find_svn_wc_root(self._project_root)
        if wc_root is None:
            return ChangeReport(
                source="local", project_root=str(self._project_root)
            )
        cached = self._cached(_SVN_CACHE, wc_root, self._cache_ttl)
        if cached is not None:
            entries, error = cached
        else:
            entries, error = self._svn.wc_changes(wc_root)
            _SVN_CACHE[str(wc_root)] = (time.monotonic(), tuple(entries), error)
        if entries or not error:
            files = _filter_repo_entries(
                entries, wc_root, self._project_root, "svn", svn_mode=True
            )
            return ChangeReport(
                source="svn",
                repository_root=str(wc_root),
                project_root=str(self._project_root),
                files=tuple(files),
                error=error,
            )
        return ChangeReport(
            source="local",
            repository_root=str(wc_root),
            project_root=str(self._project_root),
            error=error,
        )

    def invalidate_cache(self) -> None:
        """项目内写操作后调用：使本窗口所属仓库的缓存失效，保证刷新及时。"""
        self._branches_cache = None
        self._tracked_cache = None
        repo_root = find_git_repo_root(self._project_root)
        if repo_root is not None:
            _GIT_CACHE.pop(str(repo_root), None)
        wc_root = find_svn_wc_root(self._project_root)
        if wc_root is not None:
            _SVN_CACHE.pop(str(wc_root), None)

    # --- Git 分支与推送/暂存操作 ---

    def get_cached_branches(self) -> Tuple[List[GitBranch], bool]:
        """获取当前有效缓存的分支列表（若有且在 TTL 内），返回 (branches, has_valid_cache)"""
        if self._branches_cache is not None:
            ts, b_list, _ = self._branches_cache
            if time.monotonic() - ts <= self._cache_ttl:
                return b_list, True
        return [], False

    def branches(self, *, timeout: Optional[float] = None) -> Tuple[List[GitBranch], Optional[str]]:
        """列出当前项目的 Git 分支列表（含本地与远程分支）。"""
        if self._branches_cache is not None:
            ts, b_list, b_err = self._branches_cache
            if time.monotonic() - ts <= self._cache_ttl:
                return b_list, b_err
        report = self.detect()
        if report.source != "git":
            err_msg = report.error or "当前项目不在 Git 仓库内"
            self._branches_cache = (time.monotonic(), [], err_msg)
            return [], err_msg
        root_text = (report.repository_root or "").strip()
        if not root_text:
            err_msg = "Git 仓库根不可用"
            self._branches_cache = (time.monotonic(), [], err_msg)
            return [], err_msg
        try:
            branches, err = list_git_branches(
                Path(root_text),
                timeout=timeout or 10.0,
                runner=self._git_runner,
                uncommitted_count=len(report.files),
            )
        except Exception as exc:  # noqa: BLE001
            branches, err = [], str(exc)[:200]
        self._branches_cache = (time.monotonic(), branches, err)
        return branches, err

    def switch_branch(
        self,
        branch_name: str,
        *,
        create: bool = False,
        base_branch: Optional[str] = None,
        force: bool = False,
        track: bool = False,
        exact_local: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """切换或新建并切换 Git 分支。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = switch_git_branch(
            Path(root_text),
            branch_name,
            create=create,
            base_branch=base_branch,
            force=force,
            track=track,
            exact_local=exact_local,
            runner=self._git_runner,
        )
        if ok:
            self.invalidate_cache()
        return ok, err

    def fetch_remotes(self, remote: str = "") -> Tuple[bool, Optional[str]]:
        """执行 git fetch 同步远端分支信息。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = fetch_git_remotes(Path(root_text), remote=remote, runner=self._git_runner)
        if ok:
            self.invalidate_cache()
        return ok, err

    def delete_branch(self, branch_name: str, force: bool = False) -> Tuple[bool, Optional[str]]:
        """删除本地 Git 分支。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = delete_git_branch(Path(root_text), branch_name, force=force, runner=self._git_runner)
        if ok:
            self.invalidate_cache()
        return ok, err

    def rename_branch(self, old_name: str, new_name: str) -> Tuple[bool, Optional[str]]:
        """重命名本地 Git 分支。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = rename_git_branch(Path(root_text), old_name, new_name, runner=self._git_runner)
        if ok:
            self.invalidate_cache()
        return ok, err

    def stash(
        self, message: str = "", *, include_untracked: bool = False
    ) -> Tuple[bool, Optional[str]]:
        """暂存工作区未提交改动。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = git_stash_save(
            Path(root_text),
            message,
            include_untracked=include_untracked,
            runner=self._git_runner,
        )
        if ok:
            self.invalidate_cache()
        return ok, err

    def pop_stash(self) -> Tuple[bool, Optional[str]]:
        """恢复最近一次暂存的改动。"""
        report = self.detect()
        if report.source != "git":
            return False, "当前项目不在 Git 仓库内"
        root_text = (report.repository_root or "").strip()
        if not root_text:
            return False, "Git 仓库根不可用"
        ok, err = git_stash_pop(Path(root_text), runner=self._git_runner)
        if ok:
            self.invalidate_cache()
        return ok, err

    def push(self, *, remote: Optional[str] = None, branch: Optional[str] = None) -> PushResult:
        """推送当前分支至远端。"""
        report = self.detect()
        res = push_changes(report, remote=remote, branch=branch, runner=self._git_runner)
        if res.ok:
            self.invalidate_cache()
        return res

    # --- 映射到内容状态 ---

    def status_map(
        self, report: ChangeReport, all_files: Optional[Sequence[str]] = None
    ) -> Dict[str, str]:
        """把仓库级变更映射为相对 content_root 的状态字典。

        返回值兼容原有 ``ContentSnapshot.diff`` 语义：
        ``{rel_path: added | modified | deleted}``，rename 收敛为 modified。
        project.yml 以 ``project.yml`` 键出现（供改动面板展示）。
        资源（图片/表格，无论在 content_root 内还是项目级 assets/）变化在提供
        ``all_files``（内容索引路径）时反查引用它的章节；未提供时项目级资源
        变化不进入内容状态。

        反查出的章节一律标 ``modified``：章节文件本身没有变化，只是它渲染出
        的内容变了。绝不能继承资源的 added/deleted——那会让一个真实存在、
        未被改动的章节在改动面板里显示成「新增」，而「撤销新增」会把它删掉。
        章节自身的真实状态永远优先于反查结果。
        """
        status: Dict[str, str] = {}
        project_root = Path(self._project_root)
        asset_rels: List[str] = []  # 待反查引用章节的资源路径
        for item in report.files:
            if not item.abs_path:
                continue
            abs_path = Path(item.abs_path)
            change_type = item.change_type
            if change_type == "renamed":
                change_type = "modified"
            try:
                rel = abs_path.resolve().relative_to(self._content_root).as_posix()
            except ValueError:
                # 在 content_root 之外：project.yml / assets 等。
                try:
                    proj_rel = abs_path.resolve().relative_to(project_root).as_posix()
                except ValueError:
                    continue
                if proj_rel == "project.yml":
                    status["project.yml"] = "modified"
                else:
                    asset_rels.append(proj_rel)
                continue
            status[rel] = change_type
            if not rel.endswith((".md", ".markdown")):
                # content_root 内的资源（如 general/images/x.png）同样反查章节。
                asset_rels.append(rel)
        if all_files is not None:
            for asset_rel in asset_rels:
                for referencing in _find_referencing_files(
                    self._content_root, asset_rel, all_files
                ):
                    status.setdefault(referencing, "modified")
        return status

    def chapters(
        self,
        report: ChangeReport,
        all_files: Sequence[str],
    ) -> List[ChangedChapter]:
        """把仓库级变更映射为章节级变更（含资源反查引用章节）。

        ``all_files``：当前索引的 rel_path 列表（相对 content_root），
        用于把资源变更反查到引用它的 Markdown 章节。反查出的章节
        ``change_type`` 恒为 modified 且 ``is_asset=True``（章节本身未变）；
        章节自身已有变更条目时不再追加反查条目，避免同一章节重复出现。
        """
        chapters: List[ChangedChapter] = []
        project_root = Path(self._project_root)
        own_paths: set = set()  # 章节自身有变更的路径
        pending_assets: List[Tuple[str, ChangedFile]] = []
        for item in report.files:
            if not item.abs_path:
                continue
            abs_path = Path(item.abs_path)
            try:
                rel = abs_path.resolve().relative_to(self._content_root).as_posix()
            except ValueError:
                try:
                    proj_rel = abs_path.resolve().relative_to(project_root).as_posix()
                except ValueError:
                    continue
                if proj_rel == "project.yml":
                    chapters.append(
                        ChangedChapter(
                            chapter_id="",
                            title="项目配置",
                            path="project.yml",
                            change_type="modified",
                            source=item.source,
                        )
                    )
                    continue
                # 项目级资源（assets/…）：稍后反查引用它的章节。
                pending_assets.append((proj_rel, item))
                continue
            if rel.endswith((".md", ".markdown")):
                chapters.append(self._chapter_from_path(rel, item))
                own_paths.add(rel)
            else:
                # content_root 内的资源：稍后反查引用它的章节。
                pending_assets.append((rel, item))
        seen_assets: set = set()
        for asset_rel, item in pending_assets:
            for referencing in _find_referencing_files(
                self._content_root, asset_rel, all_files
            ):
                if referencing in own_paths or referencing in seen_assets:
                    continue
                seen_assets.add(referencing)
                chapters.append(
                    self._chapter_from_path(referencing, item, is_asset=True)
                )
        return chapters

    def _chapter_from_path(
        self, rel: str, item: ChangedFile, is_asset: bool = False
    ) -> ChangedChapter:
        stem = Path(rel).stem
        match = re.match(r"^(\d+(?:\.\d+)*)", stem)
        chapter_id = match.group(1) if match else ""
        title = strip_number_prefix(stem) if match else stem
        # 资源反查出的章节：章节文件本身没变，只能是 modified，且没有旧路径。
        change_type = "modified" if is_asset else item.change_type
        return ChangedChapter(
            chapter_id=chapter_id,
            title=title,
            path=rel,
            change_type=change_type,
            source=item.source,
            old_path=None if is_asset else item.old_path,
            is_asset=is_asset,
        )


def _find_referencing_files(
    content_root: Path, asset_rel: str, all_files: Sequence[str]
) -> List[str]:
    """找到引用某资源（图片/表格）的 Markdown 文件列表（相对 content_root）。

    按资源文件名在 ``](...)`` / ``![](...)`` 链接文本中出现的章节文件匹配；
    全量扫描仅在资源变化时发生，且只扫描包含文件名文本的文件，开销可控。
    """
    name = Path(asset_rel).name
    if not name:
        return []
    hits: List[str] = []
    for rel in all_files:
        if not rel.endswith((".md", ".markdown")):
            continue
        try:
            text = (content_root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # 只按链接目标文件名的精确 basename 匹配：子串匹配会把含该名字的
        # 其它文件（如 a.png 命中 ba.png 的引用）误报为引用章节。
        if any(
            Path(target.split("#", 1)[0].strip()).name == name
            for target in re.findall(r"!?\[[^\]]*\]\(([^)\s]+)", text)
        ):
            hits.append(rel)
    return hits


# ---------------------------------------------------------------------------
# 版本控制回滚（VCS 模式下改动面板「回滚全部」的恢复路径）
# ---------------------------------------------------------------------------


def _restore_tracked_paths(
    command: Sequence[str],
    repo_root: Path,
    tracked_paths: Sequence[str],
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Optional[str]:
    """对被跟踪路径执行恢复命令（git restore / svn revert），失败返回错误文本。"""
    if not tracked_paths:
        return None
    try:
        proc = _run(
            list(command) + ["--"] + list(tracked_paths),
            cwd=repo_root,
            timeout=timeout,
            runner=runner,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)[:200]
    if proc.returncode != 0:
        return _decode(proc.stderr)[:200]
    return None


def _delete_untracked_files(
    untracked_paths: Sequence[str],
) -> List[str]:
    """删除未跟踪（新增）文件，返回失败路径列表。"""
    failures: List[str] = []
    for abs_path in untracked_paths:
        if not abs_path:
            continue
        try:
            target = Path(abs_path)
            if target.is_file() or target.is_symlink():
                target.unlink()
        except OSError:
            failures.append(abs_path)
    return failures


def _git_rollback_all(
    report: ChangeReport,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    delete_untracked: bool = True,
) -> List[str]:
    """git：恢复被跟踪文件到 HEAD；可选删除未跟踪新增文件。

    staged 新增/重命名的新路径在 HEAD 中不存在：``git restore --staged``
    对它们报 ``does not exist in 'HEAD'`` 并使整条命令失败，其余文件也
    无法恢复。这些路径改用 ``git rm --cached`` 仅撤出暂存区（工作树文件
    转为未跟踪），重命名的旧路径仍走 ``git restore`` 恢复。
    """
    failures: List[str] = []
    repo_root = Path(report.repository_root or "")
    added_or_renamed_new: List[str] = []
    restore_paths: List[str] = []
    untracked: List[str] = []
    for item in report.files:
        if item.untracked:
            untracked.append(item.abs_path)
            continue
        if item.change_type in ("added", "renamed"):
            if item.path not in added_or_renamed_new:
                added_or_renamed_new.append(item.path)
            if item.change_type == "renamed":
                if item.old_path and item.old_path not in restore_paths:
                    restore_paths.append(item.old_path)
            continue
        if item.path not in restore_paths:
            restore_paths.append(item.path)
        if item.old_path and item.old_path not in restore_paths:
            restore_paths.append(item.old_path)
    if added_or_renamed_new:
        error = _restore_tracked_paths(
            [shutil.which("git") or "git", "rm", "--cached"],
            repo_root,
            added_or_renamed_new,
            timeout,
            runner=runner,
        )
        if error:
            failures.append("git rm --cached 失败：{0}".format(error))
        elif delete_untracked:
            # 撤出暂存后这些文件转为未跟踪：随未跟踪文件一并删除。
            for item in report.files:
                if item.change_type in ("added", "renamed") and item.abs_path:
                    untracked.append(item.abs_path)
    if restore_paths:
        error = _restore_tracked_paths(
            [shutil.which("git") or "git", "restore", "--staged", "--worktree"],
            repo_root,
            restore_paths,
            timeout,
            runner=runner,
        )
        if error:
            failures.append("git restore 失败：{0}".format(error))
    if delete_untracked:
        failures.extend(_delete_untracked_files(untracked))
    return failures


def _svn_rollback_all(
    report: ChangeReport,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    delete_untracked: bool = True,
) -> List[str]:
    """svn：revert 被跟踪文件；可选删除未版本化新增文件。

    ``svn revert`` 对 added（svn add 过）条目只撤出版本控制，文件以未版本化
    状态留在工作副本——它在 BASE 中本不存在，delete_untracked 时应一并删除，
    否则「回滚全部」后 added 文件静默残留（与 git 侧 staged 新增同源缺陷）。
    """
    failures: List[str] = []
    wc_root = Path(report.repository_root or "")
    tracked = [item.path for item in report.files if not item.untracked]
    untracked = [item.abs_path for item in report.files if item.untracked]
    error = _restore_tracked_paths(
        [shutil.which("svn") or "svn", "revert"],
        wc_root,
        tracked,
        timeout,
        runner=runner,
    )
    if error:
        failures.append("svn revert 失败：{0}".format(error))
    elif delete_untracked:
        # revert 成功后 added 条目转为未版本化：追加到删除列表。
        for item in report.files:
            if item.change_type == "added" and not item.untracked and item.abs_path:
                untracked.append(item.abs_path)
    if delete_untracked:
        failures.extend(_delete_untracked_files(untracked))
    return failures


def rollback_all(
    report: ChangeReport,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    delete_untracked: bool = True,
) -> List[str]:
    """VCS 模式下回滚当前项目的全部未提交改动（改动面板「回滚全部」）。

    - git：``git restore --staged --worktree`` 恢复被跟踪文件到 HEAD（含
      staged/unstaged/rename），并删除未跟踪（新增）文件。
    - svn：``svn revert`` 恢复被跟踪文件，并删除未版本化文件。
    - local：无法回滚，返回说明。

    注意：本函数只处理报告内的文件（已按 project_root 过滤），不会触及
    同一仓库中其它文档项目的变更。返回失败路径/说明列表（空 = 全部成功）。
    """
    if report.source == "git":
        return _git_rollback_all(
            report, timeout=timeout, runner=runner, delete_untracked=delete_untracked
        )
    if report.source == "svn":
        return _svn_rollback_all(
            report, timeout=timeout, runner=runner, delete_untracked=delete_untracked
        )
    return ["当前项目不在版本控制内，无法执行版本控制回滚"]


def rollback_single_file(
    report: ChangeReport,
    rel_path: str,
    *,
    content_root: Path,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Optional[str]:
    """VCS 模式下回滚单个文件的改动。

    返回 None 表示成功；返回错误字符串表示失败。
    若项目不在版本控制内，返回错误说明供调用方回退本地快照。
    """
    if report.source not in ("git", "svn"):
        return "当前项目不在版本控制内"

    target_abs = (Path(content_root) / rel_path).resolve()
    repo_root = Path(report.repository_root or "")

    matched_item: Optional[ChangedFile] = None
    for item in report.files:
        if item.abs_path and Path(item.abs_path).resolve() == target_abs:
            matched_item = item
            break
        if item.old_path and (repo_root / item.old_path).resolve() == target_abs:
            matched_item = item
            break

    if report.source == "git":
        git_bin = shutil.which("git") or "git"
        if matched_item is None:
            # 文件未在 report 中直接匹配到，尝试按相对仓库路径直接 restore
            try:
                git_rel = target_abs.relative_to(repo_root).as_posix()
            except ValueError:
                return f"文件不在 Git 仓库内: {rel_path}"
            return _restore_tracked_paths(
                [git_bin, "restore", "--staged", "--worktree"],
                repo_root,
                [git_rel],
                timeout,
                runner=runner,
            )

        if matched_item.untracked:
            try:
                if target_abs.is_file() or target_abs.is_symlink():
                    target_abs.unlink()
                return None
            except OSError as exc:
                return f"删除未跟踪文件失败: {exc}"

        if matched_item.change_type == "renamed":
            err = _restore_tracked_paths(
                [git_bin, "rm", "--cached"],
                repo_root,
                [matched_item.path],
                timeout,
                runner=runner,
            )
            if err:
                return f"git rm --cached 失败: {err}"
            try:
                if target_abs.is_file() or target_abs.is_symlink():
                    target_abs.unlink()
            except OSError:
                pass
            if matched_item.old_path:
                return _restore_tracked_paths(
                    [git_bin, "restore", "--staged", "--worktree"],
                    repo_root,
                    [matched_item.old_path],
                    timeout,
                    runner=runner,
                )
            return None

        if matched_item.change_type == "added":
            if matched_item.staged:
                err = _restore_tracked_paths(
                    [git_bin, "rm", "--cached"],
                    repo_root,
                    [matched_item.path],
                    timeout,
                    runner=runner,
                )
                if err:
                    return f"git rm --cached 失败: {err}"
            try:
                if target_abs.is_file() or target_abs.is_symlink():
                    target_abs.unlink()
                return None
            except OSError as exc:
                return f"删除新增文件失败: {exc}"

        # modified 或 deleted
        return _restore_tracked_paths(
            [git_bin, "restore", "--staged", "--worktree"],
            repo_root,
            [matched_item.path],
            timeout,
            runner=runner,
        )

    if report.source == "svn":
        svn_bin = shutil.which("svn") or "svn"
        if matched_item is None:
            try:
                svn_rel = target_abs.relative_to(repo_root).as_posix()
            except ValueError:
                return f"文件不在 SVN 工作副本内: {rel_path}"
            return _restore_tracked_paths(
                [svn_bin, "revert"],
                repo_root,
                [svn_rel],
                timeout,
                runner=runner,
            )

        if matched_item.untracked:
            try:
                if target_abs.is_file() or target_abs.is_symlink():
                    target_abs.unlink()
                return None
            except OSError as exc:
                return f"删除未版本化文件失败: {exc}"

        err = _restore_tracked_paths(
            [svn_bin, "revert"],
            repo_root,
            [matched_item.path],
            timeout,
            runner=runner,
        )
        if err:
            return f"svn revert 失败: {err}"

        if matched_item.change_type == "added":
            try:
                if target_abs.is_file() or target_abs.is_symlink():
                    target_abs.unlink()
            except OSError:
                pass
        return None

    return "未知版本控制系统"


# ---------------------------------------------------------------------------
# 版本控制提交与拉取（改动面板「提交改动」/「拉取更新」）
# ---------------------------------------------------------------------------


def _run_vcs_command(
    command: Sequence[str],
    cwd: Path,
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Optional[str]:
    """执行单条版本控制命令；成功返回 None，失败返回错误文本。"""
    try:
        proc = _run(list(command), cwd=cwd, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)[:200]
    if proc.returncode != 0:
        return _decode(proc.stderr)[:300]
    return None


def _git_commit_all(
    report: ChangeReport,
    message: str,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> List[str]:
    """git：暂存并提交项目内全部未提交改动（新增/修改/删除/重命名）。

    提交范围 = 报告内变更文件（``git add -A -- <paths>`` 后
    ``git commit -m <msg> -- <paths>``），不会把同一仓库中其它文档项目的
    改动、也不会把 .state 等应用内部目录一并提交——与检测/回滚的
    Project Context 隔离一致。
    """
    failures: List[str] = []
    root_text = (report.repository_root or "").strip()
    if not root_text:
        return ["Git 仓库根不可用"]
    repo_root = Path(root_text)
    if not repo_root.is_dir():
        return ["Git 仓库根不可用"]
    message = (message or "").strip()
    if not message:
        return ["提交信息不能为空"]
    # 提交范围 = 报告内变更文件（已按 project_root 过滤并排除 .state 等
    # 内部目录），含重命名旧路径；绝不用整项目目录做 pathspec，否则会把
    # .state/ 等应用状态一并提交。
    paths: List[str] = []
    for item in report.files:
        if item.path not in paths:
            paths.append(item.path)
        if item.old_path and item.old_path not in paths:
            paths.append(item.old_path)
    if not paths:
        return ["当前项目没有可提交的改动"]
    paths.sort()
    git = shutil.which("git") or "git"
    error = _run_vcs_command(
        [git, "add", "-A", "--"] + paths, repo_root, timeout, runner=runner
    )
    if error:
        failures.append("git add 失败：{0}".format(error))
        return failures
    error = _run_vcs_command(
        [git, "commit", "-m", message, "--"] + paths,
        repo_root,
        timeout,
        runner=runner,
    )
    if error:
        failures.append("git commit 失败：{0}".format(error))
    return failures


def _svn_commit_all(
    report: ChangeReport,
    message: str,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> List[str]:
    """svn：登记新增/删除后提交项目内全部未提交改动。

    SVN 不会自动登记未版本化新增与磁盘删除：新增文件先 ``svn add``、
    已删除文件先 ``svn rm``，再 ``svn commit`` 限定项目路径提交。
    """
    failures: List[str] = []
    root_text = (report.repository_root or "").strip()
    if not root_text:
        return ["SVN 工作副本根不可用"]
    wc_root = Path(root_text)
    if not wc_root.is_dir():
        return ["SVN 工作副本根不可用"]
    message = (message or "").strip()
    if not message:
        return ["提交信息不能为空"]
    svn = shutil.which("svn") or "svn"
    for item in report.files:
        if item.untracked:
            error = _run_vcs_command(
                [svn, "add", "--parents", "--force", item.path],
                wc_root,
                timeout,
                runner=runner,
            )
            if error:
                failures.append("svn add 失败（{0}）：{1}".format(item.path, error))
        elif item.change_type == "deleted":
            error = _run_vcs_command(
                [svn, "rm", "--force", item.path],
                wc_root,
                timeout,
                runner=runner,
            )
            if error:
                failures.append("svn rm 失败（{0}）：{1}".format(item.path, error))
    if failures:
        return failures
    # 提交目标 = 报告内变更文件（已排除 .state 等内部目录），避免把
    # 应用状态一并提交；无文件时报错返回。
    paths = sorted(item.path for item in report.files)
    if not paths:
        return ["当前项目没有可提交的改动"]
    error = _run_vcs_command(
        [svn, "commit", "-m", message, "--"] + paths,
        wc_root,
        timeout,
        runner=runner,
    )
    if error:
        failures.append("svn commit 失败：{0}".format(error))
    return failures


def commit_all(
    report: ChangeReport,
    message: str,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> List[str]:
    """VCS 模式下提交当前项目的全部未提交改动（改动面板「提交改动」）。

    - git：``git add -A``（限定项目路径）后 ``git commit``（限定项目路径）。
    - svn：未版本化新增 ``svn add``、删除 ``svn rm``，再 ``svn commit``。
    - local：无法提交，返回说明。

    只处理报告内的文件（已按 project_root 过滤），不波及同一仓库中其它
    文档项目。返回失败说明列表（空 = 全部成功）。
    """
    if report.source == "git":
        return _git_commit_all(report, message, timeout=timeout, runner=runner)
    if report.source == "svn":
        return _svn_commit_all(report, message, timeout=timeout, runner=runner)
    return ["当前项目不在版本控制内，无法提交"]


@dataclass(frozen=True)
class PullResult:
    """一次拉取的结果（改动面板「拉取更新」的反馈）。

    - ``ok``：命令是否成功。git 合并冲突时 pull 返回非零，视为失败；
      svn update 冲突不改变退出码，ok 仍为 True 但 ``conflicts`` 非空。
    - ``summary``：人类可读摘要（更新了 N 个文件 / 已是最新版本）。
    - ``changed_files``：拉取带入的文件（相对仓库根）。
    - ``conflicts``：合并/更新冲突文件（需用户手工解决）。
    - ``error``：失败原因（含命令输出文本）。
    """

    ok: bool
    summary: str
    changed_files: Tuple[str, ...] = ()
    conflicts: Tuple[str, ...] = ()
    error: Optional[str] = None


def _git_unmerged_paths(
    repo_root: Path,
    git: str,
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]],
) -> Tuple[str, ...]:
    """冲突后列出未合并路径（``git ls-files -u`` 各 stage 去重）。"""
    try:
        proc = _run(
            [git, "ls-files", "-u"], cwd=repo_root, timeout=timeout, runner=runner
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode != 0:
        return ()
    paths = sorted(
        {
            line.split("\t", 1)[1]
            for line in _decode(proc.stdout).splitlines()
            if "\t" in line
        }
    )
    return tuple(paths)


def _mentions_no_upstream(lowered: str, output: str) -> bool:
    """git 是否在说「当前分支没有上游分支」。"""
    return (
        "no tracking information" in lowered
        or "no upstream" in lowered
        or "has no upstream branch" in lowered
        or "没有跟踪信息" in output
        or "尚未配置上游" in output
    )


def _git_pull_changes(
    report: ChangeReport,
    *,
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]],
    ff_only: bool = False,
) -> PullResult:
    """git：执行 git pull，对比拉取前后 HEAD 统计带入文件；冲突时列未合并路径。"""
    repo_root = Path((report.repository_root or "").strip())
    git = shutil.which("git") or "git"
    # 后台线程没有终端：必须显式关闭交互式凭据提示，否则凭据管理器弹窗会把
    # 拉取拖到超时，用户只看到"拉取失败"。认证问题应立即返回可读原因。
    git_env = dict(os.environ)
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    git_env["GCM_INTERACTIVE"] = "never"
    git_env["GIT_ASKPASS"] = git_env.get("GIT_ASKPASS") or "echo"

    def run_capture(args: Sequence[str]):
        try:
            return _run(
                [git] + list(args),
                cwd=repo_root,
                timeout=timeout,
                runner=runner,
                env=git_env,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    pre: Optional[str] = None
    proc = run_capture(["rev-parse", "HEAD"])
    if proc is not None and proc.returncode == 0:
        pre = _decode(proc.stdout).strip() or None

    proc = run_capture(["pull", "--ff-only"] if ff_only else ["pull"])
    if proc is None:
        return PullResult(ok=False, summary="", error="git pull 执行失败")
    output = (_decode(proc.stdout) + _decode(proc.stderr)).strip()
    if proc.returncode != 0 and not ff_only:
        # 当本地存在未提交修改导致 pull 被拒绝时，尝试带 --autostash 重新拉取
        is_untracked = (
            "untracked working tree files would be overwritten" in output
            or "未跟踪的工作区文件将被覆盖" in output
            or "未跟踪的文件将被覆盖" in output
        )
        is_dirty_worktree = (
            "would be overwritten by merge" in output
            or "stash them before you merge" in output
            or "将因合并而覆盖" in output
            or "合并前暂存" in output
            or "在合并前暂存" in output
            or "本地修改将被合并操作覆盖" in output
        ) and not is_untracked
        if is_dirty_worktree:
            proc_stash = run_capture(["pull", "--autostash"])
            if proc_stash is not None:
                stash_output = (_decode(proc_stash.stdout) + _decode(proc_stash.stderr)).strip()
                if proc_stash.returncode == 0:
                    proc = proc_stash
                    output = stash_output
                elif "unknown switch" not in stash_output.lower() and "unknown option" not in stash_output.lower():
                    proc = proc_stash
                    output = stash_output

    if proc.returncode != 0 and not ff_only:
        # 没有配置上游分支（新分支/克隆后改名）时，显式指定远端与分支再试一次，
        # 而不是把 git 的 "no tracking information" 直接甩给用户。
        if _mentions_no_upstream(output.lower(), output):
            proc_branch = run_capture(["rev-parse", "--abbrev-ref", "HEAD"])
            branch = ""
            if proc_branch is not None and proc_branch.returncode == 0:
                branch = _decode(proc_branch.stdout).strip()
            if branch and branch != "HEAD":
                retried = run_capture(["pull", "origin", branch])
                if retried is not None and retried.returncode == 0:
                    proc = retried
                    output = (
                        _decode(retried.stdout) + _decode(retried.stderr)
                    ).strip()

    if proc.returncode != 0:
        conflicts = _git_unmerged_paths(repo_root, git, timeout, runner)
        # 重新根据最终 output 综合判定（兼容中英文 Git 诊断信息）
        is_untracked_conflict = (
            "untracked working tree files would be overwritten" in output
            or "未跟踪的工作区文件将被覆盖" in output
            or "未跟踪的文件将被覆盖" in output
        )
        is_dirty_conflict = (
            "would be overwritten by merge" in output
            or "stash them before you merge" in output
            or "将因合并而覆盖" in output
            or "合并前暂存" in output
            or "在合并前暂存" in output
            or "本地修改将被合并操作覆盖" in output
        )
        is_no_upstream = _mentions_no_upstream(output.lower(), output)
        is_diverged = (
            "need to specify how to reconcile divergent branches" in output.lower()
            or "not possible to fast-forward" in output.lower()
            or "non-fast-forward" in output.lower()
            or "fetch first" in output.lower()
            or "cannot fast-forward" in output.lower()
            or "需要指定如何协调" in output
            or "无法快进" in output
        )
        is_auth = (
            "authentication failed" in output.lower()
            or "could not read username" in output.lower()
            or "could not read password" in output.lower()
            or "terminal prompts disabled" in output.lower()
            or "permission denied (publickey)" in output.lower()
            or "身份验证失败" in output
            or "鉴权失败" in output
        )
        if is_untracked_conflict:
            error = (
                "本地存在未跟踪的新增文件与远端冲突，导致拉取被中止。\n"
                "建议先暂存（包含未跟踪文件）或删除/移动这些本地文件后再拉取。\n\n"
                "Git 详细输出：\n{0}".format(output)
            )
        elif is_no_upstream:
            error = (
                "git pull 失败：当前分支没有配置上游分支（upstream）。\n"
                "请在 Git 菜单为该分支指定远端跟踪分支，或在终端执行：\n"
                "  git branch --set-upstream-to=<remote>/<branch>\n\n"
                "Git 详细输出：\n{0}".format(output)
            )
        elif is_diverged:
            error = (
                "git pull 失败：本地与远端已分叉（双方各有新提交），不能直接快进。\n"
                "请先在「Git」菜单选择变基拉取（git pull --rebase），或先合并再推送；"
                "不要在分叉状态下反复拉取。\n\n"
                "Git 详细输出：\n{0}".format(output)
            )
        elif is_auth:
            error = (
                "git pull 失败：需要重新登录 Git 凭据（工具不会弹出凭据窗口）。\n"
                "请在终端执行一次 git pull 完成登录，然后回到工具重试。\n\n"
                "Git 详细输出：\n{0}".format(output)
            )
        elif is_dirty_conflict:
            error = (
                "本地存在未提交的改动与远端冲突，导致拉取被中止。\n"
                "建议先点击「暂存改动 (Stash)」或提交本地修改后再拉取。\n\n"
                "Git 详细输出：\n{0}".format(output)
            )
        else:
            error = (
                "git pull 失败：{0}".format(output)
                if output
                else "git pull 失败：退出码 {0}。".format(proc.returncode)
            )
        return PullResult(ok=False, summary="", conflicts=conflicts, error=error)

    # 当 proc.returncode == 0 时，检查是否有未合并的冲突（例如 autostash pop 产生冲突）
    conflicts = _git_unmerged_paths(repo_root, git, timeout, runner)

    post: Optional[str] = None
    proc2 = run_capture(["rev-parse", "HEAD"])
    if proc2 is not None and proc2.returncode == 0:
        post = _decode(proc2.stdout).strip() or None

    changed: List[str] = []
    if pre and post and pre != post:
        proc3 = run_capture(["diff", "--name-only", pre, post])
        if proc3 is not None and proc3.returncode == 0:
            changed = [
                line.strip()
                for line in _decode(proc3.stdout).splitlines()
                if line.strip()
            ]
    summary = "已是最新版本" if not changed else "更新了 {0} 个文件".format(len(changed))
    if conflicts:
        summary += "（本地改动与远端冲突，存在 {0} 处文件冲突需手工解决）".format(len(conflicts))
    elif "Applying autostash resulted in conflicts" in output or "safe in the stash" in output:
        summary += "（本地暂存改动与远端冲突，已安全保存至 Stash，可通过 Git 菜单解决冲突）"
    return PullResult(ok=True, summary=summary, conflicts=conflicts, changed_files=tuple(changed))


def _svn_pull_changes(
    report: ChangeReport,
    *,
    timeout: float,
    runner: Optional[Callable[..., subprocess.CompletedProcess]],
) -> PullResult:
    """svn：执行 svn update 并解析输出（U/A/D/G/E 为变更，C 为冲突）。"""
    wc_root = Path((report.repository_root or "").strip())
    svn = shutil.which("svn") or "svn"
    try:
        proc = _run([svn, "update"], cwd=wc_root, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError):
        return PullResult(ok=False, summary="", error="svn update 执行失败")
    output = (_decode(proc.stdout) + _decode(proc.stderr)).strip()
    if proc.returncode != 0:
        error = (
            "svn update 失败：{0}".format(output)
            if output
            else "svn update 失败（退出码 {0}）".format(proc.returncode)
        )
        return PullResult(ok=False, summary="", error=error)

    changed: List[str] = []
    conflicts: List[str] = []
    in_summary = False
    revision: Optional[str] = None
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("Summary of conflicts"):
            in_summary = True
            continue
        if line.startswith("C "):
            conflicts.append(line[2:].strip())
        elif not in_summary and line.startswith(("U ", "A ", "D ", "G ", "E ")):
            changed.append(line[2:].strip())
        if line.startswith("Updated to revision") or line.startswith("At revision"):
            revision = line.rsplit(" ", 1)[-1].strip(".")
    if changed or conflicts:
        parts = []
        if changed:
            parts.append("{0} 个文件更新".format(len(changed)))
        if conflicts:
            parts.append("{0} 个冲突".format(len(conflicts)))
        summary = "，".join(parts)
        if revision:
            summary = "{0}（r{1}）".format(summary, revision)
    else:
        summary = "已是最新版本"
        if revision:
            summary = "{0}（r{1}）".format(summary, revision)
    return PullResult(
        ok=True,
        summary=summary,
        changed_files=tuple(changed),
        conflicts=tuple(conflicts),
    )


def pull_changes(
    report: ChangeReport,
    *,
    timeout: float = 120.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    ff_only: bool = False,
) -> PullResult:
    """VCS 模式下拉取远端最新变更（改动面板「拉取更新」）。

    - git：``git pull``（仓库级操作），对比拉取前后 HEAD 统计带入文件；
      合并冲突时返回 ``ok=False`` 并附未合并路径清单。
    - svn：``svn update``（工作副本级操作），解析输出统计 U/A/D/G/E 变更
      与 C 冲突文件。
    - local：无法拉取，返回 ``ok=False``。

    返回 ``PullResult``，面板据此展示成功摘要、变更数量与冲突文件。
    """
    if report.source == "git":
        verb = "git pull"
    elif report.source == "svn":
        verb = "svn update"
    else:
        return PullResult(ok=False, summary="", error="当前项目不在版本控制内，无法拉取")
    root_text = (report.repository_root or "").strip()
    if not root_text:
        return PullResult(ok=False, summary="", error="{0}：仓库根不可用".format(verb))
    root = Path(root_text)
    if not root.is_dir():
        return PullResult(ok=False, summary="", error="{0}：仓库根不可用".format(verb))
    if report.source == "git":
        return _git_pull_changes(report, timeout=timeout, runner=runner, ff_only=ff_only)
    return _svn_pull_changes(report, timeout=timeout, runner=runner)


# ---------------------------------------------------------------------------
# Git 分支管理与推送/暂存实现
# ---------------------------------------------------------------------------


def list_git_branches(
    repo_root: Path,
    *,
    timeout: float = 10.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    uncommitted_count: int = 0,
) -> Tuple[List[GitBranch], Optional[str]]:
    """列出仓库内的 Git 分支（本地分支 + 远程分支），并标注当前分支。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    if runner is None and shutil.which(git) is None:
        return [], "git 命令不可用"

    # 1. 获取当前分支名
    current_branch = ""
    try:
        proc = _run([git, "symbolic-ref", "--short", "HEAD"], cwd=repo_root, timeout=timeout, runner=runner)
        if proc.returncode == 0:
            current_branch = _decode(proc.stdout).strip()
        else:
            proc_head = _run([git, "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout=timeout, runner=runner)
            if proc_head.returncode == 0:
                current_branch = _decode(proc_head.stdout).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)[:200]

    branches: List[GitBranch] = []
    seen_names = set()

    # 2. 本地分支 (refs/heads)
    try:
        proc = _run(
            [git, "for-each-ref", "--format=%(refname:short)|%(HEAD)|%(upstream:short)|%(upstream:track,nobracket)", "refs/heads"],
            cwd=repo_root,
            timeout=timeout,
            runner=runner,
        )
        if proc.returncode == 0:
            import re
            lines = _decode(proc.stdout).splitlines()
            for line in lines:
                parts = line.strip().split("|")
                if not parts or not parts[0]:
                    continue
                name = parts[0]
                is_head = (len(parts) > 1 and parts[1] == "*") or (name == current_branch)
                upstream = parts[2] if len(parts) > 2 and parts[2] else None
                track = parts[3] if len(parts) > 3 and parts[3] else ""
                ahead_count = 0
                behind_count = 0
                if track:
                    m_ahead = re.search(r"ahead (\d+)", track)
                    if m_ahead:
                        ahead_count = int(m_ahead.group(1))
                    m_behind = re.search(r"behind (\d+)", track)
                    if m_behind:
                        behind_count = int(m_behind.group(1))
                seen_names.add(name)
                branches.append(
                    GitBranch(
                        name=name,
                        is_current=is_head,
                        is_remote=False,
                        upstream=upstream,
                        uncommitted_count=uncommitted_count if is_head else 0,
                        ahead_count=ahead_count,
                        behind_count=behind_count,
                    )
                )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)[:200]

    # 若还没有任何分支标记为 is_current（例如初始仓库、或处于游离头指针/Tag 状态）
    if not any(b.is_current for b in branches):
        detached_name = ""
        if current_branch == "HEAD":
            # 尝试获取短 commit hash 或 tag 标签
            try:
                proc_tag = _run(
                    [git, "describe", "--tags", "--exact-match"],
                    cwd=repo_root,
                    timeout=timeout,
                    runner=runner,
                )
                if proc_tag.returncode == 0 and _decode(proc_tag.stdout).strip():
                    detached_name = f"HEAD (tag: {_decode(proc_tag.stdout).strip()})"
                else:
                    proc_sha = _run(
                        [git, "rev-parse", "--short", "HEAD"],
                        cwd=repo_root,
                        timeout=timeout,
                        runner=runner,
                    )
                    if proc_sha.returncode == 0 and _decode(proc_sha.stdout).strip():
                        detached_name = f"HEAD ({_decode(proc_sha.stdout).strip()})"
                    else:
                        detached_name = "HEAD (detached)"
            except (OSError, subprocess.SubprocessError):
                detached_name = "HEAD (detached)"
        elif current_branch:
            detached_name = current_branch

        if detached_name:
            branches.append(
                GitBranch(
                    name=detached_name,
                    is_current=True,
                    is_remote=False,
                    upstream=None,
                    uncommitted_count=uncommitted_count,
                )
            )
            seen_names.add(detached_name)

    # 3. 远程分支 (refs/remotes)
    try:
        proc_remotes = _run(
            [git, "for-each-ref", "--format=%(refname)|%(refname:short)", "refs/remotes"],
            cwd=repo_root,
            timeout=timeout,
            runner=runner,
        )
        if proc_remotes.returncode == 0:
            for line in _decode(proc_remotes.stdout).splitlines():
                full_ref, _, name = line.strip().partition("|")
                name = name.strip() or full_ref.strip()
                # 排除 HEAD 符号引用（例如 refs/remotes/origin/HEAD，其短名为 origin，容易被误当成分支）
                if not name or full_ref.endswith("/HEAD") or name.endswith("/HEAD") or "/" not in name:
                    continue
                if name not in seen_names:
                    seen_names.add(name)
                    branches.append(
                        GitBranch(
                            name=name,
                            is_current=False,
                            is_remote=True,
                            upstream=None,
                            uncommitted_count=0,
                        )
                    )
    except (OSError, subprocess.SubprocessError):
        pass

    # 当前分支排在最前，其余本地分支在前、远程分支在后，字母升序
    branches.sort(key=lambda b: (not b.is_current, b.is_remote, b.name.lower()))
    return branches, None


def switch_git_branch(
    repo_root: Path,
    branch_name: str,
    *,
    create: bool = False,
    base_branch: Optional[str] = None,
    force: bool = False,
    track: bool = False,
    exact_local: bool = False,
    timeout: float = 30.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """切换或新建并切换 Git 分支。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    branch_name = branch_name.strip()
    if not branch_name:
        return False, "分支名不能为空"

    # 分支名安全性校验
    if any(ch in branch_name for ch in " ~^:?*[\\]"):
        return False, "分支名包含非法字符"
    if ".." in branch_name or branch_name.startswith(("/", "-")) or branch_name.endswith("/") or branch_name.endswith(".lock"):
        return False, "分支名格式不合法"

    if create:
        cmd = [git, "checkout", "-b", branch_name]
        if track:
            if not base_branch or not base_branch.startswith("refs/remotes/"):
                return False, "远端跟踪目标必须使用完整引用"
            cmd.append("--track")
        if base_branch:
            cmd.append(base_branch)
    else:
        target = branch_name
        # 兼容远端分支短名切换（如 origin/feature -> feature），触发 Git 自动建立跟踪分支
        if not exact_local and "/" in target and not target.startswith("."):
            parts = target.split("/")
            if len(parts) >= 2:
                proc_r = _run([git, "remote"], cwd=repo_root, timeout=5.0, runner=runner)
                remotes = set(_decode(proc_r.stdout).split()) if proc_r.returncode == 0 else {"origin"}
                if parts[0] in remotes:
                    target = "/".join(parts[1:])
        cmd = [git, "checkout"]
        if exact_local:
            cmd.append("--no-guess")
        if force:
            cmd.append("-f")
        cmd.append(target)
        if exact_local:
            cmd.append("--")

    try:
        proc = _run(cmd, cwd=repo_root, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]

    if proc.returncode != 0:
        err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
        return False, err or "切换分支失败"
    return True, None


def git_stash_save(
    repo_root: Path,
    message: str = "",
    *,
    include_untracked: bool = False,
    timeout: float = 30.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """暂存当前未提交改动。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    cmd = [git, "stash", "push"]
    if include_untracked:
        cmd.append("-u")
    if message:
        cmd.extend(["-m", message])
    try:
        proc = _run(cmd, cwd=repo_root, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]
    if proc.returncode != 0:
        err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
        if "initial commit yet" in err.lower() or "尚未有初始提交" in err or "没有初始提交" in err:
            return False, "当前仓库尚未创建初始提交，无法使用暂存功能。"
        return False, err or "暂存改动失败"
    output = (_decode(proc.stdout) + _decode(proc.stderr)).strip()
    if "No local changes to save" in output or "没有要保存的本地修改" in output:
        return False, "当前工作区没有需要暂存的改动。"
    return True, None


def git_stash_pop(
    repo_root: Path,
    *,
    timeout: float = 30.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """恢复最近一次暂存的改动。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    try:
        proc = _run([git, "stash", "pop"], cwd=repo_root, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]
    if proc.returncode != 0:
        err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
        if "initial commit yet" in err.lower() or "尚未有初始提交" in err or "没有初始提交" in err:
            return False, "当前仓库尚未创建初始提交，无法使用暂存功能。"
        if "No stash entries found" in err or "No stash found" in err or "没有找到 stash" in err or "未找到 stash" in err:
            return False, "当前没有可恢复的暂存改动（暂存区为空）。"
        return False, err or "恢复暂存改动失败"
    return True, None


def fetch_git_remotes(
    repo_root: Path,
    *,
    remote: str = "",
    prune: bool = True,
    timeout: float = 30.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """执行 git fetch 同步远端分支信息。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    cmd = [git, "fetch"]
    if prune:
        cmd.append("--prune")
    if remote:
        cmd.append(remote)
    try:
        proc = _run(cmd, cwd=repo_root, timeout=timeout, runner=runner)
        if proc.returncode != 0:
            err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
            return False, err or "git fetch 失败"
        return True, None
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]


def delete_git_branch(
    repo_root: Path,
    branch_name: str,
    *,
    force: bool = False,
    timeout: float = 15.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """删除本地 Git 分支。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    branch_name = branch_name.strip()
    if not branch_name:
        return False, "分支名不能为空"
    flag = "-D" if force else "-d"
    try:
        proc = _run([git, "branch", flag, branch_name], cwd=repo_root, timeout=timeout, runner=runner)
        if proc.returncode != 0:
            err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
            return False, err or "删除分支失败"
        return True, None
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]


def rename_git_branch(
    repo_root: Path,
    old_name: str,
    new_name: str,
    *,
    timeout: float = 15.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Tuple[bool, Optional[str]]:
    """重命名本地 Git 分支。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"
    old_name = old_name.strip()
    new_name = new_name.strip()
    if not old_name or not new_name:
        return False, "分支名不能为空"
    try:
        proc = _run([git, "branch", "-m", old_name, new_name], cwd=repo_root, timeout=timeout, runner=runner)
        if proc.returncode != 0:
            err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
            return False, err or "重命名分支失败"
        return True, None
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]


def inspect_git_sync_state(
    repo_root: Path,
    *,
    drafts_count: int = 0,
    timeout: float = 10.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> GitSyncState:
    """检查 Git 工作树的当前分支、上游跟踪、领先/落后提交数以及未提交改动。"""
    repo_root = Path(repo_root).resolve()
    git = shutil.which("git") or "git"

    branch = ""
    detached = False
    try:
        proc_br = _run([git, "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout=timeout, runner=runner)
        if proc_br.returncode == 0:
            branch = _decode(proc_br.stdout).strip()
    except (OSError, subprocess.SubprocessError):
        branch = ""
    if not branch or branch == "HEAD":
        detached = True
        branch = "HEAD (detached)"

    upstream: Optional[str] = None
    if not detached:
        try:
            proc_u = _run(
                [git, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                cwd=repo_root,
                timeout=timeout,
                runner=runner,
            )
            if proc_u.returncode == 0:
                val = _decode(proc_u.stdout).strip()
                if val:
                    upstream = val
        except (OSError, subprocess.SubprocessError):
            upstream = None

    remote = "origin"
    if upstream and "/" in upstream:
        remote = upstream.split("/", 1)[0]
    else:
        try:
            proc_r = _run([git, "remote"], cwd=repo_root, timeout=timeout, runner=runner)
            if proc_r.returncode == 0:
                remotes = [ln.strip() for ln in _decode(proc_r.stdout).splitlines() if ln.strip()]
                if remotes and "origin" not in remotes:
                    remote = remotes[0]
        except (OSError, subprocess.SubprocessError):
            pass

    ahead = 0
    behind = 0
    if upstream and not detached:
        try:
            proc_cnt = _run(
                [git, "rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
                cwd=repo_root,
                timeout=timeout,
                runner=runner,
            )
            if proc_cnt.returncode == 0:
                parts = _decode(proc_cnt.stdout).strip().split()
                if len(parts) == 2:
                    ahead = int(parts[0])
                    behind = int(parts[1])
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    changed_files: List[str] = []
    try:
        proc_st = _run(
            [git, "status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=repo_root,
            timeout=timeout,
            runner=runner,
        )
        if proc_st.returncode == 0:
            for rel_path in sorted(parse_git_status_z(proc_st.stdout).keys()):
                if not _is_internal_state_path(rel_path):
                    changed_files.append(rel_path)
    except (OSError, subprocess.SubprocessError):
        pass

    if detached:
        status = "detached"
    elif not upstream:
        status = "no-upstream"
    elif drafts_count > 0 or changed_files:
        status = "dirty-worktree"
    elif ahead > 0 and behind > 0:
        status = "diverged"
    elif behind > 0:
        status = "fast-forwardable"
    elif ahead > 0:
        status = "ahead-only"
    else:
        status = "up-to-date"

    return GitSyncState(
        branch=branch,
        detached=detached,
        upstream=upstream,
        remote=remote,
        ahead=ahead,
        behind=behind,
        worktree_changed_files=tuple(changed_files),
        drafts_count=max(0, int(drafts_count)),
        status=status,
    )


def push_changes(
    report: ChangeReport,
    *,
    remote: Optional[str] = None,
    branch: Optional[str] = None,
    timeout: float = 120.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> PushResult:
    """执行 git push，将当前分支推送到远端仓库。"""
    if report.source != "git":
        return PushResult(ok=False, error="当前项目不在 Git 版本控制内，无法推送")
    root_text = (report.repository_root or "").strip()
    if not root_text:
        return PushResult(ok=False, error="Git 仓库根不可用")
    repo_root = Path(root_text)
    if not repo_root.is_dir():
        return PushResult(ok=False, error="Git 仓库根不可用")

    git = shutil.which("git") or "git"

    # 获取当前分支
    current_branch = branch
    if not current_branch:
        proc_br = _run([git, "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout=10.0, runner=runner)
        if proc_br.returncode == 0:
            current_branch = _decode(proc_br.stdout).strip()
        else:
            return PushResult(ok=False, error="无法确定当前 Git 分支")

    if not current_branch or current_branch == "HEAD" or current_branch.startswith("HEAD ("):
        return PushResult(ok=False, error="当前处于游离头指针状态 (Detached HEAD)，无法直接推送，请先创建或切换到具体分支")

    # 检查是否已设置 upstream，未显式传 remote 时优先使用上游远端
    has_upstream = False
    upstream_name = ""
    proc_u = _run([git, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd=repo_root, timeout=10.0, runner=runner)
    if proc_u.returncode == 0 and _decode(proc_u.stdout).strip():
        has_upstream = True
        upstream_name = _decode(proc_u.stdout).strip()

    target_remote = (remote or "").strip()
    if not target_remote:
        if upstream_name and "/" in upstream_name:
            target_remote = upstream_name.split("/", 1)[0]
        else:
            target_remote = "origin"

    if not has_upstream:
        cmd = [git, "push", "-u", target_remote, current_branch]
    else:
        cmd = [git, "push", target_remote, current_branch]

    try:
        proc = _run(cmd, cwd=repo_root, timeout=timeout, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return PushResult(ok=False, error=str(exc)[:200])

    if proc.returncode != 0:
        err = _decode(proc.stderr).strip() or _decode(proc.stdout).strip()
        return PushResult(ok=False, error="git push 失败：{0}".format(err))

    return PushResult(ok=True, summary="已成功推送至远端 ({0}/{1})".format(target_remote, current_branch))


def commit_files(
    report: ChangeReport,
    files: Sequence[str],
    message: str,
    *,
    timeout: float = 60.0,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> List[str]:
    """按指定文件列表提交（支持按勾选文件进行提交）。"""
    failures: List[str] = []
    root_text = (report.repository_root or "").strip()
    if not root_text:
        return ["仓库根不可用"]
    repo_root = Path(root_text).resolve()
    if not repo_root.is_dir():
        return ["仓库根不可用"]
    if report.source not in ("git", "svn"):
        return ["当前项目不在版本控制内，无法提交"]
    message = (message or "").strip()
    if not message:
        return ["提交信息不能为空"]
    if not files:
        return ["未选择要提交的文件"]

    proj_root = Path(report.project_root).resolve() if report.project_root else repo_root

    # 构建目标匹配集（支持相对 content_root/project_root/repo_root 及绝对路径）
    target_abs_set = set()
    target_norm_set = set()
    for f in files:
        f_clean = str(f).strip()
        if not f_clean:
            continue
        f_norm = f_clean.replace("\\", "/").strip("/")
        target_norm_set.add(f_norm)

        f_path = Path(f_clean)
        if f_path.is_absolute():
            try:
                target_abs_set.add(f_path.resolve())
            except Exception:
                pass
        else:
            for base in (proj_root / "content", proj_root, repo_root):
                try:
                    target_abs_set.add((base / f_clean).resolve())
                except Exception:
                    pass

    # 匹配所选文件在 report 中的实际仓库相对路径 (item.path)
    paths: List[str] = []
    matched_target_files = set()
    for item in report.files:
        item_path_norm = item.path.replace("\\", "/").strip("/")
        item_abs = None
        if item.abs_path:
            try:
                item_abs = Path(item.abs_path).resolve()
            except Exception:
                pass
        if item_abs is None:
            try:
                item_abs = (repo_root / item.path).resolve()
            except Exception:
                pass

        matched = False
        if item_abs is not None and item_abs in target_abs_set:
            matched = True
        elif item_path_norm in target_norm_set:
            matched = True
        elif any(item_path_norm.endswith("/" + t) or item_path_norm == t for t in target_norm_set):
            matched = True

        if matched:
            if item.path not in paths:
                paths.append(item.path)
            if item.old_path and item.old_path not in paths:
                paths.append(item.old_path)
            for f in files:
                f_norm = str(f).replace("\\", "/").strip("/")
                f_abs = (proj_root / f).resolve()
                if item_abs == f_abs or item_path_norm == f_norm or item_path_norm.endswith("/" + f_norm):
                    matched_target_files.add(f)

    # 补充未在 report.files 中直接匹配到的文件（例如外部传入但 report 缓存未及时包含的新增/未跟踪文件）
    for f in files:
        if f in matched_target_files:
            continue
        f_p = Path(f)
        cand_abs = None
        if f_p.is_absolute():
            cand_abs = f_p.resolve()
        else:
            for base in (proj_root / "content", proj_root, repo_root):
                cand = (base / f).resolve()
                if cand.exists():
                    cand_abs = cand
                    break
            if cand_abs is None:
                cand_abs = (repo_root / f).resolve()

        try:
            rel = str(cand_abs.relative_to(repo_root)).replace("\\", "/")
            if rel not in paths:
                paths.append(rel)
        except ValueError:
            rel = str(f).replace("\\", "/")
            if rel not in paths:
                paths.append(rel)

    paths = [p_item for p_item in paths if not _is_internal_state_path(p_item)]
    if not paths:
        return ["没有可提交的文档文件（应用状态目录已自动排除）"]

    paths.sort()
    if report.source == "svn":
        svn = shutil.which("svn") or "svn"
        for item in report.files:
            if item.path in paths:
                if item.untracked:
                    error = _run_vcs_command(
                        [svn, "add", "--parents", "--force", item.path],
                        repo_root,
                        timeout,
                        runner=runner,
                    )
                    if error:
                        failures.append("svn add 失败（{0}）：{1}".format(item.path, error))
                elif item.change_type == "deleted":
                    error = _run_vcs_command(
                        [svn, "rm", "--force", item.path],
                        repo_root,
                        timeout,
                        runner=runner,
                    )
                    if error:
                        failures.append("svn rm 失败（{0}）：{1}".format(item.path, error))
        if failures:
            return failures
        error = _run_vcs_command(
            [svn, "commit", "-m", message, "--"] + paths,
            repo_root,
            timeout,
            runner=runner,
        )
        if error:
            failures.append("svn commit 失败：{0}".format(error))
        return failures

    git = shutil.which("git") or "git"
    error = _run_vcs_command([git, "add", "-A", "--"] + paths, repo_root, timeout, runner=runner)
    if error:
        failures.append("git add 失败：{0}".format(error))
        return failures
    error = _run_vcs_command([git, "commit", "--only", "-m", message, "--"] + paths, repo_root, timeout, runner=runner)
    if error:
        failures.append("git commit 失败：{0}".format(error))
    return failures


def git_review_texts(repo: Path, root: Path):
    """固定提交后按对象 ID 批读本项目章节，避免逐章启动 Git。"""
    repo = Path(repo).resolve()
    root = Path(root).resolve()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def git(*args, data=None):
        return subprocess.run(["git", *args], cwd=repo, input=data, capture_output=True,
                              timeout=20, check=True, creationflags=flags).stdout

    from .index import KNOWN_DOCUMENT_TYPES, MD_SUFFIXES
    head = git("rev-parse", "--verify", "HEAD").strip().decode("ascii")
    prefix = root.relative_to(repo).as_posix()
    tree = git("--literal-pathspecs", "ls-tree", "-rz", head, "--", prefix)
    objects = {}
    typed = any((root / name).is_dir() for name in KNOWN_DOCUMENT_TYPES)
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        info, name = entry.split(b"\t", 1)
        path = Path(name.decode("utf-8")).relative_to(prefix)
        if not info.startswith(b"100") or path.suffix.lower() not in MD_SUFFIXES:
            continue
        if typed and path.parts[0] not in KNOWN_DOCUMENT_TYPES:
            continue
        if any(s.startswith('.') or s in ('output', 'node_modules', 'logs') for s in path.parts[:-1]):
            continue
        objects[path.as_posix()] = info.split()[-1]
    if not objects:
        return head, {}
    import io
    stream = io.BytesIO(git("cat-file", "--batch", data=b''.join(obj+b'\n' for obj in objects.values())))
    texts = {}
    for path, obj in objects.items():
        oid, kind, size = stream.readline().split()
        data = stream.read(int(size))
        if oid != obj or kind != b'blob' or stream.read(1) != b'\n':
            raise ValueError("历史章节不可读")
        try:
            texts[path] = data.decode("utf-8-sig").replace("\r\n", "\n")
        except UnicodeError:
            texts[path] = None
    return head, texts
