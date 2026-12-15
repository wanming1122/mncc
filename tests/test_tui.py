"""全屏 TUI：渲染模型 / 可中断客户端 / 斜杠补全 / 确认状态机 / 全屏探测 / run_repl 分叉。

交互 REPL 本身无法在真实终端里单测，但 TuiRenderer 是纯输出模型（无 app），
InterruptibleClient 是纯逻辑包装，confirm 是 Event 状态机——都可直接驱动；
最后用 prompt_toolkit 的 pipe input + DummyOutput 做一次全流程冒烟。
"""

from __future__ import annotations

import io
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from prompt_toolkit.document import Document
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput

from mncc.agent.context import CompactReport, ContextManager
from mncc.agent.loop import Session
from mncc.cli import handle_slash
from mncc.llm.client import (
    CompletionResult,
    Event,
    LLMClient,
    ResponseCompleted,
    TextDelta,
    Usage,
)
from mncc.tools.base import ToolRegistry
from mncc.ui.tui import InterruptibleClient, SlashCompleter, TuiRenderer, TuiRepl

# ---- 复用的假客户端 ----


class DummyClient(LLMClient):
    model = "dummy"

    def stream(self, messages, tools=None) -> Iterator[Event]:
        yield from ()

    def complete(self, messages, max_tokens=None) -> CompletionResult:
        return CompletionResult("固定摘要")


class ReplyClient(LLMClient):
    """回放一条固定回复（纯文本，无工具调用）。"""

    model = "dummy"

    def __init__(self, interrupt: bool = False) -> None:
        self._interrupt = interrupt

    def stream(self, messages, tools=None) -> Iterator[Event]:
        yield TextDelta("好的")
        if self._interrupt:
            raise KeyboardInterrupt
        yield ResponseCompleted("好的", usage=Usage(3, 2, 5))

    def complete(self, messages, max_tokens=None) -> CompletionResult:
        return CompletionResult("")


class _SeqClient:
    """InterruptibleClient 测试用的最小内层：按预设事件序列出流。"""

    model = "dummy"

    def __init__(self, events: list[Event]) -> None:
        self._events = events

    def stream(self, messages, tools=None) -> Iterator[Event]:
        yield from self._events

    def complete(self, messages, max_tokens=None) -> CompletionResult:
        return CompletionResult("sum")


# ---- TuiRenderer：纯输出模型 ----


def test_tui_renderer_streaming() -> None:
    r = TuiRenderer()
    r.stream_start()
    r.stream_delta("你好")
    r.stream_delta("世界")
    r.stream_end("你好世界")
    assert r.text == "你好世界\n"


def test_tui_renderer_stream_end_backfills_without_deltas() -> None:
    r = TuiRenderer()
    r.stream_start()
    r.stream_end("兜底文本")
    assert r.text == "兜底文本\n"


def test_tui_renderer_tool_progress_same_line() -> None:
    r = TuiRenderer()
    r.tool_progress("run_command", "$ pytest")
    assert r.text == "● run_command：$ pytest"
    r.tool_done(is_error=False, elapsed=1.2)
    assert r.text == "● run_command：$ pytest ✓ 1.2s\n"
    # 错误工具：✗ + 耗时
    r.tool_progress("read_file", "a.py")
    r.tool_done(is_error=True, elapsed=0.3)
    assert "✗ 0.3s" in r.text


def test_tui_renderer_tool_aborted_finishes_line() -> None:
    r = TuiRenderer()
    r.tool_progress("run_command", "$ pytest")
    r.tool_aborted()
    assert r.text == "● run_command：$ pytest ✗ 中断\n"
    r.tool_aborted()  # 非悬空状态：不再追加
    assert r.text == "● run_command：$ pytest ✗ 中断\n"


def test_tui_renderer_welcome_box() -> None:
    """欢迎框：四条边框完整、内容齐全、下方带入门提示；超长目录截断不破框。"""
    from mncc.ui.tui import _display_width

    r = TuiRenderer()
    r.welcome("0.1.0", "mimo-v2.5", "C:\\nowhere")
    assert r.text.count("╭") == 1 and r.text.count("╰") == 1
    assert "✻ Welcome to mncc v0.1.0!" in r.text
    assert "模型 mimo-v2.5" in r.text and "目录 C:\\nowhere" in r.text
    # 提示块紧跟框后（Claude Code "Tips for getting started" 版式）
    assert "入门提示：" in r.text and "1. " in r.text and "4. " in r.text
    # 框内每行显示宽度一致（右边界对齐；CJK 按 2 列计）——只断言框线部分，
    # 提示行不在框内、不等宽
    box_lines = r.text.strip().splitlines()[:4]
    widths = {_display_width(line) for line in box_lines}
    assert len(widths) == 1

    long_dir = "C:\\" + "很长" * 30 + "\\tail"
    r2 = TuiRenderer()
    r2.welcome("0.1.0", "m", long_dir)
    lines = r2.text.strip().splitlines()
    assert all(_display_width(line) == _display_width(lines[0]) for line in lines[:4])
    assert "…" in r2.text


