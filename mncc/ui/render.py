"""rich 渲染器：流式输出、用量行、错误面板、工具进度、确认交互。

流式渲染策略（面试点）：纯增量打印——每个 TextDelta 直接 `print(text, end="")`
落屏，不做整帧重绘。为什么不用 rich.Live：Live 没有"追加"API，每 ~100ms 把
累计全文整体重排成 Markdown，靠"光标上移 + 清行"原地替换；一旦内容超屏
（vertical_overflow="visible"）或用户在流式期间滚动/缩放窗口，回退起点的
几何假设失配、旧帧清不干净，回复会叠影堆叠（Windows conhost 尤甚）。纯增量
打印没有任何"清除/重画"，对滚动与缩放天然免疫。代价：流式期间不做 Markdown
实时渲染，回复以纯文本呈现——与主流 Agent CLI 的流式输出一致。

工具进度的"单行覆盖式"（§4.1 不刷屏）：开始时打印不换行的摘要行，结束后
在同一行续写 ✓/✗，一行即一次工具调用的完整痕迹；异常中断时由 tool_aborted
补上状态并换行，避免留下悬空的半行。
"""

from __future__ import annotations

from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm
from rich.syntax import Syntax

from ..agent.context import CompactReport, ContextManager
from ..llm.client import Message, Usage
from .format import (
    ACCENT,
    STARTER_TIPS,
    compact_panel,
    context_notes,
    context_table,
    error_panel,
    usage_line,
)


class Renderer:
    """所有终端输出都经过这里，便于统一风格与在测试里重定向到 StringIO。"""

    def __init__(
        self,
        console: Console | None = None,
        *,
        usage_console: Console | None = None,
        error_console: Console | None = None,
    ) -> None:
        self.console = console or Console()
        # -p 模式把用量与错误打到 stderr，保证 stdout 只有模型回复，方便脚本消费
        self.usage_console = usage_console
        self.error_console = error_console
        self._streamed_any = False  # 本轮是否已有增量落屏（stream_end 兜底用）
        self._tool_pending = False  # tool_progress 已打印、尚未换行的悬空状态

    # ---- 生命周期与流式输出 ----

    def banner(self, version: str, model: str, base_url: str) -> None:
        # 与全屏 TUI 的欢迎框同款：Claude Code 式 ✻ + 圆角框 + 入门提示，无常驻色带
        self.console.print(
            Panel.fit(
                f"[bold {ACCENT}]✻[/bold {ACCENT}] [bold]"
                f"Welcome to mncc v{version}![/bold]\n\n"
                f"[dim]模型 {model}\n目录 {Path.cwd()}[/dim]",
                border_style="dim",
            )
        )
        self.console.print("[dim]  入门提示：[/dim]")
        for i, tip in enumerate(STARTER_TIPS, 1):
            self.console.print(f"[dim]  {i}. {tip}[/dim]")
        self.console.print(
            "[dim]直接输入任务即可开始 · /help 查看命令 · /exit 或 Ctrl+D 退出[/dim]\n"
        )

    def stream_start(self) -> None:
        self._streamed_any = False

    def stream_delta(self, text: str) -> None:
        self._streamed_any = True
        self.console.print(text, end="")

    def stream_end(self, final_text: str) -> None:
        # 兜底：契约保证 content 由 TextDelta 组成（已增量打印）；极端情况下没有
        # delta 时把最终文本补打印，避免"空白回复"的假象
        if final_text and not self._streamed_any:
            self.console.print(final_text, end="")
        self.console.print()  # 结束流式正文所在行，避免与后续用量/进度行粘连

    def stream_abort(self, partial: str, *, note: str | None = "⚠ 已中断") -> None:
        """流被提前终止（用户打断或出错）。note=None 用于错误路径，避免误报"已中断"。"""
        if partial:
            self.console.print()  # 半截回复已增量打印，先换行再给状态
        if note:
            self.console.print(f"[yellow]{note}[/yellow]\n")

    # ---- 工具执行进度（-p 模式走 usage_console，保证 stdout 只有模型回复）----

    def _progress_console(self) -> Console:
        return self.usage_console or self.console

    def tool_progress(self, name: str, brief: str) -> None:
        self._tool_pending = True
        self._progress_console().print(f"[dim]▸ {name}：{brief}[/dim]", end="")

    def tool_done(self, *, is_error: bool, elapsed: float) -> None:
        mark = "[red]✗[/red]" if is_error else "[green]✓[/green]"
        self._progress_console().print(f" {mark} [dim]{elapsed:.1f}s[/dim]")
        self._tool_pending = False

    def tool_aborted(self) -> None:
        """中断/异常路径收尾：补上悬空进度行的状态并换行。"""
        if self._tool_pending:
            self._progress_console().print(" [yellow]✗ 中断[/yellow]")
            self._tool_pending = False

    def confirm(self, title: str, body: str, *, lexer: str | None = None) -> bool:
        """通用操作确认：正文面板 +（可选）语法高亮（edit 用 diff）。默认 No。

        提问行必须点明操作（title），不能只问"允许执行？"——面板在上方容易被
        忽略或滚出视野，用户要在 y/n 一行就清楚自己在批准什么。
        """
        renderable: object = Syntax(body, lexer) if lexer else body
        self.console.print()
        self.console.print(
            Panel(renderable, title=f"[yellow]{title}[/yellow]", border_style="yellow")
        )
        return Confirm.ask(f"是否允许「{title}」？", default=False, console=self.console)

    # ---- 非流式输出 ----

    def usage(self, usage: Usage, cumulative: Usage, *, estimated: bool = False) -> None:
        (self.usage_console or self.console).print(
            usage_line(usage, cumulative, estimated=estimated)
        )

    def error(self, exc: Exception, *, title: str = "错误") -> None:
        (self.error_console or self.console).print(error_panel(exc, title=title))

    def hint(self, text: str) -> None:
        self.console.print(f"[dim]{text}[/dim]")

    def print_text(self, text: str) -> None:
        """原样输出纯文本（/help 这类本身就是排好版的内容）。"""
        self.console.print(text)

    def diff(self, text: str) -> None:
        """渲染 git diff（rich Syntax 语法高亮）。"""
        self.console.print(Syntax(text, "diff", word_wrap=True))

    def compact(self, report: CompactReport) -> None:
        """L2 压缩结果面板（auto 与手动 /compact 共用）。"""
        (self.usage_console or self.console).print(compact_panel(report))

    def context_view(
        self,
        messages: list[Message],
        est_tokens: int,
        *,
        context: ContextManager | None = None,
        real_tokens: int | None = None,
    ) -> None:
        self.console.print(context_table(messages, est_tokens))
        for note in context_notes(messages, context, real_tokens):
            self.console.print(note)
