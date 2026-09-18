# INTERVIEW.md — 面试考点清单

> 本项目的"简历级"卖点：**未用现成 Agent 框架**，自建 Agent Loop / 流式 Function
> Calling / 两级压缩 / MCP 客户端，并自建评测体系；开发方式为 AI 辅助编程 + 客观验证。以下按考点给出"答案骨架"，
> 面试时据此展开；每节末尾的「工程取舍」是追问高发区。

## 1. Agent Loop 状态机与退出码契约

- 终态枚举：`completed` / `max_turns` / `budget_exceeded` / `interrupted` / `error`。
  对应退出码：0（completed）/ 1（其余失败）/ 130（SIGINT 惯例）。
  注：`budget_exceeded` 在 REPL 交互模式是 warn（警告一次后继续，模仿 Claude Code），
  只有 `-p`/评测管线保留硬中止——预算策略用 `budget_policy` 参数注入，不设第二条代码路径。
- 状态机驱动评测管线：bench 靠退出码判分，`--stats-json` 把 轮数/token/耗时/状态
  落盘成机器契约（所有 graceful 终态都记账，唯一例外是外部强杀 timeout——进程没机会写）。
- 工程取舍：为什么用退出码而非输出文本判分？——文本不可靠（模型自报"成功"可能是幻觉），
  退出码 + 客观测试是确定性信号。

## 2. tool_calls 消息结构（OpenAI 协议）

- 模型回复 `tool_calls: [{id, function:{name, arguments}}]`；执行后以
  `role="tool"`、`tool_call_id` 关联回填，再送回模型完成多轮工具循环。
- 关键陷阱：`role="tool"` 必须带对应 `tool_call_id`，且顺序/结构非法会导致
  OpenAI 兼容服务端报 400——项目里有一套"中断消息结构保护"专门防这个。
- 工程取舍：工具执行失败（is_error）也回填原文而不是抛异常——模型看到错误原文才能自纠重试，
  这是 agent 可靠性的核心，不是把错误吞掉。

## 3. 流式工具调用分片聚合

- 服务端把一次 tool_call 的 `name`/`arguments` 切成多个 delta 增量下发；
  客户端需要**按 index 聚合**（同 index 的增量拼一起），等 `finish_reason` 落定再整体处理。
- 工程取舍：客户端聚合 vs 业务层感知——聚合放在协议客户端（openai_compat）里，
  业务层（loop）只看到完整工具调用，两层职责单一，也方便换协议。

## 4. 两级压缩的信息损失权衡

- L1 截断：丢弃最旧的 assistant 细节；L2 摘要：把旧历史压成一段摘要（专门摘要 prompt）。
- 权衡本质：保留"当前任务上下文" vs 腾出"窗口空间"；截断丢细节、摘要丢精确度，
  摘要生成本身也耗 token。阈值可配（默认窗口 80% 触发），触发判据优先用每轮 API
  返回的真实 `prompt_tokens`（实测值），本地估算只作首轮兜底——曾因估算偏差 10 倍
  （估算 20k vs 实际 210k）导致压缩从不触发，改用实测值根治。
- 工程取舍：auto 与手动共用同一实现（/compact 手动触发 = 阈值拉低到 0 的 auto）。

## 5. token 估算误差与在线校准

- 字符→token 的经验系数有误差（中文/代码差异大）；早期方案是**在线校准**：
  每次真实 API 用量回填后反推实际系数（EMA 收敛）。
- 后来发现校准收敛慢、单轮 prompt 组成差异大，误差可达 10 倍，于是**压缩决策改用
  真实 `usage.prompt_tokens` 实测值**（每轮响应天然携带），本地估算/校准仅用于状态栏
  与 `/context` 展示口径。面试点：什么时候该"算得准"（决策）、什么时候该"估得快"（展示）。

## 6. MCP 握手流程 + framing（M6 核心）

- framing：`Content-Length: N\r\n\r\n<body>`。为什么长度头而不是行分隔？——
  JSON 正文本身可含 `\r\n`，行分隔不可靠；N 必须按**字节数**（UTF-8 中文 3 字节）。