def test_tui_renderer_usage_and_error_panel() -> None:
    r = TuiRenderer()
    r.usage(Usage(3, 2, 5), Usage(10, 5, 15))
    assert "tokens" in r.text and "15" in r.text
    r.error(ValueError("boom"), title="错误")
    assert "boom" in r.text


def test_tui_renderer_compact_panel() -> None:
    r = TuiRenderer()
    r.compact(CompactReport(before_tokens=1000, after_tokens=300, summary_chars=200))
    # rich 纯文本渲染带千分位：1,000 → 300
    assert "1,000" in r.text and "300" in r.text


def test_tui_renderer_context_view_table() -> None:
    r = TuiRenderer()
    messages = [{"role": "user", "content": "你好"}]
    r.context_view(messages, est_tokens=10, context=None)
    assert "user" in r.text and "10" in r.text


# ---- TuiRenderer：确认状态机 ----


def test_confirm_blocks_until_answered() -> None:
    r = TuiRenderer()
    result: dict[str, object] = {}

    def ask() -> None:
        result["value"] = r.confirm("写入 out.py", "content")

    t = threading.Thread(target=ask)
    t.start()
    deadline = time.monotonic() + 5
    while not r.has_pending_confirm and time.monotonic() < deadline:
        time.sleep(0.01)
    assert r.has_pending_confirm is True
    assert "确认：写入 out.py" in r.text  # 预览已追加进输出
    r.answer_confirm(True)
    t.join(timeout=5)
    assert result["value"] is True
    assert r.has_pending_confirm is False


def test_confirm_defaults_to_false() -> None:
    """用户拒绝（n/Esc）走 answer_confirm(False)——默认拒绝语义与交互 REPL 一致。"""
    r = TuiRenderer()
    result: dict[str, object] = {}

    def ask() -> None:
        result["value"] = r.confirm("执行命令", "cmd")

    t = threading.Thread(target=ask)
    t.start()
    deadline = time.monotonic() + 5
    while not r.has_pending_confirm and time.monotonic() < deadline:
        time.sleep(0.01)
    r.answer_confirm(False)
    t.join(timeout=5)
    assert result["value"] is False


# ---- InterruptibleClient ----


def test_interruptible_client_passthrough() -> None:
    inner = _SeqClient([TextDelta("a"), ResponseCompleted("a")])
    client = InterruptibleClient(inner, threading.Event())
    events = list(client.stream([]))
    assert [type(e).__name__ for e in events] == ["TextDelta", "ResponseCompleted"]
    assert client.complete([]).content == "sum"


def test_interruptible_client_raises_when_stopped() -> None:
    inner = _SeqClient([TextDelta("a"), TextDelta("b"), TextDelta("c")])
    stop = threading.Event()
    client = InterruptibleClient(inner, stop)
    gen = client.stream([])
    assert isinstance(next(gen), TextDelta)
    stop.set()
    with pytest.raises(KeyboardInterrupt):
        next(gen)


def test_interruptible_client_model_delegates() -> None:
    inner = _SeqClient([])
    client = InterruptibleClient(inner, threading.Event())
    client.model = "glm-4.6"
    assert client.model == "glm-4.6"
    assert inner.model == "glm-4.6"


# ---- SlashCompleter ----


def test_slash_completer_filters_commands() -> None:
    comp = SlashCompleter()
    completions = list(comp.get_completions(Document("/cl"), None))
    assert [c.text for c in completions] == ["/clear"]
    # 非 / 前缀不补全
    assert list(comp.get_completions(Document("hello"), None)) == []
    # 输入完整命令后不再补全自身
    assert list(comp.get_completions(Document("/clear"), None)) == []


# ---- ConversationLexer：显示层着色 ----


