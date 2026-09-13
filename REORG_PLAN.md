# mncc 目录整理方案（待执行）

> 生成时间：2026-09-03 ｜ **当前状态：仅方案，未做任何实际改动**
> 执行完本文件后请删除，或不要加入 git（它不进 `docs/`，避免污染整理成果）

---

## 0. 扫描结论

| 项 | 现状 | 结论 |
| --- | --- | --- |
| `mncc/` `tests/` `bench/` | 6 个内聚子包，测试扁平，bench 有 tasks/runner/report/results | **不动**，本来就规范 |
| 根目录 Markdown | **14 个**（13 个过程文档 + README） | 13 个移入 `docs/` |
| `verify_m3.py` | 名字停在 M3，实际已验到 M4 冒烟 | 改名 `scripts/verify.py` |
| 缓存目录 | 11 个 `__pycache__` + `.pytest_cache` / `.ruff_cache` / `mncc.egg-info` | **不动**（已在 gitignore） |
| `bench/results/*.bak` | `real-20260902-192455.server-outage.json.bak` | **不动**（故障留档，未进 git） |
| CI / 打包 | `.github/workflows/ci.yml` 只跑 ruff/pytest/bench mock；`pyproject.toml` 只引用 `README.md` | **不受影响** |

### 为什么移动是安全的

全仓库 **只有 2 个真正的 Markdown 链接**，且都是外链（CI badge、pytest 缓存的说明文件）。
文档之间那 64 处引用**全部是反引号里的纯文本文件名，不是可点击链接**。

→ 结论：**移动后不会有任何链接断裂**。剩下的是纯文本提及的路径会"语义偏移"（例如 `docs/` 里的文档写 `README.md`，实际在 `../README.md`），不影响渲染，只影响按名字找文件。Step 3 可选修正。

---

## 1. 前置：先处理未提交改动

`M6_RETRO.md` 有 1 行未提交改动。先落盘，让"移动"和"改内容"分离，方便回滚。

```bash
cd /c/Users/30990/Desktop/dasi/mncc
git status --short          # 预期： M M6_RETRO.md
git add M6_RETRO.md
git commit -m "docs: M6 复盘定稿"
```

---

## 2. Step 1 — 13 个过程文档移入 `docs/`

**关键：docs/ 内不分子目录、文件名不变**，这样文档之间的互相提及天然继续成立。

```bash
mkdir -p docs

git mv PROMPT.md      docs/PROMPT.md
git mv INTERVIEW.md   docs/INTERVIEW.md
git mv M1_RETRO.md    docs/M1_RETRO.md
git mv M2_RETRO.md    docs/M2_RETRO.md
git mv M2_DESIGN.md   docs/M2_DESIGN.md
git mv M3_RETRO.md    docs/M3_RETRO.md
git mv M3_DESIGN.md   docs/M3_DESIGN.md
git mv M4_RETRO.md    docs/M4_RETRO.md
git mv M4_DESIGN.md   docs/M4_DESIGN.md
git mv M5_RETRO.md    docs/M5_RETRO.md
git mv M5_DESIGN.md   docs/M5_DESIGN.md
git mv M6_RETRO.md    docs/M6_RETRO.md
git mv M6_DESIGN.md   docs/M6_DESIGN.md
```

> M1 只有 RETRO 没有 DESIGN（`M*_DESIGN.md` 惯例自 M2 才建立），所以是 6 个 RETRO + 5 个 DESIGN + 2 个独立文档 = 13。
> README.md **留在根目录**（`pyproject.toml` 的 `readme = "README.md"` 依赖它，且它是项目门面）。

```bash
git commit -m "refactor: 过程文档移入 docs/"
```

---

## 3. Step 2 — `verify_m3.py` → `scripts/verify.py`

### 3.1 移动

```bash
mkdir -p scripts
git mv verify_m3.py scripts/verify.py
```

### 3.2 ⚠️ 必须修的坑：`PROJECT_ROOT`

`verify_m3.py` 第 30 行：

```python
PROJECT_ROOT = Path(__file__).resolve().parent
```

移到 `scripts/` 后，`__file__` 的 parent 变成了 `scripts/`，`PROJECT_ROOT` 会指错地方，脚本必炸。

改成：

```python
PROJECT_ROOT = Path(__file__).resolve().parent.parent   # scripts/ → 仓库根
```

### 3.3 同步更新引用（8 处）

```bash
sed -i 's|verify_m3\.py|scripts/verify.py|g' docs/*.md
sed -i 's|verify_m3 模式|verify 模式|' bench/runner.py
```

涉及位置：

| 文件 | 行 | 说明 |
| --- | --- | --- |
| `docs/M3_RETRO.md` | 28, 66 | 纯文本提及 |
| `docs/M4_DESIGN.md` | 302 | 验收命令 `python verify_m3.py` |
| `docs/M4_RETRO.md` | 34, 71 | 纯文本提及 |
| `docs/M5_DESIGN.md` | 34 | 纯文本提及 |
| `docs/M5_RETRO.md` | 22 | 纯文本提及（无反引号） |
| `docs/M6_DESIGN.md` | 243 | 注：原文此处有笔误 "version verify_m3.py"，一并替换 |
| `scripts/verify.py` | 1 | 自身 docstring |
| `bench/runner.py` | 143 | 注释中的 "verify_m3 模式" |

> `python scripts/verify.py` 是从仓库根执行的，所以文档里写这个命令形式是正确的，无需写 `../`。

```bash
git add -A && git commit -m "refactor: verify_m3.py → scripts/verify.py，修复 PROJECT_ROOT"
```