- 解码要跨 `read()` 分块重组——body 可能被拆到多次读里，必须"读满 N 字节"。
- 握手序列：`initialize`（客户端提议协议版本 + capabilities，服务端回协商结果）
  → `notifications/initialized`（通知，无响应）→ 之后才可 `tools/list` / `tools/call`
  → 收尾 `shutdown`。
- 工程取舍：为什么自建而不引 `mcp` SDK？——项目定位"不用现成框架"，MCP 自建与之一致；
  用 SDK 就把 framing/握手这个深水区外包了。代价是协议演进需自己跟进；用接口隔离，
  未来换 SDK 不动上层。

## 7. 评测方法论

- 成功率定义：**客观断言**（任务自带 pytest，终态全绿）为主，模型自报为辅——
  "幻觉完成"（自报成功、断言挂）是真实抓到的负样本。
- 防 flaky：确定性任务 + 单跑不重试（服务端断供导致整轮作废也不重刷分，
  诚实数据纪律优先于好看数字）。
- 样本量局限：20 任务是"趋势"不是"显著性"；对比时看方向和量级，不看小数点。
- 成本/规模权衡：mock 冒烟（cassette 回放）守管线不腐坏，真实跑分只在本机按需跑。
- `--stats-json`：机器契约设计——状态/轮数/token/耗时/回复长度，一次性落盘，评测可复现。

## 8. 用框架 vs 自建（不用现成框架的理由）

- 教学/简历定位：自建才能讲清 Agent Loop 的每个状态转移；用框架 = 把核心竞争力外包。
- MCP 同理：协议是公开规范（JSON-RPC over stdio），自建成本可控（framing ~30 行、
  四个方法 ~100 行），换来的是对协议的深度理解。
- 代价要诚实：没有框架的并发/容错/协议演进支持，靠自己的抽象层隔离。

## 9. `-p` 与 REPL 的架构分叉

- 共用同一套：load_config / Session / run_agent_loop / 同一工具注册表。
- 只差三件事：输入来源（argv vs 交互输入）、确认策略（ConfirmRefused 硬拒 vs 交互 y/n）、
  输出目的地（stdout 纯净 vs 混排）。单测只测 -p 与可注入的纯函数，REPL 靠手动验收。
- 工程取舍：把"确认"注入为回调（ConfirmFn），工具/loop 不碰终端——
  -p 与 REPL 只是两种不同的确认实现，UI 换法不动核心。

## 10. 用数据说"不"：一轮无效迭代的完整闭环（M5 范例）

- 假设：system prompt 加纪律 7「做完即止」→ 少做无关改动。
- 实验：基线 100% → 迭代 95%（一个任务 22 轮 99.5k tokens，"幻觉完成"被客观断言抓住）。
- 决策：无收益且更贵 → 回滚；对比表与原始数据全部保留，不美化。
- 要点：**任何迭代改动都以 README 对比数据说话**；负样本和正样本一样是证据。

## 11. 会话持久化的协议结构无损序列化

- `/save` 把 `Session` 无损落盘：`messages`（含 assistant 的 `tool_calls` 与 `role=tool`
  的 `tool_call_id`）+ 累计 `usage` + 最近实测上下文，都是普通 dict/list，直接 `json.dumps`。
- 关键陷阱：**resume 后必须能直接续跑 agent 循环**——`tool_calls`/`tool` 消息的配对结构
  若在序列化中丢失，恢复后的第一条请求会被服务端以协议非法拒掉（与考点 2 同源）。
- system 消息**版本演进**：存档不覆盖 system，resume 时用当前 `SYSTEM_PROMPT` 重建——
  纪律文案随版本迭代，不被旧存档冻结。
- 工程取舍：为什么单文件 JSON 而非逐行 JSONL？——messages 是整体列表快照，一次性
  序列化最简单无损；JSONL 适合 append-only 流式日志（如每轮增量落盘），这里不需要。
  另用临时文件 + `os.replace` 原子写，写一半崩溃不留半截存档。

## 12. git 集成的副作用确认边界