def test_conversation_lexer_colors_glyphs() -> None:
    """✻/● 橙、✓ 绿、✗ 红、边框灰暗、用户回显 > 高亮——存储纯文本，颜色在渲染层。"""
    from mncc.ui.tui import ConversationLexer

    lexer = ConversationLexer()
    text = (
        "╭────╮\n"
        "│ ✻ Welcome to mncc v0.1.0! │\n"
        "╰────╯\n"
        "> 你好\n"
        "● run_command：$ pytest ✓ 1.2s\n"
        "● read_file：a.py ✗ 0.3s\n"
        "── 确认：写入 out.py ──\n"
    )
    doc = Document(text, cursor_position=len(text))
    get_line = lexer.lex_document(doc)
    styles: set[str] = set()
    for lineno in range(text.count("\n") + 1):
        styles |= {style for style, _ in get_line(lineno)}
    assert "class:accent" in styles  # ✻ 与 ●
    assert "class:ok" in styles and "class:err" in styles
    assert "class:frame" in styles  # 边框与 ── 分隔线
    assert "class:user" in styles  # > 回显
    # 纯文本行不加样式（回复正文保持终端默认色）
    plain_doc = Document("普通的回复正文")
    assert all(style == "" for style, _ in lexer.lex_document(plain_doc)(0))
    # 入门提示行整行灰暗（两空格 + 序号的欢迎块版式）；顶格编号正文不误伤
    tip_doc = Document("  1. 直接下任务")
    assert lexer.lex_document(tip_doc)(0) == [("class:frame", "  1. 直接下任务")]
    plain_num = Document("1. 第一条")
    assert lexer.lex_document(plain_num)(0) == [("", "1. 第一条")]


# ---- can_use_fullscreen ----


def test_can_use_fullscreen_requires_tty(monkeypatch) -> None:
    """管道/重定向（stdin 非 tty）→ 必然 False，即使 create_output 可用。"""
    from mncc.ui import tui

    monkeypatch.setattr(tui, "create_output", lambda: None)
    assert tui.can_use_fullscreen() is False  # pytest 环境 stdin/stdout 非 tty


def test_can_use_fullscreen_gates_create_output(monkeypatch) -> None:
    """tty 下：create_output 抛异常（mintty）→ False；成功 → True。"""
    from mncc.ui import tui

    class FakeStream:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(tui.sys, "stdin", FakeStream())
    monkeypatch.setattr(tui.sys, "stdout", FakeStream())

    monkeypatch.setattr(tui, "create_output", lambda: None)
    assert tui.can_use_fullscreen() is True

    monkeypatch.setattr(
        tui,
        "create_output",
        lambda: (_ for _ in ()).throw(RuntimeError("NoConsoleScreenBufferError")),
    )
    assert tui.can_use_fullscreen() is False


# ---- run_repl 分叉 ----


def test_run_repl_uses_fullscreen_when_available(monkeypatch) -> None:
    from mncc import cli
    from mncc.config import Config

    calls: dict[str, bool] = {}

    class FakeTui:
        def __init__(self, *args, **kwargs) -> None:
            calls["init"] = True

        def run(self) -> int:
            calls["run"] = True
            return 42

    monkeypatch.setattr(cli, "can_use_fullscreen", lambda: True)
    monkeypatch.setattr(cli, "TuiRepl", FakeTui)
    assert cli.run_repl(Config(), DummyClient(), ToolRegistry(), yolo=False) == 42
    assert calls["init"] and calls["run"]


def test_run_repl_falls_back_to_line_repl(monkeypatch) -> None:
    from mncc import cli
    from mncc.config import Config

    calls: dict[str, bool] = {}
    monkeypatch.setattr(cli, "can_use_fullscreen", lambda: False)
    monkeypatch.setattr(
        cli,
        "_run_line_repl",
        lambda *args, **kwargs: calls.setdefault("line", True),
    )
    cli.run_repl(Config(), DummyClient(), ToolRegistry(), yolo=False)
    assert calls["line"] is True


# ---- 全流程冒烟：pipe input + DummyOutput 驱动真实 TuiRepl ----


class CaptureOutput(DummyOutput):
    """把 app 渲染的 ANSI 帧收集进 buf，用于断言。"""

    def __init__(self) -> None:
        self.buf = io.StringIO()

    def write(self, data: str) -> None:
        self.buf.write(data)

    def write_raw(self, data: str) -> None:
        self.buf.write(data)


