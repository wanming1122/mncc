"""UI 共享格式化层：用量行/错误面板/压缩面板/上下文概览的唯一事实源。

Renderer（-p 与行式 REPL，直接 print 落屏）与 TuiRenderer（全屏 TUI，把内容
追加进纯文本 Buffer）载体不同，但"同一段信息长什么样"只在这里组装一次——
两份手工同步的 context_view 曾经各自漂移，是这次抽取的直接原因。
"""

from __future__ import annotations

from rich.panel import Panel
from rich.table import Table

from ..agent.context import CompactReport, ContextManager, estimate_tokens
from ..llm.client import Message, Usage

# Claude Code 品牌橙（✻ 星标 / 工具 ● / 输入提示符），render 与 tui 共用
ACCENT = "#d97757"

# 欢迎框下方的入门提示（Claude Code "Tips for getting started" 版式；行首两空格
# 前缀同时是 ConversationLexer 的着色锚点）
STARTER_TIPS = (
    "直接下任务：读代码、改文件、跑命令，修到测试全绿",
    "先调研再动手：「登录逻辑在哪些文件？先给方案，别改代码」",
    "Shift+Tab 切换自动接受编辑（acceptEdits），命令执行仍需确认",
    "/context 查看上下文占用 · /compact 手动压缩 · /model 切换模型",
)


def usage_line(usage: Usage, cumulative: Usage, *, estimated: bool = False) -> str:
    """每轮 token 用量行；estimated=True 表示服务端没回 usage、是本地估算的 ≈ 值。"""
    mark = "≈" if estimated else ""
    return (
        f"[dim]{mark}tokens 输入 {usage.prompt_tokens:,} · 输出 {usage.completion_tokens:,}"
        f" · 本轮 {usage.total_tokens:,} · 累计 {cumulative.total_tokens:,}[/dim]"
    )


def error_panel(exc: Exception, *, title: str = "错误") -> Panel:
    return Panel(str(exc), title=f"[red]{title}[/red]", border_style="red")


def compact_panel(report: CompactReport) -> Panel:
    """L2 压缩结果面板（auto 与手动 /compact 共用）。"""
    if report.degraded:
        note = "[yellow]摘要生成失败，已降级为截断最老消息[/yellow]"
    elif report.summary_chars == 0:
        note = "[dim]无可压缩内容[/dim]"
    else:
        note = f"[dim]摘要 {report.summary_chars:,} 字符[/dim]"
    body = f"{report.before_tokens:,} → {report.after_tokens:,} tokens　{note}"
    return Panel(body, title="[cyan]上下文压缩[/cyan]", border_style="cyan")


def context_table(messages: list[Message], est_tokens: int) -> Table:
    """/context 的逐消息表格。"""
    table = Table(title=f"上下文概览（估算 ≈{est_tokens:,} tokens）", border_style="dim")
    table.add_column("#", justify="right", style="dim")
    table.add_column("角色")
    table.add_column("字符数", justify="right")
    table.add_column("≈tokens", justify="right")
    for i, message in enumerate(messages):
        content = str(message.get("content") or "")
        table.add_row(
            str(i),
            str(message.get("role", "?")),
            str(len(content)),
            f"{estimate_tokens(content):,}",
        )
    return table


def context_notes(
    messages: list[Message],
    context: ContextManager | None,
    real_tokens: int | None,
) -> list[str]:
    """/context 表格下方的说明行（无 ContextManager 时只有提示一行）。"""
    if context is None:
        return ["[dim]可用 /compact 手动压缩，或用 /clear 重置上下文[/dim]\n"]
    calibrated = context.estimate_messages(messages)
    ratio = calibrated / context.model_context_limit if context.model_context_limit else 0.0
    notes = [
        f"[dim]模型窗口 {context.model_context_limit:,} tokens · 校准后估算"
        f" ≈{calibrated:,}（{ratio:.1%} 已用）· 压缩阈值 {context.compact_threshold:.0%}"
        f" · 英文密度系数 ≈{context.estimator.divisor:.2f} 字符/token[/dim]\n"
    ]
    if real_tokens is not None and context.model_context_limit:
        notes.append(
            f"[dim]最近请求实测 {real_tokens:,} tokens"
            f"（{real_tokens / context.model_context_limit:.1%} 已用）——"
            "压缩决策以实测值为准[/dim]\n"
        )
    return notes
