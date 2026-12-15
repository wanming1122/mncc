"""git 集成（标准库 subprocess，UTF-8 统一编码）。

与 run_command 工具的边界：run_command 是"agent 任意命令 + 黑名单守卫"，
命令由模型自由拼装、必须过 CommandGuard；本模块是"固定 git 语义的封装"，
参数由代码拼装、不暴露给模型自由拼接，因此不走 CommandGuard，只需处理
git 不在 PATH / 非 git 仓库 / 提交被拒等预期失败，一律转成面向用户的 GitError。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GitResult:
    """一次 git 子进程调用的结果。"""

    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class GitError(Exception):
    """git 调用失败（git 不存在 / 非 git 仓库 / 提交被拒等）。message 面向用户可读。"""


def run_git(args: list[str], *, cwd: Path | None = None, timeout: float = 30.0) -> GitResult:
    """执行 git 子进程，统一 UTF-8 解码、errors=replace 防乱码。"""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise GitError("未找到 git 命令，请确认已安装并在 PATH 中") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git 命令超时（{timeout:g}s）：{args[0]}") from exc
    return GitResult(
        exit_code=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def is_repo(cwd: Path | None = None) -> bool:
    """当前目录是否在 git 工作区内。"""
    return run_git(["rev-parse", "--is-inside-work-tree"], cwd=cwd).ok


def diff(cwd: Path | None = None) -> str:
    """合并 staged 与 unstaged 的改动（不含未跟踪文件）。非 git 仓库抛 GitError。"""
    if not is_repo(cwd):
        raise GitError("当前目录不在 git 仓库中")
    staged = run_git(["diff", "--staged"], cwd=cwd)
    unstaged = run_git(["diff"], cwd=cwd)
    parts: list[str] = []
    if staged.stdout.strip():
        parts.append(staged.stdout.rstrip())
    if unstaged.stdout.strip():
        parts.append(unstaged.stdout.rstrip())
    return "\n".join(parts)


def has_changes(cwd: Path | None = None) -> bool:
    """是否有可提交的改动（staged 或 unstaged）。非 git 仓库/不可用静默返回 False。"""
    try:
        return bool(diff(cwd).strip())
    except GitError:
        return False


def commit(message: str, *, cwd: Path | None = None) -> str:
    """执行 git commit -a -m。失败抛 GitError（带 git 的 stderr 原文）。

    -a 是必须的：diff() 预览的是 staged + unstaged 的合并结果，而 commit 默认
    只提交 index——刚改完还没 add 的文件会让 `/commit` 报 "no changes added to
    commit"（预览与提交对象必须是同一份改动）。
    """
    result = run_git(["commit", "-a", "-m", message], cwd=cwd)
    if not result.ok:
        raise GitError(f"git commit 失败：{result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.rstrip()
