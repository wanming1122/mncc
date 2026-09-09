"""全屏 Claude-Code 风格 TUI + 全屏可用性探测。

与 render.Renderer（-p 模式）的分工：-p 走 rich 纯增量打印保证 stdout 纯净；
交互 REPL 在支持全屏的终端（Windows Terminal / cmd）走本模块的 prompt_toolkit
Application——可滚动对话区（顶部是随内容滚走的欢迎框）+ 信息行 + 圆角边框
输入框 + 快捷键提示行。没有常驻标题色带：Claude Code 的视觉签名是暖橙色 ✻
与大量留白，不是实心色块。
mintty / 管道等不支持全屏时由 cli 降级为行式 REPL（build_prompt_session），
本模块只负责"探测 + 全屏实现"。

线程模型（面试点）：主线程跑 Application 事件循环（渲染 + 按键）；每个任务在
daemon 工作线程跑 run_agent_loop。中断不是控制台 Ctrl+C（被 app 捕获成按键），
而是 Esc/Ctrl+C → stop_event → InterruptibleClient 在事件边界抛 KeyboardInterrupt，
命中 run_agent_loop 既有的 STATUS_INTERRUPTED 路径（半截回复保留、工具结构补位）
——不新增第二条中断代码路径。确认（y/n）由 worker 阻塞在 threading.Event 上、
主线程按键应答，避免全屏运行中再开一个会与 app 渲染打架的 readline。

对话区用不可聚焦的 Buffer（追加后 cursor 置尾 → Window._scroll 无条件跟随光标），
免费获得滚轮 / PageUp / PageDown 滚动；代价是纯文本（rich 的 no_color 渲染富
文本为纯文本，保留面板边框/表格结构、不带 ANSI 乱码）。颜色由 ConversationLexer
在渲染期按行补上（✻/● 橙、✓ 绿、✗ 红、边框灰暗）——Buffer 仍是纯文本存储，
着色只发生在显示层。
"""

from __future__ import annotations