def test_tui_repl_end_to_end_smoke() -> None:
    """全屏 app 冒烟：发送 '你好' → 回复 '好的' 渲染进输出 → Ctrl+D 退出。

    不依赖真实终端：pipe input 供键、DummyOutput 收帧。验证布局可构建、
    输入接受、工作线程回填输出、退出键生效。
    """
    session = Session("sys")
    context = ContextManager(
        model_context_limit=128_000, compact_threshold=0.8, summary_max_tokens=500
    )
    with create_pipe_input() as inp:
        out = CaptureOutput()
        repl = TuiRepl(
            ReplyClient(),
            ToolRegistry(),
            session,
            context,
            max_turns=5,
            token_budget=100_000,
            yolo=True,
            handle_slash=handle_slash,
            input=inp,
            output=out,
        )
        errors: list[Exception] = []

        def run() -> None:
            try:
                repl.run()
            except Exception as exc:  # pragma: no cover - 冒烟失败即测试失败
                errors.append(exc)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        # finally 保证失败路径也发退出键，否则 app 线程阻塞在 pipe 读上、进程悬挂
        try:
            inp.send_text("你好\r")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if "好的" in repl._output_buffer.text:
                    break
                time.sleep(0.05)
            else:  # pragma: no cover - 断言用更友好的信息
                raise AssertionError(
                    f"10s 内未在输出缓冲看到回复；输出={repl._output_buffer.text!r}"
                )
        finally:
            inp.send_text("\x04")  # Ctrl+D 退出
            t.join(timeout=10)

        assert not errors
        assert "你好" in repl._output_buffer.text  # 用户消息已回显
        assert "好的" in repl._output_buffer.text  # 流式回复已进输出
        assert "mncc v" in out.buf.getvalue()  # 欢迎框已渲染成帧


# ---- 信息行：上下文百分比（真实值优先，Claude Code 式）----


def test_context_line_prefers_measured_tokens() -> None:
    """信息行百分比优先用实测 prompt_tokens；无实测值回退估算并标注 ≈。"""
    session = Session("sys")
    session.add_user("hello world")  # 估算 3 tokens
    context = ContextManager(
        model_context_limit=128_000, compact_threshold=0.8, summary_max_tokens=500
    )
    with create_pipe_input() as inp:
        repl = TuiRepl(
            DummyClient(),
            ToolRegistry(),
            session,
            context,
            max_turns=5,
            token_budget=100_000,
            yolo=True,
            handle_slash=handle_slash,
            input=inp,
            output=DummyOutput(),
        )
        line = "".join(text for _style, text in repl._context_text())
        assert "≈" in line  # 无实测值：估算加 ≈ 标注
        assert "上下文 0.0%" in line

        session.last_prompt_tokens = 64_000  # 实测 64k / 128k = 50%
        line = "".join(text for _style, text in repl._context_text())
        assert "64,000 tokens" in line
        assert "上下文 50.0%" in line
        assert "≈" not in line  # 实测值不加估算标记


# ---- 布局几何：输入框紧贴内容、无空隙（回归：输入窗被撑满 max）----


# ---- 斜杠命令的线程模型：不得阻塞事件循环 ----


class _CommitClient:
    """complete() 给 /commit 生成提交信息。"""

    model = "dummy"

    def stream(self, messages, tools=None) -> Iterator[Event]:
        yield from ()

    def complete(self, messages, max_tokens=None) -> CompletionResult:
        return CompletionResult("fix: 测试提交信息")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _last_commit_subject(repo: Path) -> str:
    proc = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def test_slash_commit_confirm_is_reachable(tmp_path: Path, monkeypatch) -> None:
    """回归：/commit 的确认只能由主线程按键应答，命令必须离开事件循环线程。

    旧实现把 handle_slash 直接跑在 _on_accept（事件循环线程）里，confirm 的
    event.wait() 阻塞的正是在等按键的那个循环 —— 全屏 app 永久挂死。
    """
    if shutil.which("git") is None:
        pytest.skip("需要 git")
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    (tmp_path / "a.txt").write_text("hello\nworld\n", encoding="utf-8")

    session = Session("sys")
    context = ContextManager(
        model_context_limit=128_000, compact_threshold=0.8, summary_max_tokens=500
    )
    with create_pipe_input() as inp:
        repl = TuiRepl(
            _CommitClient(),
            ToolRegistry(),
            session,
            context,
            max_turns=5,
            token_budget=100_000,
            yolo=False,
            handle_slash=handle_slash,
            input=inp,
            output=DummyOutput(),
        )
        app_thread = threading.Thread(target=repl.run, daemon=True)
        app_thread.start()
        try:
            inp.send_text("/commit\r")
            _wait_for(
                lambda: repl._renderer.has_pending_confirm,
                timeout=10,
                message="确认面板未出现：/commit 仍在事件循环线程里阻塞",
            )
            inp.send_text("y")
            _wait_for(
                lambda: _last_commit_subject(tmp_path) == "fix: 测试提交信息",
                timeout=10,
                message="确认后 10s 内没有完成提交：事件循环很可能被 /commit 阻塞",
            )
        finally:
            inp.send_text("\x04")
            app_thread.join(timeout=10)