---

## 4. Step 3 — 修正纯文本提及（可选，非必须）

这一步只影响"人按名字找文件"的体验，不影响任何渲染或链接。**如果嫌麻烦可以整步跳过。**

### 4.1 `docs/` 内提到的 `README.md` → `../README.md`（6 处）

```bash
sed -i 's|`README\.md`|`../README.md`|g' \
  docs/M4_DESIGN.md docs/M5_DESIGN.md docs/M5_RETRO.md \
  docs/M6_DESIGN.md docs/M6_RETRO.md
```

| 文件 | 行 |
| --- | --- |
| `docs/M4_DESIGN.md` | 28 |
| `docs/M5_DESIGN.md` | 25 |
| `docs/M5_RETRO.md` | 3 |
| `docs/M6_DESIGN.md` | 35, 213 |
| `docs/M6_RETRO.md` | 5 |

### 4.2 `README.md` 提到的 `INTERVIEW.md` → `docs/INTERVIEW.md`（2 处）

```bash
sed -i 's|INTERVIEW\.md|docs/INTERVIEW.md|g' README.md
```

| 位置 | 行 |
| --- | --- |
| `README.md` | 9, 204 |

> 注意：这条 sed **不可重复执行**（会把 `docs/INTERVIEW.md` 再替换成 `docs/docs/INTERVIEW.md`）。执行后检查一次。

### 4.3 关于 `mncc/xxx.py`、`bench/runner.py` 这类提及

文档里有几十处这类"代码地图"式提及（如 `docs/INTERVIEW.md` 7 处、`docs/M4_DESIGN.md` 10+ 处）。
**建议不改** —— 它们是描述性文字，读者都理解指的是仓库根；逐条改成 `../mncc/` 反而更难读。
如果将来要把它们变成真链接，再统一处理。

---

## 5. Step 4 — README 加文档索引

移动后根目录只剩 README，它需要承担"指路"职责。在 README 的「架构」章节之后、「设计决策与局限」之前插入：

```markdown
## 文档索引

| 文档 | 内容 |
| --- | --- |
| [PROMPT.md](docs/PROMPT.md) | 开发总纲：M1–M6 里程碑定义与验收标准 |
| [INTERVIEW.md](docs/INTERVIEW.md) | 面试考点清单与答案骨架 |
| [M1 复盘](docs/M1_RETRO.md) | REPL 与 `-p` 非交互模式（M1 无设计文档） |
| [M2 设计](docs/M2_DESIGN.md) ｜ [复盘](docs/M2_RETRO.md) | 工具调用闭环 |
| [M3 设计](docs/M3_DESIGN.md) ｜ [复盘](docs/M3_RETRO.md) | 路径守卫、命令黑名单、diff 预览 |
| [M4 设计](docs/M4_DESIGN.md) ｜ [复盘](docs/M4_RETRO.md) | 两级上下文压缩、token 在线校准 |
| [M5 设计](docs/M5_DESIGN.md) ｜ [复盘](docs/M5_RETRO.md) | bench 20 任务评测体系与跑分 |
| [M6 设计](docs/M6_DESIGN.md) ｜ [复盘](docs/M6_RETRO.md) | MCP 客户端、CI、发布 |

> 以上是**过程文档**，记录决策依据与实测偏差。
> **当前项目状态一律以本 README 为准。**
>
> 一键验收：`python scripts/verify.py`
```

> 这是全项目第一批内部 Markdown 链接，路径务必写对（`docs/` 前缀）。

---

## 6. Step 5 — 验证清单

```bash
python scripts/verify.py         # 预期第 1/2/2.5 层全 PASS（重点验证 3.2 的 PROJECT_ROOT 修复）
python -m pytest -q              # 预期 306 项（304 passed + 2 skipped）
python -m ruff check .           # 预期零报错
python bench/runner.py --mode mock
git status                       # 预期只剩 REORG_PLAN.md 未跟踪
```

最后清理本方案文件：

```bash
rm REORG_PLAN.md
```

---

## 7. 回滚

因为全部用 `git mv` 且每步都已 commit，回滚很安全：

```bash
git log --oneline -5             # 找到整理前的那个 commit
git revert --no-commit <整理开始的commit>..HEAD   # 生成反向提交，保留历史
# 或：git reset --hard <整理前的commit>           # 直接回退，会丢弃之后的提交
```

> ⚠️ `git reset --hard` 会丢弃未提交的工作，用之前先确认 `git status` 干净。

---

## 8. 明确不做的事

- **不动** `mncc/` `tests/` `bench/` 的源码结构
- **不动** 缓存目录与 `mncc.egg-info`（都在 gitignore 里，只是视觉噪音，随时可 `find . -name __pycache__ -exec rm -rf {} +` 清）
- **不动** `bench/results/*.bak`（服务器故障留档，未进 git，删了不可逆）
- **不动** `tests/` 的扁平结构（仅 15 个文件，分组收益不抵改动成本）
- **不改** 设计文档里「状态：已完成」「开发协议」等过程态内容 —— 那是历史记录，保留原貌是对的

---

## 9. 整理后的根目录

```
mncc/
  README.md            # 唯一门面 + 文档索引
  LICENSE
  pyproject.toml
  .gitignore
  docs/                # 13 个过程文档
  scripts/verify.py    # 一键验收（原名 verify_m3.py）
  mncc/                # 源码，6 个子包
  tests/               # 306 项测试
  bench/               # 评测：tasks/ runner.py report.py results/
  .github/workflows/ci.yml
```
