"""入口：参数解析、REPL 主循环、-p 非交互模式（§4.1）。

REPL 与 -p 的分叉点：两者共用 load_config / Session / run_agent_loop / 同一套
工具注册表，只差三件事——输入来源（prompt vs argv）、确认策略（交互 y/n vs
ConfirmRefused 硬拒）、输出目的地（stdout+stderr 混排 vs stdout 只留回复）。
这是 §10 INTERVIEW.md 里"-p 模式与 REPL 的架构分叉"的答案骨架。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console

from . import __version__
from . import git as gitlib
from .agent.context import ContextManager
from .agent.loop import (
    BUDGET_WARN,
    STATUS_COMPLETED,
    STATUS_INTERRUPTED,
    LoopResult,
    Session,
    compact_session,
    run_agent_loop,
    session_from_dict,
    session_to_dict,
)
from .config import GLOBAL_CONFIG_PATH, Config, ConfigError, load_config, resolve_api_key
from .llm.client import LLMClient, LLMError
from .llm.openai_compat import OpenAICompatClient
from .mcp import McpClient, McpServerConfig, attach_mcp_tools
from .prompts.system import COMMIT_PROMPT, SYSTEM_PROMPT
from .safety import CommandGuard, PathGuard
from .tools import (
    ConfirmFn,
    ConfirmRefused,
    EditFileTool,
    GrepTool,
    ListDirTool,
    ReadFileTool,
    RunCommandTool,
    Tool,
    ToolRegistry,
    WriteFileTool,
)
from .ui.render import Renderer
from .ui.tui import SlashCompleter, TuiRepl, can_use_fullscreen

HISTORY_PATH = Path.home() / ".mncc" / "history"
SESSIONS_DIR = Path.home() / ".mncc" / "sessions"
CLAUDE_MD_NAME = "CLAUDE.md"

# 会话存档名：限字母/数字/下划线/连字符/点，拒绝路径分隔符与 ..（防穿越）
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_INTERRUPT = 130  # 惯例：被 SIGINT 终止的进程退出码

SLASH_USAGE = """\
/help        显示本帮助
/clear       清空对话历史（保留 system prompt）
/model       查看当前模型；/model <名称> 切换（仅本次会话生效）
/context     查看上下文消息与 token 估算
/compact     手动压缩上下文（生成摘要、保留最近两轮）
/save <名称>  保存当前会话（缺省名 default）
/resume <名称> 恢复会话（缺省名 default）
/diff        查看工作区改动
/commit      基于改动生成提交信息并提交（需确认）
/exit        退出（等价 Ctrl+D）"""


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mncc",
        description="mini Claude Code —— 终端 AI 编程助手（Agent Loop + 流式工具调用 + "
        "上下文压缩 + MCP 客户端 + 评测）",
    )
    parser.add_argument(
        "-p",
        "--print",
        dest="task",
        metavar="任务",
        help="非交互模式：执行单个任务后退出，退出码反映成败（评测管线入口）",
    )
    parser.add_argument("--model", metavar="名称", help="覆盖配置文件中的模型名")
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="跳过所有确认（写入文件等操作将直接执行；评测与脚本化调用必备）",
    )
    parser.add_argument(
        "--stats-json",
        metavar="路径",
        help="评测用（仅 -p 有效）：任务成功结束时把 轮数/token/耗时 写入 JSON 文件",
    )
    parser.add_argument("--version", action="version", version=f"mncc {__version__}")
    return parser


def build_registry(
    root: Path | None = None,
    *,
    allow_commands: tuple[str, ...] = (),
    deny_commands: tuple[str, ...] = (),
) -> ToolRegistry:
    """M3 工具集：六个工具共用同一个安全锚点（工作区 + 命令守卫）。

    所有文件/搜索工具注入同一个 PathGuard 实例——"每一处文件操作都过
    同一道闸门"；RunCommandTool 单独注入 CommandGuard（命令的黑名单与
    授权记忆是会话态，路径守卫只负责文件）。allow_commands/deny_commands
    是用户配置的命令白名单/额外拦截，透传给 CommandGuard。
    M6 的 MCP 远端工具（§5.A）将以 mcp__ 前缀挂到同一个 registry。
    """
    workspace = (root or Path.cwd()).resolve()
    path_guard = PathGuard(workspace)
    registry = ToolRegistry()
    registry.register(ReadFileTool(path_guard))
    registry.register(WriteFileTool(path_guard))
    registry.register(EditFileTool(path_guard))
    registry.register(ListDirTool(path_guard))
    registry.register(GrepTool(path_guard))
    registry.register(
        RunCommandTool(CommandGuard(allow=allow_commands, deny=deny_commands))
    )
    return registry


def _connect_mcp(registry: ToolRegistry, servers: tuple[dict[str, object], ...]) -> list[McpClient]:
    """把 Config.mcp_servers（tuple[dict] 原始结构）转成 McpServerConfig 并 attach。

    返回成功连接的 client 列表；失败的 server 已在 attach 内打警告跳过（D4），
    主流程照常。
    """
    cfgs = [
        McpServerConfig(
            name=entry["name"],
            command=entry["command"],
            args=tuple(entry.get("args") or ()),
        )
        for entry in servers
    ]
    return attach_mcp_tools(registry, cfgs)


def build_prompt_session(completer: object | None = None) -> PromptSession[str] | _FallbackPrompt:
    """输入行：跨会话历史（上箭头）+ 多行输入（§4.1）+ 可选斜杠命令补全。

    多行方案：保持 Enter=发送的单行习惯，另绑定 Esc+Enter / Ctrl+J 插入换行。
    不用 multiline=True（Enter 变换行、Meta+Enter 才发送），因为那会破坏
    大多数单行输入的肌肉记忆。

    Git Bash(mintty)/管道下 prompt_toolkit 无法创建 Win32 控制台缓冲区，
    构造即抛 NoConsoleScreenBufferError——返回 input() 兜底实现，
    保证 REPL 在任何终端可用（§3 的开发环境正是 Git Bash）。
    """
    try:
        bindings = KeyBindings()

        @bindings.add("escape", "enter")
        @bindings.add("c-j")
        def _insert_newline(event: object) -> None:
            buffer = getattr(event, "current_buffer", None)
            if buffer is not None:
                buffer.insert_text("\n")

        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        return PromptSession[str](
            history=FileHistory(str(HISTORY_PATH)),
            key_bindings=bindings,
            completer=completer,
        )
    except Exception:
        return _FallbackPrompt()


class _FallbackPrompt:
    """prompt_toolkit 不可用时的简易输入行（无历史/多行，但永远不会崩）。"""

    def prompt(self, text: str, **_kwargs: object) -> str:
        # **_kwargs 吞掉 bottom_toolbar 等增强参数，保持与 PromptSession.prompt 同签名
        return input(text)


def _session_path(name: str) -> Path:
    """会话存档路径。名字限 [A-Za-z0-9._-]+，防路径穿越。"""
    if not _SESSION_NAME_RE.fullmatch(name):
        raise ValueError(f"会话名只能包含字母/数字/下划线/连字符/点：{name!r}")
    return SESSIONS_DIR / f"{name}.json"


def save_session(session: Session, name: str) -> Path:
    """把当前会话原子写入 ~/.mncc/sessions/<name>.json。"""
    path = _session_path(name)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    data = session_to_dict(session)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # 原子替换：写一半崩溃也不留半截存档
    return path


def load_session(name: str, system_prompt: str) -> Session:
    """读存档并重建 Session；system 消息用当前 SYSTEM_PROMPT 覆盖。"""
    path = _session_path(name)
    if not path.is_file():
        raise ValueError(f"会话 {name!r} 不存在（{path}）")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"会话存档损坏或无法读取：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("会话存档格式错误（顶层不是对象）")
    session = session_from_dict(data)
    # system 消息不随存档覆盖：身份与纪律文案随版本演进，不被旧存档冻结
    session.messages = [
        {"role": "system", "content": system_prompt}
    ] + [m for m in session.messages if m.get("role") != "system"]
    return session


def _hint_pending_changes(renderer: Renderer) -> None:
    """任务结束后检测未提交改动，提示可用 /diff /commit（仅提示，不自动调模型）。"""
    if gitlib.has_changes():
        renderer.hint("检测到未提交的改动，可用 /diff 查看、/commit 提交")


def _load_claude_md() -> str:
    """读取项目根 CLAUDE.md 内容；不存在/为空/读失败返回空串（静默跳过）。"""
    path = Path.cwd() / CLAUDE_MD_NAME
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _make_system_prompt() -> str:
    """SYSTEM_PROMPT 与项目 CLAUDE.md（若存在）拼为单条 system 消息。

    为什么拼进单条而非追加第二条 system：现有 compact/reset 都以 messages[0]
    为唯一 system 消息守位（compact 里 `system = old[:1]`、reset 里
    `messages[:1]`），追加第二条会被误当普通消息送进摘要或被 /clear 丢弃。
    拼成一条后，"项目指令不丢失"由既有 system 守位逻辑天然保证。
    """
    claude_md = _load_claude_md()
    if not claude_md:
        return SYSTEM_PROMPT
    return (
        SYSTEM_PROMPT
        + "\n\n## 项目特定指令（来自项目根 CLAUDE.md）\n"
        + "以下指令由项目维护者提供，优先级高于上述通用纪律，如有冲突以本项目指令为准：\n\n"
        + claude_md
    )


def handle_slash(
    line: str,
    *,
    session: Session,
    client: LLMClient,
    renderer: Renderer,
    context: ContextManager,
) -> bool:
    """处理斜杠命令。返回 False 表示要求退出 REPL。"""
    cmd, _, arg = line.partition(" ")
    cmd, arg = cmd.lower(), arg.strip()

    if cmd == "/help":
        renderer.print_text(SLASH_USAGE)
    elif cmd == "/clear":
        session.reset()
        renderer.hint("已清空对话历史")
    elif cmd == "/save":
        name = arg or "default"
        try:
            path = save_session(session, name)
            renderer.hint(f"会话已保存为 {name}（{path}）")
        except (ValueError, OSError) as exc:
            renderer.hint(f"保存失败：{exc}")
    elif cmd == "/resume":
        name = arg or "default"
        try:
            restored = load_session(name, _make_system_prompt())
            session.messages = restored.messages
            session.total_usage = restored.total_usage
            session.last_prompt_tokens = restored.last_prompt_tokens
            renderer.hint(f"已恢复会话 {name}（{len(session.messages)} 条消息）")
        except (ValueError, OSError) as exc:
            renderer.hint(f"恢复失败：{exc}")
    elif cmd == "/diff":
        try:
            d = gitlib.diff()
        except gitlib.GitError as exc:
            renderer.hint(str(exc))
        else:
            if d.strip():
                renderer.diff(d)
            else:
                renderer.hint("工作区没有改动")
    elif cmd == "/commit":
        try:
            d = gitlib.diff()
        except gitlib.GitError as exc:
            renderer.hint(str(exc))
            return True
        if not d.strip():
            renderer.hint("工作区没有可提交的改动")
            return True
        try:
            result = client.complete(
                [{"role": "system", "content": COMMIT_PROMPT}, {"role": "user", "content": d}]
            )
        except LLMError as exc:
            renderer.hint(f"生成提交信息失败：{exc}")
            return True
        message = result.content.strip()
        if not message:
            renderer.hint("模型未生成提交信息")
            return True
        if renderer.confirm("git commit", message):
            try:
                out = gitlib.commit(message)
                renderer.hint(out or "已提交")
            except gitlib.GitError as exc:
                renderer.hint(str(exc))
        else:
            renderer.hint("已取消提交")
    elif cmd == "/exit":
        return False
    elif cmd == "/model":
        if arg:
            client.model = arg
            renderer.hint(f"模型已切换为 {arg}（仅本次会话生效，未写入配置文件）")
        else:
            renderer.hint(
                f"当前模型：{client.model}\n"
                f"切换：/model <模型名>；持久化请写入 {GLOBAL_CONFIG_PATH}"
            )
    elif cmd == "/context":
        renderer.context_view(
            session.messages,
            session.tokens_estimate(),
            context=context,
            real_tokens=session.last_prompt_tokens,
        )
    elif cmd == "/compact":
        if not compact_session(session, context, client, renderer):
            renderer.hint("当前上下文未达到压缩阈值，无需压缩")
    else:
        renderer.hint(f"未知命令：{cmd}（/help 查看可用命令）")
    return True


def _repl_confirm(renderer: Renderer) -> ConfirmFn:
    """REPL 的确认回调：按工具的 confirm_title/preview 展示（edit 走 diff 高亮）。

    yolo 短路在 registry.execute 里；黑名单短路在 CommandGuard 里，都到不了这里。
    """

    def confirm(tool: Tool, args: dict) -> bool:
        return renderer.confirm(
            tool.confirm_title(args), tool.preview(args), lexer=tool.preview_lexer or None
        )

    return confirm


def _make_context(config: Config) -> ContextManager:
    """压缩参数全部配置驱动（D7），不新增命令行旗标。"""
    return ContextManager(
        model_context_limit=config.model_context_limit,
        compact_threshold=config.compact_threshold,
        summary_max_tokens=config.summary_max_tokens,
    )


def _print_mode_confirm(tool: Tool, args: dict) -> bool:
    """-p 模式的确认回调（M2_DESIGN 决策 1）：无人值守时不允许"静默写文件"。

    以异常硬拒而不是返回 False：返回 False 模型还能换方案继续跑，而 -p 场景
    下正确行为是立即失败并提示 --yolo（验收 2：退出码非 0）。
    """
    raise ConfirmRefused(
        f"非交互模式（-p）默认拒绝{tool.name}操作；"
        "如需自动执行请在命令行加 --yolo，或改用交互模式手动确认"
    )


def run_repl(config: Config, client: LLMClient, registry: ToolRegistry, *, yolo: bool) -> int:
    """交互 REPL 入口：全屏 TUI（Claude Code 风格）为主，不支持时降级行式 REPL。

    两条路径共用同一份 Session / ContextManager / 工具注册表与斜杠命令，只差
    渲染与输入载体——与 -p 模式的"架构分叉"同构（§10 INTERVIEW.md）。
    """
    session = Session(_make_system_prompt())
    context = _make_context(config)
    if can_use_fullscreen():
        return TuiRepl(
            client,
            registry,
            session,
            context,
            max_turns=config.max_turns,
            token_budget=config.token_budget,
            yolo=yolo,
            handle_slash=handle_slash,
        ).run()
    return _run_line_repl(config, client, registry, session, context, yolo=yolo)


def _run_line_repl(
    config: Config,
    client: LLMClient,
    registry: ToolRegistry,
    session: Session,
    context: ContextManager,
    *,
    yolo: bool,
) -> int:
    """降级路径：Git Bash(mintty)/管道等不支持全屏 TUI 时的行式 REPL。

    与原 REPL 行为一致，提示符改为 Claude-Code 风格的 `>`，并注入斜杠命令
    Tab 补全；多行输入、底部状态栏、斜杠命令、确认策略均不变。
    """
    renderer = Renderer()
    renderer.banner(__version__, client.model, config.base_url)
    prompt_session = build_prompt_session(completer=SlashCompleter())
    if isinstance(prompt_session, _FallbackPrompt):
        renderer.hint(
            "当前终端不支持高级输入（历史/多行），已用简易模式；"
            "Windows Terminal / cmd 下体验完整功能"
        )

    def toolbar() -> HTML:
        # 状态栏常驻（Claude Code 式）：上下文占用优先用最近请求的实测
        # prompt_tokens——估算曾偏差 10 倍，实测才反映真实窗口压力；
        # 无实测值（首轮/端点不回 usage）时回退估算并标注 ≈
        real = session.last_prompt_tokens
        if real is not None:
            used, token_text = real, f"{real:,} tokens"
        else:
            used = session.tokens_estimate()
            token_text = f"≈{used:,} tokens"
        limit = context.model_context_limit
        pct = f" · 上下文 {used / limit:.0%}" if limit else ""
        return HTML(
            f"<style fg='#7f7f7f'> {client.model} · 消息 {len(session.messages)}"
            f" · {token_text}{pct} · Esc+Enter 换行 · /help</style>"
        )

    while True:
        try:
            line = prompt_session.prompt("> ", bottom_toolbar=toolbar)
        except KeyboardInterrupt:
            # §4.1：Ctrl+C 中断当前任务但不退出 REPL
            renderer.hint("已取消本次输入（Ctrl+C 不退出；/exit 或 Ctrl+D 退出）")
            continue
        except EOFError:
            break

        text = line.strip()
        if not text:
            continue
        if text.startswith("/"):
            if not handle_slash(
                text, session=session, client=client, renderer=renderer, context=context
            ):
                break
            continue

        session.add_user(text)
        # 任务级失败（max_turns/预算/错误）只体现在 status 与已渲染的错误面板，
        # REPL 不退出——下一句对话仍然可用（§4.2）
        run_agent_loop(
            client,
            renderer,
            session,
            registry,
            max_turns=config.max_turns,
            token_budget=config.token_budget,
            confirm=_repl_confirm(renderer),
            yolo=yolo,
            context=context,
            budget_policy=BUDGET_WARN,
        )
        _hint_pending_changes(renderer)

    renderer.hint("再见！")
    return EXIT_OK


def run_print_mode(
    config: Config,
    client: LLMClient,
    task: str,
    registry: ToolRegistry,
    *,
    yolo: bool,
    stats_json: str | None = None,
) -> int:
    """mncc -p：一次性执行。stdout 只有模型回复，进度与错误走 stderr（§4.1）。"""
    stderr_console = Console(stderr=True)
    renderer = Renderer(usage_console=stderr_console, error_console=stderr_console)
    session = Session(_make_system_prompt())
    session.add_user(task)
    context = _make_context(config)

    result = run_agent_loop(
        client,
        renderer,
        session,
        registry,
        max_turns=config.max_turns,
        token_budget=config.token_budget,
        confirm=_print_mode_confirm,
        yolo=yolo,
        context=context,
    )
    if result.status == STATUS_INTERRUPTED:
        stderr_console.print("[yellow]已中断[/yellow]")
        if stats_json:
            _write_stats(stats_json, result)
        return EXIT_INTERRUPT
    if result.status != STATUS_COMPLETED:
        # max_turns / budget_exceeded / error 都按失败计：bench 靠退出码判分
        if stats_json:
            _write_stats(stats_json, result)
        return EXIT_FAIL
    if stats_json:
        _write_stats(stats_json, result)
    return EXIT_OK


def _write_stats(path: str, result: LoopResult) -> None:
    """D4：评测记账的机器可读契约。进程能正常退出的所有终态都落盘（status 字段
    区分 completed/max_turns/budget_exceeded/interrupted/error）——失败任务的
    轮数/token 同样是归因数据；唯一例外是外部强杀（timeout）：进程没机会写，
    由 bench runner 自行记录。"""
    payload = {
        "status": result.status,
        "turns": result.turns,
        "prompt_tokens": result.total_usage.prompt_tokens,
        "completion_tokens": result.total_usage.completion_tokens,
        "total_tokens": result.total_usage.total_tokens,
        "elapsed": round(result.elapsed, 2),
        "chars": len(result.content),
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _force_utf8_stdio() -> None:
    # Windows 控制台默认 GBK，统一 UTF-8 避免乱码（§3）；不可重配时静默跳过
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _print_startup_error(exc: Exception) -> None:
    console = Console(stderr=True)
    console.print(f"[red]配置错误：[/red]{exc}")
    console.print(
        f"[dim]示例（{GLOBAL_CONFIG_PATH} 或项目目录 .mncc.toml）：\n"
        'base_url = "https://open.bigmodel.cn/api/paas/v4/"\n'
        'model = "glm-4.6"\n'
        "export MNCC_API_KEY=sk-xxx[/dim]"
    )


def main(argv: Sequence[str] | None = None) -> int:
    _force_utf8_stdio()
    args = build_arg_parser().parse_args(argv)

    try:
        config = load_config({"model": args.model} if args.model else None)
        api_key = resolve_api_key(config)
    except ConfigError as exc:
        _print_startup_error(exc)
        return EXIT_FAIL

    client = OpenAICompatClient(base_url=config.base_url, api_key=api_key, model=config.model)
    registry = build_registry(
        allow_commands=config.allow_commands, deny_commands=config.deny_commands
    )
    mcp_clients = _connect_mcp(registry, config.mcp_servers) if config.mcp_servers else []
    try:
        if args.task is not None:
            return run_print_mode(
                config, client, args.task, registry, yolo=args.yolo, stats_json=args.stats_json
            )
        try:
            return run_repl(config, client, registry, yolo=args.yolo)
        except KeyboardInterrupt:  # 流式渲染过程中的 Ctrl+C 兜底
            return EXIT_INTERRUPT
    finally:
        # D4/D5：-p 与 REPL 两种退出都统一关闭全部 MCP client（shutdown+terminate 防僵尸）
        for mcp_client in mcp_clients:
            mcp_client.close()


if __name__ == "__main__":
    raise SystemExit(main())