def _find_window(repl, marker):
    """按身份找窗：input 用 buffer，其余用 FormattedTextControl 的 callable。

    必须用 pt 官方 walk 遍历：Frame 会被 __pt_container__ 解包，输入窗藏在
    DynamicContainer 里，静态属性递归走不进去。
    """
    from prompt_toolkit.layout import walk
    from prompt_toolkit.layout.containers import Window

    for container in walk(repl._app.layout.container):
        if not isinstance(container, Window):
            continue
        ctrl = getattr(container, "content", None)
        if marker in (getattr(ctrl, "buffer", None), getattr(ctrl, "text", None)):
            return container
    return None


def _wait_for(predicate, timeout: float = 10.0, message: str = "条件未满足") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def _wait_for_consistent_layout(check, timeout: float = 5.0) -> None:
    """带重试的布局断言：跨窗口读 render_info 非原子，可能撞上渲染中间态。

    app 线程按 HSplit 顺序逐窗渲染（input 在 hint 之前），测试线程先读 input
    再读 hint，两读之间可能恰好跨帧——input 是本帧、hint 还是上一帧。真实的
    布局回归（输入窗被撑到 max=8 / 出现空隙）每一帧都不自洽（超时后原样抛出
    最后一次断言），中间态下一帧即自洽——用短重试区分两者，消除偶发失败。
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            check()
            return
        except AssertionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _y_offset(ri) -> int:
    """WindowRenderInfo 的 y 偏移（3.0.53 私有属性 _y_offset，新版才有公开属性）。"""
    return ri._y_offset


def _assert_no_gap(repl) -> None:
    """提示行必须紧贴输入框底边框：body y+h + 1 == hint y（+1 是底边框行）。"""
    input_w = _find_window(repl, repl._input_buffer)
    hint_w = _find_window(repl, repl._hint_text)
    assert input_w is not None and hint_w is not None
    assert input_w.render_info is not None and hint_w.render_info is not None
    expected = _y_offset(input_w.render_info) + input_w.render_info.window_height + 1
    assert _y_offset(hint_w.render_info) == expected, (
        f"输入框与提示行之间有空隙：input y={_y_offset(input_w.render_info)}"
        f" h={input_w.render_info.window_height}，提示行 y={_y_offset(hint_w.render_info)}"
        f"（期望 {expected}）"
    )


def test_tui_layout_input_hugs_content() -> None:
    """回归：输入窗不得被 HSplit 撑到 max=8——空输入 h=1，3 行内容 h=3，
    且提示行始终紧贴输入框（此前 `>` 与状态栏之间隔了 7 行空白）。"""
    session = Session("sys")
    context = ContextManager(
        model_context_limit=128_000, compact_threshold=0.8, summary_max_tokens=500
    )
    with create_pipe_input() as inp:
        out = CaptureOutput()
        repl = TuiRepl(
            DummyClient(),
            ToolRegistry(),
            session,
            context,
            max_turns=5,
            token_budget=100_000,
            yolo=True,
            handle_slash=handle_slash,
            input=inp,
            output=out,
        )
        errors: list[Exception] = []

        def run() -> None:
            try:
                repl.run()
            except Exception as exc:  # pragma: no cover - 冒烟失败即测试失败
                errors.append(exc)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        # finally 保证失败路径也发退出键，否则 app 线程阻塞在 pipe 读上、进程悬挂
        try:
            inp.send_text("\x1b[C")  # 右方向键（不改内容）：触发首帧渲染（pipe 下无按键不绘制）

            def first_rendered() -> bool:
                if errors:
                    raise AssertionError(f"app 线程崩溃：{errors!r}")
                w = _find_window(repl, repl._input_buffer) if repl._app is not None else None
                return w is not None and w.render_info is not None

            _wait_for(first_rendered, message="10s 内未发生渲染")

            def assert_input_hugs(height: int) -> None:
                input_w = _find_window(repl, repl._input_buffer)
                assert input_w is not None and input_w.render_info is not None
                assert input_w.render_info.window_height == height, (
                    f"输入框高度应为 {height}，实际 {input_w.render_info.window_height}"
                )
                _assert_no_gap(repl)

            # 几何断言走抗竞态重试（见 _wait_for_consistent_layout）：
            # 空输入 h=1；3 行内容 h=3；提示行始终紧贴输入框底边框
            _wait_for_consistent_layout(lambda: assert_input_hugs(1))

            repl._input_buffer.text = "line1\nline2\nline3"
            inp.send_text("\x1b[C")  # 再踢一帧：pipe 模式下 invalidate 不主动重绘
            _wait_for_consistent_layout(lambda: assert_input_hugs(3))
        finally:
            inp.send_text("\x04")  # Ctrl+D 退出
            t.join(timeout=10)
