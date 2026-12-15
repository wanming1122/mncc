"""git 集成（mncc/git.py）：subprocess 打桩验证 run_git / diff / has_changes / commit。"""

from __future__ import annotations

import subprocess

import pytest

from mncc.git import GitError, commit, diff, has_changes, run_git


class _FakeRunResult:
    """模拟 subprocess.run 返回的 CompletedProcess（含 returncode/stdout/stderr）。"""

    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_run_git_decodes_utf8(monkeypatch) -> None:
    def fake_run(args, **kwargs):
        assert args[0] == "git"
        return _FakeRunResult(0, "改动".encode(), b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = run_git(["status"])
    assert result.ok is True
    assert result.stdout == "改动"


def test_run_git_missing_git_raises(monkeypatch) -> None:
    def fake_run(args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GitError, match="git"):
        run_git(["status"])


def test_diff_requires_repo(monkeypatch) -> None:
    """非 git 仓库：rev-parse 返回非 0 → diff 抛 GitError。"""

    def fake_run(args, **kwargs):
        if args[1] == "rev-parse":
            return _FakeRunResult(128, b"", b"fatal: not a git repository")
        return _FakeRunResult(0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GitError, match="git 仓库"):
        diff()


def test_diff_merges_staged_and_unstaged(monkeypatch) -> None:
    def fake_run(args, **kwargs):
        if args[1] == "rev-parse":
            return _FakeRunResult(0, b"", b"")
        if args == ["git", "diff", "--staged"]:
            return _FakeRunResult(0, b"staged\n", b"")
        return _FakeRunResult(0, b"unstaged\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert diff() == "staged\nunstaged"


def test_has_changes_false_outside_repo(monkeypatch) -> None:
    def fake_run(args, **kwargs):
        return _FakeRunResult(128, b"", b"fatal: not a git repository")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert has_changes() is False


def test_commit_failure_raises_with_stderr(monkeypatch) -> None:
    def fake_run(args, **kwargs):
        if args[1] == "commit":
            return _FakeRunResult(1, b"", b"nothing to commit")
        return _FakeRunResult(0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GitError, match="nothing to commit"):
        commit("feat: x")


def test_commit_includes_unstaged_tracked_changes(monkeypatch) -> None:
    """commit 必须带 -a：/commit 预览的是 staged+unstaged 合并 diff。

    回归：只提交 index 时，"刚改完还没 git add"的常见场景会报
    no changes added to commit——预览过的改动提交不了。
    """
    seen: list[list[str]] = []

    def fake_run(args, **kwargs):
        seen.append(args)
        return _FakeRunResult(0, b"[master abc123] feat: x\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert commit("feat: x") == "[master abc123] feat: x"
    assert seen == [["git", "commit", "-a", "-m", "feat: x"]]
