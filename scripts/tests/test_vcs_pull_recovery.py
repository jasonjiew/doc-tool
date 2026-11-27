# -*- coding: utf-8 -*-
"""git pull 失败恢复：无上游分支、分叉、凭据三类可读原因。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

from doc_tool.application.content.vcs_changes import (  # noqa: E402
    ChangeReport,
    pull_changes,
)


def _done(args, code=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args, code, stdout, stderr)


class PullRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.report = ChangeReport(
            source="git", repository_root=str(self.root), project_root=str(self.root)
        )

    def test_no_upstream_retries_with_explicit_origin_and_branch(self) -> None:
        calls = []

        def runner(args, cwd):
            calls.append(list(args))
            command = args[1] if len(args) > 1 else ""
            rest = args[2:]
            if command == "rev-parse" and rest == ["HEAD"]:
                return _done(args, 0, b"aaa\n")
            if command == "rev-parse" and rest == ["--abbrev-ref", "HEAD"]:
                return _done(args, 0, b"main\n")
            if command == "pull" and rest == []:
                return _done(args, 1, b"", b"fatal: no upstream configured\n")
            if command == "pull" and rest == ["origin", "main"]:
                return _done(args, 0, b"Fast-forward\n")
            return _done(args, 0, b"")

        result = pull_changes(self.report, runner=runner)
        self.assertTrue(result.ok, result.error)
        self.assertTrue(
            any(call[1:] == ["pull", "origin", "main"] for call in calls), calls
        )

    def test_diverged_branch_returns_actionable_message(self) -> None:
        def runner(args, cwd):
            command = args[1] if len(args) > 1 else ""
            rest = args[2:]
            if command == "rev-parse":
                return _done(args, 0, b"main\n")
            if command == "pull":
                return _done(
                    args,
                    1,
                    b"",
                    b"fatal: Need to specify how to reconcile divergent branches.\n",
                )
            return _done(args, 0, b"")

        result = pull_changes(self.report, runner=runner)
        self.assertFalse(result.ok)
        self.assertIn("分叉", result.error or "")

    def test_auth_failure_explains_missing_credentials(self) -> None:
        def runner(args, cwd):
            command = args[1] if len(args) > 1 else ""
            if command == "rev-parse":
                return _done(args, 0, b"main\n")
            if command == "pull":
                return _done(
                    args,
                    1,
                    b"",
                    b"fatal: could not read Username for 'https://gitlab': "
                    b"terminal prompts disabled\n",
                )
            return _done(args, 0, b"")

        result = pull_changes(self.report, runner=runner)
        self.assertFalse(result.ok)
        self.assertIn("凭据", result.error or "")

    def test_no_upstream_without_branch_still_reports_upstream_hint(self) -> None:
        def runner(args, cwd):
            command = args[1] if len(args) > 1 else ""
            rest = args[2:]
            if command == "pull":
                return _done(args, 1, b"", b"fatal: no tracking information\n")
            if command == "rev-parse" and rest == ["HEAD"]:
                return _done(args, 0, b"aaa\n")
            return _done(args, 1, b"", b"fatal: not a branch\n")

        result = pull_changes(self.report, runner=runner)
        self.assertFalse(result.ok)
        self.assertIn("上游", result.error or "")




class RealRemoteSyncStateTests(unittest.TestCase):
    """真实本地 bare remote 集成测试：无上游、可快进、非空工作树/草稿、已分歧与推送目标。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
        return proc

    def _setup_pair(self):
        bare = self.base / "remote.git"
        bare.mkdir()
        self._git(bare, "init", "--bare", "-b", "main")

        a = self.base / "clone_a"
        a.mkdir()
        self._git(a, "init", "-b", "main")
        self._git(a, "config", "user.name", "Test")
        self._git(a, "config", "user.email", "test@example.com")
        (a / "content").mkdir()
        (a / "content" / "1.md").write_text("# 1\nv1\n", encoding="utf-8")
        self._git(a, "add", ".")
        self._git(a, "commit", "-m", "init")
        self._git(a, "remote", "add", "origin", str(bare))
        self._git(a, "push", "-u", "origin", "main")

        b = self.base / "clone_b"
        self._git(self.base, "clone", str(bare), str(b))
        self._git(b, "config", "user.name", "Peer")
        self._git(b, "config", "user.email", "peer@example.com")
        return bare, a, b

    def test_sync_states_cover_no_upstream_fast_forward_dirty_drafts_and_diverged(self) -> None:
        from doc_tool.application.content.vcs_changes import (
            inspect_git_sync_state,
            push_changes,
        )

        _, a, b = self._setup_pair()
        report_a = ChangeReport(source="git", repository_root=str(a), project_root=str(a))

        # 1. 新建本地分支未关联上游：识别 no-upstream，推送后自动建立上游并归零 ahead
        self._git(a, "checkout", "-b", "feat/sync")
        (a / "content" / "feat.md").write_text("feat\n", encoding="utf-8")
        self._git(a, "add", "content/feat.md")
        self._git(a, "commit", "-m", "feat commit")
        st_no_up = inspect_git_sync_state(a)
        self.assertEqual(st_no_up.status, "no-upstream")
        self.assertFalse(st_no_up.can_fast_forward_pull)
        self.assertIn("origin/feat/sync", st_no_up.push_target_label)
        self.assertIn("上游", st_no_up.pull_guidance)

        push_res = push_changes(report_a)
        self.assertTrue(push_res.ok, push_res.error)
        st_after_push = inspect_git_sync_state(a)
        self.assertEqual(st_after_push.upstream, "origin/feat/sync")
        self.assertEqual(st_after_push.ahead, 0)
        self.assertEqual(st_after_push.behind, 0)

        # 切回 main
        self._git(a, "checkout", "main")

        # 2. 对端推送新提交 + fetch → fast-forwardable；若存在草稿或未提交改动则识别 dirty-worktree（且忽略 .state/）
        (b / "content" / "1.md").write_text("# 1\nremote-v2\n", encoding="utf-8")
        self._git(b, "add", "content/1.md")
        self._git(b, "commit", "-m", "remote update")
        self._git(b, "push", "origin", "main")
        self._git(a, "fetch", "--prune")

        # 写入 .state/ 不得把工作树误判为 dirty
        (a / ".state").mkdir(exist_ok=True)
        (a / ".state" / "autosave.json").write_text("{}", encoding="utf-8")
        st_ff = inspect_git_sync_state(a, drafts_count=0)
        self.assertEqual(st_ff.status, "fast-forwardable")
        self.assertEqual(st_ff.behind, 1)
        self.assertEqual(st_ff.ahead, 0)
        self.assertTrue(st_ff.can_fast_forward_pull)

        # 有草稿时阻断直接快进拉取
        st_draft = inspect_git_sync_state(a, drafts_count=1)
        self.assertEqual(st_draft.status, "dirty-worktree")
        self.assertFalse(st_draft.can_fast_forward_pull)
        self.assertIn("草稿", st_draft.pull_guidance)

        # 执行 ff-only 拉取成功更新工作树
        pull_ok = pull_changes(report_a, ff_only=True)
        self.assertTrue(pull_ok.ok, pull_ok.error)
        self.assertIn("remote-v2", (a / "content" / "1.md").read_text(encoding="utf-8"))

        # 3. 制造双方分歧：a 本地提交，b 推送另一提交，a fetch → diverged 且 ff-only 安全失败不合并
        (a / "content" / "1.md").write_text("# 1\nlocal-diverge\n", encoding="utf-8")
        self._git(a, "add", "content/1.md")
        self._git(a, "commit", "-m", "local diverge")

        (b / "content" / "2.md").write_text("# 2\nremote-diverge\n", encoding="utf-8")
        self._git(b, "add", "content/2.md")
        self._git(b, "commit", "-m", "remote diverge")
        self._git(b, "push", "origin", "main")
        self._git(a, "fetch", "--prune")

        st_div = inspect_git_sync_state(a)
        self.assertEqual(st_div.status, "diverged")
        self.assertTrue(st_div.is_diverged)
        self.assertEqual(st_div.ahead, 1)
        self.assertEqual(st_div.behind, 1)
        self.assertFalse(st_div.can_fast_forward_pull)
        self.assertIn("分歧", st_div.pull_guidance)

        pull_div = pull_changes(report_a, ff_only=True)
        self.assertFalse(pull_div.ok)
        self.assertIn("分叉", pull_div.error or "")


if __name__ == "__main__":
    unittest.main()
