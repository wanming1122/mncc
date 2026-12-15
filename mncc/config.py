"""配置加载：内置默认 → ~/.mncc/config.toml → 项目 ./.mncc.toml → 环境变量 → 命令行。

TOML 解析直接用标准库 tomllib（3.11+；requires-python 已提到 3.11——3.10 将于
2026-10 EOL）。曾自带的 ~130 行 TOML 子集解析器就此退役：标准库零依赖、覆盖
完整语法（含内联表、下划线数字、行尾注释）。解析失败统一转成带来源的
ConfigError：配置文件宁可失败得早。
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

GLOBAL_CONFIG_PATH = Path.home() / ".mncc" / "config.toml"
PROJECT_CONFIG_NAME = ".mncc.toml"

# api_key 不落盘（§4.6）：配置里只写环境变量名。api_key_env 为空时按此顺序探测。
API_KEY_ENV_FALLBACKS = ("MNCC_API_KEY", "OPENAI_API_KEY", "ZHIPUAI_API_KEY", "GLM_API_KEY")
# 文件之后、命令行之前的环境变量覆盖，便于 CI 与一次性试用
ENV_OVERRIDES = {"base_url": "MNCC_BASE_URL", "model": "MNCC_MODEL"}


class ConfigError(Exception):
    """配置文件/环境变量有问题。message 面向用户，必须可直接照做。"""


@dataclass(frozen=True)
class Config:
    base_url: str = "https://open.bigmodel.cn/api/paas/v4/"
    model: str = "glm-4.6"
    api_key_env: str = ""
    max_turns: int = 25
    token_budget: int = 200_000
    # ---- M4：两级压缩（全部可被旧配置文件忽略，见 D7）----
    model_context_limit: int = 128_000
    compact_threshold: float = 0.8
    summary_max_tokens: int = 500
    # ---- M6：MCP server 列表（D2）。cli 层再转成 McpServerConfig，避免反向依赖 mcp 包 ----
    mcp_servers: tuple[dict[str, object], ...] = ()
    # ---- 命令权限白名单（glob 通配符）：allow 免确认、deny 额外拦截。
    # 平铺键而非 [permissions] 段：保持配置文件扁平，与既有配置文件兼容 ----
    allow_commands: tuple[str, ...] = ()
    deny_commands: tuple[str, ...] = ()


_CONFIG_FIELDS = {f.name for f in fields(Config)}

# D2：name 限小写字母/数字/下划线/连字符，防命名空间注入（mcp__ 前缀冲突）
_MCP_NAME_RE = re.compile(r"^[a-z0-9_-]+$")


def parse_toml(text: str, *, source: str = "<string>") -> dict[str, Any]:
    """解析 TOML 配置文本；任何解析错误都转成带来源的 ConfigError。"""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{source}: {exc}") from exc


def load_config(
    cli_overrides: Mapping[str, Any] | None = None,
    *,
    global_path: Path | None = None,
    project_path: Path | None = None,
) -> Config:
    """按 默认值 → 全局 → 项目 → 环境变量 → 命令行 合并配置（§4.6）。"""
    global_path = global_path or GLOBAL_CONFIG_PATH
    project_path = project_path or Path.cwd() / PROJECT_CONFIG_NAME

    raw: dict[str, Any] = {}
    for path in (global_path, project_path):
        if path.is_file():
            raw.update(parse_toml(path.read_text(encoding="utf-8"), source=str(path)))
    for cfg_key, env_name in ENV_OVERRIDES.items():
        env_value = os.environ.get(env_name)
        if env_value:
            raw[cfg_key] = env_value
    if cli_overrides:
        raw.update({k: v for k, v in cli_overrides.items() if v})

    unknown = set(raw) - _CONFIG_FIELDS
    if unknown:
        raise ConfigError(
            f"未知的配置项：{', '.join(sorted(unknown))}；"
            f"支持的配置项：{', '.join(sorted(_CONFIG_FIELDS))}"
        )
    for key in ("base_url", "model", "api_key_env"):
        if key in raw and not isinstance(raw[key], str):
            raise ConfigError(f"配置项 {key} 必须是字符串")
    for key in ("max_turns", "token_budget", "model_context_limit", "summary_max_tokens"):
        if key in raw:  # 缺省键走 dataclass 默认值，不参与校验
            value = raw[key]
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigError(f"配置项 {key} 必须是正整数")
    if "compact_threshold" in raw:
        value = raw["compact_threshold"]
        # 阈值与代码里 * threshold 同构（D7）：float 且 0 < t <= 1
        if not isinstance(value, float) or not 0 < value <= 1:
            raise ConfigError("配置项 compact_threshold 必须是 0 到 1 之间的小数（不含 0）")
    if "mcp_servers" in raw:
        raw["mcp_servers"] = _validate_mcp_servers(raw["mcp_servers"])
    for key in ("allow_commands", "deny_commands"):
        if key in raw:
            raw[key] = _validate_string_list(key, raw[key])

    config = Config(**raw)  # type: ignore[arg-type] # 各键的类型已逐项校验
    if not config.base_url.strip():
        raise ConfigError("base_url 不能为空")
    return config


def _validate_string_list(key: str, value: object) -> tuple[str, ...]:
    """校验字符串数组配置（allow_commands/deny_commands 用）：必须为数组、元素全为字符串。"""
    if not isinstance(value, list):
        raise ConfigError(f"配置项 {key} 必须是字符串数组")
    if any(not isinstance(item, str) for item in value):
        raise ConfigError(f"配置项 {key} 的数组元素必须是字符串")
    return tuple(value)


def _validate_mcp_servers(value: object) -> tuple[dict[str, object], ...]:
    """D2 校验：数组、每项为内联表；name/command 非空字符串、name 限 [a-z0-9_-]+、
    args 为字符串数组。返回 tuple[dict] 原始结构，由 cli 层转换，避免 config 依赖 mcp 包。"""
    if not isinstance(value, list):
        raise ConfigError("配置项 mcp_servers 必须是数组")
    validated: list[dict[str, object]] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ConfigError(f"配置项 mcp_servers[{idx}] 必须是内联表 {{ name, command, args }}")
        name = entry.get("name")
        command = entry.get("command")
        args = entry.get("args", [])
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"配置项 mcp_servers[{idx}] 的 name 必须是非空字符串")
        if not _MCP_NAME_RE.fullmatch(name):
            raise ConfigError(
                f"配置项 mcp_servers[{idx}] 的 name 只能包含小写字母/数字/下划线/连字符：{name!r}"
            )
        if name in seen_names:
            # 重名会让 mcp__<server>__<tool> 命名空间撞名：第二个 server 的工具
            # 注册时抛 ValueError，启动直接崩，所以配置期就拒绝
            raise ConfigError(
                f"配置项 mcp_servers[{idx}] 的 server 名重复：{name!r}（每台 server 需唯一）"
            )
        seen_names.add(name)
        if not isinstance(command, str) or not command.strip():
            raise ConfigError(f"配置项 mcp_servers[{idx}] 的 command 必须是非空字符串")
        if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
            raise ConfigError(f"配置项 mcp_servers[{idx}] 的 args 必须是字符串数组")
        validated.append({"name": name, "command": command, "args": list(args)})
    return tuple(validated)


def resolve_api_key(config: Config) -> str:
    """从环境变量解析 API key（不落盘）。失败时报错列出尝试过的变量名。"""
    names = (config.api_key_env,) if config.api_key_env else API_KEY_ENV_FALLBACKS
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise ConfigError(
        f"未找到 API key。请设置环境变量 {' 或 '.join(names)}"
        "（或在 ~/.mncc/config.toml 中用 api_key_env 指定变量名）"
    )