- `/commit` 是不可逆历史操作，必须过确认门禁（展示生成的 commit message + y/n）。
- 与 run_command 守卫的边界：`run_command` 是"模型自由拼命令 + 黑名单拦截"，命令文本
  由模型生成、不可信；`mncc/git.py` 是"固定 git 语义封装"，参数由代码拼装、不暴露给
  模型拼接，因此不走黑名单，只需处理 git 不在 PATH / 非仓库 / 提交被拒等预期失败。
- commit message 由 LLM 非流式生成（复用 L2 摘要同款 `complete()`），Conventional Commits
  风格，展示给用户确认后才真正 `git commit`。
- 工程取舍：为什么 /diff /commit 做成斜杠命令而不是普通 tool 暴露给模型？——提交是
  用户授权边界，应由用户显式发起；若交给 agent 在任务循环里自动 commit，就绕过了
  用户对"何时、以什么粒度提交"的控制。

## 13. CLAUDE.md 上下文分层

- 通用 system prompt（框架纪律）与项目级 `CLAUDE.md`（仓库约束）分层注入，Claude Code
  同名惯例；项目指令措辞"优先级高于通用纪律，冲突以项目为准"。
- 关键实现点：拼成**单条** system 消息而非追加第二条——因为 compact/reset 都以
  `messages[0]` 为唯一 system 守位（`compact` 的 `system = old[:1]`、`/clear` 的
  `messages[:1]`），追加第二条会被误当普通消息送进摘要、或被 `/clear` 丢弃。
- 项目指令随 system 守位、**不参与压缩**——仓库约束是长期不变的，不该被压缩成摘要丢失。
- 工程取舍：CLAUDE.md 只做"注入"，不做热重载/变更监听——加载发生在会话创建时，
  复杂度可控；真需要感知文件变更属于后续增强。

## 14. 权限系统分层（命令白名单）

- 判定链四层优先级：内置黑名单（绝对拦截）→ 用户 `deny_commands`（额外拦截）→
  用户 `allow_commands`（免确认）→ 会话内精确串记忆 → 确认。**顺序即安全语义**。
- 不可绕过关系：`allow` 只能把「确认」降为「免确认」，不能把「拦截」升为「放行」；
  `deny` 优先于 `allow`（同时命中 deny 生效）；内置黑名单对 `--yolo` 也不解锁。
- 匹配语义：glob 通配符（`fnmatch.fnmatchcase`，大小写敏感、跨平台一致），
  例如 `pytest*` 命中 `pytest -q`——这是"精确串记忆"的粒度升级，与考点 12 的
  守卫边界同源：白名单用通配符声明"一类命令"，而不是"首 token"（批准 `python -m
  pytest` 绝不连带放行任意 python 代码）。
- 工程取舍：为什么 allow 配置放 config.toml 平铺键而不是 `[permissions]` 段？——
  项目自带的 TOML 子集解析器不支持顶层表，平铺键是不加依赖前提下的最小改动；
  `--yolo` 是全局开关、allow 是细粒度声明，两者互补而非替代。

---

## 附：项目演进与代码位置速查

| 考点 | 代码 | 关键行 |
|---|---|---|
| Agent Loop | `mncc/agent/loop.py` | `run_agent_loop` |
| 压缩 | `mncc/agent/context.py` | L1/L2、校准 |
| 工具门禁 | `mncc/tools/base.py` | `ToolRegistry.execute` |
| 权限分层 | `mncc/safety/guard.py` | `CommandGuard.check`（黑名单→deny→allow→精确串） |
| MCP framing | `mncc/mcp/protocol.py` | `encode_message` / `decode_message` |
| MCP 生命周期 | `mncc/mcp/client.py` | `McpClient.connect/close`、`attach_mcp_tools` |
| 评测 | `bench/runner.py`、`bench/report.py` | 判分与报告 |
| 配置 | `mncc/config.py` | `parse_toml_subset`、`_validate_mcp_servers` |
| 会话持久化 | `mncc/agent/loop.py`、`mncc/cli.py` | `session_to_dict/from_dict`、`save_session/load_session` |
| git 集成 | `mncc/git.py` | `run_git` / `diff` / `commit` |
| 项目记忆 | `mncc/cli.py` | `_load_claude_md` / `_make_system_prompt` |