import io
import random
import re
import sys
import threading
import unicodedata
from functools import partial
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.layout import CompletionsMenu, Dimension, HSplit, Layout
from prompt_toolkit.layout.containers import (
    DynamicContainer,
    Float,
    FloatContainer,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.output import create_output
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .. import __version__
from .. import git as gitlib
from ..agent.context import CompactReport, estimate_tokens
from ..agent.loop import BUDGET_WARN, run_agent_loop
from ..llm.client import Usage

HISTORY_PATH = Path.home() / ".mncc" / "history"

SLASH_COMMANDS = ("/help", "/clear", "/model", "/context", "/compact", "/exit")

# Claude Code 品牌橙（✻ 星标 / 工具 ● / 输入提示符）
ACCENT = "#d97757"

_SPINNER_VERBS = ("思考中", "推敲中", "构思中", "斟酌中", "整理思路中", "起草回复中")

# 欢迎框下方的入门提示（Claude Code "Tips for getting started" 版式；行首两空格
# 前缀同时是 ConversationLexer 的着色锚点）
STARTER_TIPS = (
    "直接下任务：读代码、改文件、跑命令，修到测试全绿",
    "先调研再动手：「登录逻辑在哪些文件？先给方案，别改代码」",
    "Shift+Tab 切换自动接受编辑（acceptEdits），命令执行仍需确认",
    "/context 查看上下文占用 · /compact 手动压缩 · /model 切换模型",
)


class ConversationLexer(Lexer):
    """对话区着色：Buffer 存纯文本，颜色只在渲染期按行补（存储/显示分离）。

    lex_document 返回"按行号取色"的惰性闭包——只对可见行着色，长对话也便宜。
    规则按行首符号判定（Claude Code 语法）：✻/● → 品牌橙，> 开头是用户回显，
    ✓/✗/⚠ 内联状态标着绿/红/黄，╭│╰ 边框与 ── 分隔线灰暗。
    """

    _GLYPH = re.compile(r"^(\s*)([✻●])(\s)(.*)$", re.S)
    _USER = re.compile(r"^(\s*)(> )(.*)$", re.S)
    _MARK = re.compile(r"(✓|✗|⚠)")
    # 入门提示块（welcome 专属版式：两空格缩进 + 序号/标题）；回复正文顶格，
    # 不会误伤
    _TIP = re.compile(r"^  (\d\. |入门提示)")

    def lex_document(self, document):
        lines = document.text.split("\n")
        return lambda lineno: self._lex_line(lines[lineno])

    def _lex_line(self, line: str) -> list[tuple[str, str]]:
        for border in ("╭", "│", "╰"):
            if line.startswith(border):
                return [("class:frame", border), *self._lex_line(line[1:])]
        if line.startswith("──"):
            return [("class:frame", line)]
        if self._TIP.match(line):
            return [("class:frame", line)]
        glyph = self._GLYPH.match(line)
        if glyph:
            return [
                ("", glyph.group(1)),
                ("class:accent", glyph.group(2)),
                ("", glyph.group(3)),
                *self._with_marks(glyph.group(4)),
            ]
        user = self._USER.match(line)
        if user:
            return [
                ("", user.group(1)),
                ("class:user", user.group(2)),
                *self._with_marks(user.group(3)),
            ]
        return self._with_marks(line)

    def _with_marks(self, text: str) -> list[tuple[str, str]]:
        parts = self._MARK.split(text)
        out: list[tuple[str, str]] = []
        for part in parts:
            if part == "✓":
                out.append(("class:ok", part))
            elif part == "✗":
                out.append(("class:err", part))
            elif part == "⚠":
                out.append(("class:warn", part))
            elif part:
                out.append(("", part))
        return out


def _display_width(text: str) -> int:
    """终端显示宽度：CJK/全角按 2 列（欢迎框右边界对齐用）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


class SlashCompleter(Completer):
    """输入以 / 开头时补全斜杠命令（Tab 与 complete_while_typing 共用）。

    与 Claude Code 的命令菜单一致：敲 / 即弹出命令列表，继续输入过滤。
    只补全行首且尚未带参数的命令名（get_word_before_cursor 会把 / 当分隔符
    丢掉，这里直接从行首取词）。
    """

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/") or " " in text:
            return
        for cmd in SLASH_COMMANDS:
            if cmd.startswith(text) and cmd != text:
                yield Completion(cmd, start_position=-len(text))


class InterruptibleClient:
    """在 client.stream() 的事件边界检查 stop_event，置位即抛 KeyboardInterrupt。

    全屏 TUI 里"中断"不是控制台 Ctrl+C（被 app 捕获成按键），而是 Esc/Ctrl+C →
    stop_event.set()。run_agent_loop 只认 KeyboardInterrupt（既有 STATUS_INTERRUPTED
    路径：半截回复保留、已执行工具结果回填），因此这里把事件信号翻译成异常。
    complete()（L2 压缩摘要等内部任务）透传不打断；model 属性委托内层，
    /model 运行期切换仍生效。
    """

    def __init__(self, inner, stop_event: threading.Event) -> None:
        self._inner = inner
        self._stop_event = stop_event

    @property
    def model(self) -> str:
        return self._inner.model

    @model.setter
    def model(self, value: str) -> None:
        self._inner.model = value

    def stream(self, messages, tools=None):
        for event in self._inner.stream(messages, tools=tools):
            if self._stop_event.is_set():
                raise KeyboardInterrupt
            yield event

    def complete(self, messages, max_tokens=None):
        return self._inner.complete(messages, max_tokens)


class TuiRenderer:
    """把 run_agent_loop 的渲染调用写进全屏 TUI 的纯文本输出模型。

    与 render.Renderer 的区别：输出不直接落屏，而是追加进 _parts，由装配类
    （TuiRepl）同步到只读 Buffer 并 invalidate()。富文本（面板/表格）经 rich
    的 no_color 渲染成纯文本（保留边框结构、不带 ANSI 乱码）；流式正文直接
    追加——与"流式期纯文本"的既有取舍一致。
    """

    def __init__(self, *, on_append=None, on_confirm_ui=None) -> None:
        self._parts: list[str] = []
        self._on_append = on_append
        self._on_confirm_ui = on_confirm_ui
        self._streamed_any = False
        self._tool_pending = False
        self._pending_confirm: dict | None = None

    # ---- 供装配类/按键读取 ----

    @property
    def text(self) -> str:
        return "".join(self._parts)

    @property
    def has_pending_confirm(self) -> bool:
        return self._pending_confirm is not None

    def _append(self, text: str) -> None:
        self._parts.append(text)
        if self._on_append is not None:
            self._on_append()

    def _emit(self, renderable: object) -> None:
        """把 rich markup 或 renderable 渲染成纯文本追加（no_color 去 ANSI）。"""
        buf = io.StringIO()
        Console(file=buf, force_terminal=False, no_color=True, width=100).print(renderable)
        self._append(buf.getvalue())

    # ---- 生命周期与流式输出 ----

    def welcome(self, version: str, model: str, cwd: str) -> None:
        """Claude Code 风格欢迎框：画进对话缓冲区，随内容滚走（无常驻标题栏）。

        纯文本框：宽 44 列，内容超宽按显示宽度截断（CJK 占 2 列）；着色交给
        ConversationLexer（✻ 橙、边框灰）。
        """
        inner = 42  # 不含两侧 │ 与空格的内容列数
        lines = [
            f"✻ Welcome to mncc v{version}!",
            "",
            f"模型 {model}",
            f"目录 {cwd}",
        ]

        def row(text: str) -> str:
            clipped = text
            while _display_width(clipped) > inner:
                clipped = clipped[:-1]
            if clipped != text:
                clipped = clipped[:-1] + "…"
            pad = " " * (inner - _display_width(clipped))
            return f"│ {clipped}{pad} │"

        bar = "─" * (inner + 2)  # 内容行 = │ + 空格 + 42 列 + 空格 + │，横线与其等宽
        self._append(f"╭{bar}╮\n")
        for line in lines:
            self._append(row(line) + "\n")
        self._append(f"╰{bar}╯\n")
        self._append("\n")
        # Claude Code 式入门提示（灰暗小字，随内容滚走）
        self._append("  入门提示：\n")
        for i, tip in enumerate(STARTER_TIPS, 1):
            self._append(f"  {i}. {tip}\n")
        self._append("\n")

    def stream_start(self) -> None:
        self._streamed_any = False

    def stream_delta(self, text: str) -> None:
        self._streamed_any = True
        self._append(text)

    def stream_end(self, final_text: str) -> None:
        if final_text and not self._streamed_any:
            self._append(final_text)
        self._append("\n")

    def stream_abort(self, partial: str, *, note: str | None = "⚠ 已中断") -> None:
        if partial:
            self._append("\n")  # 半截回复已增量追加，先换行再给状态
        if note:
            self._append(f"{note}\n")

    # ---- 工具执行进度 ----

    def tool_progress(self, name: str, brief: str) -> None:
        self._tool_pending = True
        self._append(f"● {name}：{brief}")

    def tool_done(self, *, is_error: bool, elapsed: float) -> None:
        mark = "✗" if is_error else "✓"
        self._append(f" {mark} {elapsed:.1f}s\n")
        self._tool_pending = False

    def tool_aborted(self) -> None:
        if self._tool_pending:
            self._append(" ✗ 中断\n")
            self._tool_pending = False

    # ---- 确认：worker 阻塞等 Event，主线程按键应答 ----

    def confirm(self, title: str, body: str, *, lexer: str | None = None) -> bool:
        """阻塞等待用户在 TUI 里 y/n 决定。由主线程按键经 answer_confirm 唤醒。

        为什么不用 render.Renderer.confirm（rich Confirm.ask）：全屏 app 运行中
        再开一个阻塞 readline 输入会与 app 渲染打架；改为 worker 阻塞在
        threading.Event 上、app 按键应答。body 按纯文本直接追加（edit 的 diff
        含路径与 ±，不能走 markup 解析）。lexer 参数保留以对齐接口签名。
        """
        event = threading.Event()
        self._pending_confirm = {
            "title": title,
            "body": body,
            "lexer": lexer,
            "event": event,
            "answer": False,
        }
        self._append(f"── 确认：{title} ──\n")
        self._append(body)
        self._append("\n")
        if self._on_confirm_ui is not None:
            self._on_confirm_ui()
        event.wait()
        answer = self._pending_confirm["answer"]
        self._pending_confirm = None
        return answer

    def answer_confirm(self, answer: bool) -> None:
        if self._pending_confirm is not None:
            self._pending_confirm["answer"] = answer
            self._pending_confirm["event"].set()

    # ---- 非流式输出 ----

    def usage(self, usage: Usage, cumulative: Usage, *, estimated: bool = False) -> None:
        mark = "≈" if estimated else ""
        self._emit(
            f"[dim]{mark}tokens 输入 {usage.prompt_tokens:,} · 输出 {usage.completion_tokens:,}"
            f" · 本轮 {usage.total_tokens:,} · 累计 {cumulative.total_tokens:,}[/dim]"
        )

    def error(self, exc: Exception, *, title: str = "错误") -> None:
        self._emit(Panel(str(exc), title=f"[red]{title}[/red]", border_style="red"))

    def hint(self, text: str) -> None:
        self._emit(f"[dim]{text}[/dim]")

    def print_text(self, text: str) -> None:
        self._append(text + "\n")

    def diff(self, text: str) -> None:
        """渲染 git diff（纯文本：diff 含 ± 与路径，不能走 markup 解析）。"""
        self._append(text.rstrip() + "\n")

    def compact(self, report: CompactReport) -> None:
        if report.degraded:
            note = "[yellow]摘要生成失败，已降级为截断最老消息[/yellow]"
        elif report.summary_chars == 0:
            note = "[dim]无可压缩内容[/dim]"
        else:
            note = f"[dim]摘要 {report.summary_chars:,} 字符[/dim]"
        body = f"{report.before_tokens:,} → {report.after_tokens:,} tokens　{note}"
        self._emit(Panel(body, title="[cyan]上下文压缩[/cyan]", border_style="cyan"))

    def context_view(self, messages, est_tokens: int, *, context=None, real_tokens=None) -> None:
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
        self._emit(table)
        if context is None:
            self._emit("[dim]可用 /compact 手动压缩，或用 /clear 重置上下文[/dim]\n")
            return
        calibrated = context.estimate_messages(messages)
        ratio = calibrated / context.model_context_limit if context.model_context_limit else 0.0
        self._emit(
            f"[dim]模型窗口 {context.model_context_limit:,} tokens · 校准后估算"
            f" ≈{calibrated:,}（{ratio:.1%} 已用）· 压缩阈值 {context.compact_threshold:.0%}"
            f" · 英文密度系数 ≈{context.estimator.divisor:.2f} 字符/token[/dim]\n"
        )
        if real_tokens is not None and context.model_context_limit:
            self._emit(
                f"[dim]最近请求实测 {real_tokens:,} tokens"
                f"（{real_tokens / context.model_context_limit:.1%} 已用）——"
                "压缩决策以实测值为准[/dim]\n"
            )


def can_use_fullscreen() -> bool:
    """判断当前终端能否承载全屏 TUI。

    两层闸门：stdin/stdout 非 tty（管道/重定向）不能用；prompt_toolkit 创建
    输出失败（Git Bash/mintty 的 NoConsoleScreenBufferError）不能用——与
    cli.build_prompt_session 的降级逻辑同源。
    """
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    try:
        create_output()
    except Exception:
        return False
    return True


class TuiRepl:
    """全屏 Claude-Code 风格 REPL（装配类）。

    布局（自上而下）：滚动对话区(flex，顶部是随内容滚走的欢迎框) + 信息行(1) +
    圆角边框输入框（紧贴内容生长，1~8 行）+ 快捷键提示行(1)；斜杠命令补全菜单为
    浮动层。对话区是 Buffer（追加后 cursor 置尾 → 自动跟随底部，免费获得
    滚轮/PageUp/PageDown）。input/output 参数仅用于测试注入（pipe input /
    捕获 output），None 走真实终端。
    """

    def __init__(
        self,
        client,
        registry,
        session,
        context,
        *,
        max_turns: int,
        token_budget: int,
        yolo: bool,
        handle_slash,
        input=None,
        output=None,
    ) -> None:
        self._registry = registry
        self._session = session
        self._context = context
        self._max_turns = max_turns
        self._token_budget = token_budget
        self._yolo = yolo
        self._handle_slash = handle_slash
        self._test_input = input
        self._test_output = output

        self._stop_event = threading.Event()
        self._client = InterruptibleClient(client, self._stop_event)
        self._busy = False
        self._mode = "default"
        self._verb = _SPINNER_VERBS[0]
        self._worker: threading.Thread | None = None
        self._app: Application | None = None

        self._renderer = TuiRenderer(on_append=self._sync_output, on_confirm_ui=self._invalidate)
        self._confirm_pending = Condition(lambda: self._renderer.has_pending_confirm)
        # 输出缓冲不能 read_only=True：程序化 set text 会抛 EditReadOnlyBuffer；
        # 用 focusable=False 保证用户无法聚焦编辑即可（滚轮滚动不受影响）
        self._output_buffer = Buffer(multiline=True)
        self._input_buffer = Buffer(
            multiline=True,
            history=FileHistory(str(HISTORY_PATH)),
            completer=SlashCompleter(),
            complete_while_typing=True,
            accept_handler=self._on_accept,
        )

    # ---- 布局 ----

    def _context_text(self) -> list[tuple[str, str]]:
        """输入框上方的信息行：模型 / 消息数 / token / 上下文占比 / 模式。

        上下文占用优先用最近一次请求的实测 prompt_tokens（Claude Code 的
        百分比同样基于真实数据）；无实测值（首轮/端点不回 usage）时回退
        本地估算并标注 ≈。
        """
        non_system = [m for m in self._session.messages if m.get("role") != "system"]
        real = self._session.last_prompt_tokens
        if real is not None:
            used, token_text = real, f"{real:,} tokens"
        else:
            used = self._session.tokens_estimate()
            token_text = f"≈{used:,} tokens"
        limit = self._context.model_context_limit
        parts = [
            f"{self._client.model}",
            f"消息 {len(non_system)}",
            token_text,
        ]
        if limit:
            parts.append(f"上下文 {used / limit:.1%}")
        if self._mode == "acceptEdits":
            parts.append("⏵⏵ 自动接受编辑")
        return [("class:dim", " " + " · ".join(parts) + " ")]

    def _hint_text(self) -> list[tuple[str, str]]:
        """输入框下方的快捷键/状态提示行（按优先级：确认 > 生成中 > 空闲）。"""
        if self._renderer.has_pending_confirm:
            return [
                ("class:dim", " "),
                ("class:confirm", "[y] 允许"),
                ("class:dim", " / "),
                ("class:confirm", "[n] 拒绝"),
                ("class:dim", "（或 Esc）"),
            ]
        if self._busy:
            return [
                ("class:accent", f" ✻ {self._verb}…"),
                ("class:dim", "（Esc 中断）"),
            ]
        return [
            ("class:dim", " 输入 / 查看命令 · Esc+Enter 换行 · Tab 补全 · Esc 中断 · Ctrl+D 退出")
        ]

    def _line_prefix(self, lineno: int, wrap_count: int):
        if lineno == 0 and wrap_count == 0:
            return [("class:prompt", "> ")]
        return [("class:prompt", "  ")]

    def _rounded_frame(self, body):
        """圆角边框容器（╭─╮ │ ╰─╯），比 widgets.Frame 的直角更贴近 Claude Code。

        结构照搬 Frame：上/下边框行(1) + 左右竖线夹 body 的中段；边框着色走
        class:inputbox。
        """
        fill = partial(Window, style="class:inputbox")
        top = VSplit(
            [
                fill(width=1, height=1, char="╭"),
                fill(char="─"),
                fill(width=1, height=1, char="╮"),
            ],
            height=1,
        )
        middle = VSplit(
            [
                fill(width=1, char="│"),
                DynamicContainer(lambda: body),
                fill(width=1, char="│"),
            ],
            padding=0,
        )
        bottom = VSplit(
            [
                fill(width=1, height=1, char="╰"),
                fill(char="─"),
                fill(width=1, height=1, char="╯"),
            ],
            height=1,
        )
        return HSplit([top, middle, bottom], style="class:inputbox")

    def _build_layout(self):
        output = Window(
            BufferControl(
                buffer=self._output_buffer,
                lexer=ConversationLexer(),
                focusable=False,
            ),
            wrap_lines=True,
            allow_scroll_beyond_bottom=True,
        )
        context_line = Window(FormattedTextControl(self._context_text), height=1)
        # dont_extend_height 是关键：max = min(8, 内容高度)，输入框紧贴内容生长，
        # 否则 HSplit 会把它撑满 max，在输入行与底栏之间留出大段空白
        input_window = Window(
            BufferControl(buffer=self._input_buffer, key_bindings=self._make_input_bindings()),
            get_line_prefix=self._line_prefix,
            wrap_lines=True,
            height=Dimension(min=1, max=8),
            dont_extend_height=True,
            style="class:input",
        )
        input_box = self._rounded_frame(input_window)
        hint_line = Window(FormattedTextControl(self._hint_text), height=1)
        root = HSplit([output, context_line, input_box, hint_line])
        # 补全菜单用浮动层而不是 HSplit 子元素：不占布局行，悬浮在光标处
        return FloatContainer(
            root,
            floats=[Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=6))],
        )

    def _style(self) -> Style:
        return Style.from_dict(
            {
                "accent": f"bold fg:{ACCENT}",
                "dim": "fg:ansibrightblack",
                "frame": "fg:ansibrightblack",
                "user": "bold",
                "ok": "fg:ansigreen",
                "err": "fg:ansired",
                "warn": "fg:ansiyellow",
                "confirm": "bold fg:ansiyellow",
                "prompt": f"bold fg:{ACCENT}",
                "inputbox": "fg:ansibrightblack",
            }
        )

    # ---- 键绑定（merge 后置的绑定优先：matches[-1] 规则）----

    def _make_input_bindings(self):
        kb = KeyBindings()

        @kb.add("enter")
        def _enter(event):
            if self._renderer.has_pending_confirm:
                self._renderer.answer_confirm(True)
                self._invalidate()
                return
            if self._busy:
                return  # 生成中忽略发送，避免误发
            event.current_buffer.validate_and_handle()

        @kb.add("escape", "enter")
        @kb.add("c-j")
        def _newline(event):
            # Shift+Enter 在终端里与 Enter 无法区分，换行走 Esc+Enter / Ctrl+J
            event.current_buffer.insert_text("\n")

        @kb.add("escape")
        def _escape(event):
            if self._renderer.has_pending_confirm:
                self._renderer.answer_confirm(False)
                self._invalidate()
            elif self._busy:
                self._stop_event.set()
            elif event.current_buffer.text:
                event.current_buffer.text = ""

        @kb.add("c-c")
        def _ctrl_c(event):
            if self._busy:
                self._stop_event.set()
            else:
                self._app.exit()

        @kb.add("c-d")
        def _ctrl_d(event):
            self._app.exit()

        @kb.add("s-tab")
        def _cycle_mode(event):
            self._mode = "acceptEdits" if self._mode == "default" else "default"
            self._invalidate()

        @kb.add("y", filter=self._confirm_pending)
        def _yes(event):
            self._renderer.answer_confirm(True)
            self._invalidate()

        @kb.add("n", filter=self._confirm_pending)
        def _no(event):
            self._renderer.answer_confirm(False)
            self._invalidate()

        return merge_key_bindings([load_key_bindings(), kb])

    # ---- 输入处理 ----

    def _on_accept(self, _buffer) -> None:
        """Enter 发送：斜杠命令走 handle_slash；普通消息入会话并起工作线程。

        不在本方法里清空输入——validate_and_handle 在 accept_handler 之后会
        append_to_history 再 reset（先清空会把空串记进历史）。
        """
        text = self._input_buffer.text
        if not text.strip():
            return
        if text.startswith("/"):
            if not self._handle_slash(
                text,
                session=self._session,
                client=self._client,
                renderer=self._renderer,
                context=self._context,
            ):
                assert self._app is not None
                self._app.exit()
            return
        self._session.add_user(text)
        # 回显用户输入到对话区（Claude Code 风格：自己说过的话可见）
        self._renderer.print_text(f"> {text}")
        self._start_worker()

    def _confirm_adapter(self, tool, args) -> bool:
        """ConfirmFn：(tool, args) -> bool。acceptEdits 模式对写/编辑免确认，
        仍提示命令执行——与 Claude Code 的 acceptEdits 语义一致。"""
        if self._mode == "acceptEdits" and tool.name in ("write_file", "edit_file"):
            return True
        return self._renderer.confirm(
            tool.confirm_title(args), tool.preview(args), lexer=tool.preview_lexer or None
        )

    def _start_worker(self) -> None:
        self._busy = True
        self._verb = random.choice(_SPINNER_VERBS)
        self._stop_event.clear()
        self._invalidate()

        def run() -> None:
            try:
                run_agent_loop(
                    self._client,
                    self._renderer,
                    self._session,
                    self._registry,
                    max_turns=self._max_turns,
                    token_budget=self._token_budget,
                    confirm=self._confirm_adapter,
                    yolo=self._yolo,
                    context=self._context,
                    budget_policy=BUDGET_WARN,
                )
                if gitlib.has_changes():
                    self._renderer.hint("检测到未提交的改动，可用 /diff 查看、/commit 提交")
            finally:
                self._busy = False
                self._invalidate()

        self._worker = threading.Thread(target=run, daemon=True)
        self._worker.start()

    # ---- 装配与运行 ----

    def _make_app(self) -> Application:
        self._app = Application(
            layout=Layout(self._build_layout()),
            full_screen=True,
            style=self._style(),
            mouse_support=True,
            input=self._test_input,
            output=self._test_output,
        )
        return self._app

    def _sync_output(self) -> None:
        self._output_buffer.text = self._renderer.text
        self._output_buffer.cursor_position = len(self._renderer.text)
        self._invalidate()

    def _invalidate(self) -> None:
        if self._app is not None:
            self._app.invalidate()

    def run(self) -> int:
        self._app = self._make_app()
        self._renderer.welcome(__version__, self._client.model, str(Path.cwd()))
        self._sync_output()
        try:
            self._app.run()
        except KeyboardInterrupt:  # app 事件循环之外的中断兜底
            pass
        finally:
            self._stop_event.set()  # 退出时打断可能的生成，join 不挂死
            if self._worker is not None:
                self._worker.join(timeout=5)
        return 0
