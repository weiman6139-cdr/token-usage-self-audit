---
name: token-usage-self-audit
description: 面向 Hermes、Claude Code、Codex、OpenClaw、Orca bots 及各类开发/对话 Agent 的 Token 用量自审、体检诊断与优化方案 Skill。当用户问「为什么 token/费用这么高」「钱花在哪」「怎么优化上下文」「压缩阈值怎么设」「给我做一份 Token 体检报告」时使用。交付闭环：自查清单 → 完整体检报告（含评级与六项红黄绿灯）→ A/B/C 分级建议方案，全程以「不丢关键信息、不削减能力、不影响日常体验」为硬边界。
---

# Token 用量自审、体检报告与优化方案（token-usage-self-audit）

> 核心心智：**AI 的账单，不是按你问了多少算的，是按它每轮要重读多少算的。**
> **省 token ≠ 省钱**：在支持前缀缓存（Prompt Caching）的模型上，90%+ 的 token 往往只占 20%～30% 的费用；真正花钱的大头是「新内容 + 输出 + 长会话滚雪球」。

本 Skill 适用于所有基于大模型的个人 Agent、Bot 与开发 Agent（内置 `hermes`、`claude-code`、`codex`、`jsonl` 四种数据源适配器），强制要求按**三阶段闭环**交付，绝不只丢一堆原始数字：

1. **阶段一：自查清单**（先核对口径、数据源、计费单价与安全红线）
2. **阶段二：完整体检报告**（体检评级 + Token/费用双表 + 六项浪费信号红黄绿灯看板 + 高消耗会话 Top N）
3. **阶段三：个性化建议方案**（基于命中的红/黄灯项输出 A/B/C 分级方案 + 上下文压缩阈值与只提醒配置 + 7 天复测对照表）

---

## 0. 硬边界（动手前必过）

在「不丢关键信息、不削减能力、不影响日常体验」约束下，以下操作**禁止直接执行**（只可作为提醒或写进 B 级「需用户确认」）：

1. **会改写已发送历史**（如 `micro_compact`、主动裁剪旧消息、高频自动压缩）→ 破坏前缀缓存命中，反而更贵且有损。
2. **会在当前环境首次引入有损压缩** → 先查历史压缩触发条数；若为 0，大幅压低阈值等于首次引入失真风险。
3. **会删减工具或检索能力** → 不靠砍能力凑省钱数字。
4. **需要安装黑盒第三方上下文裁剪插件** → 风险与收益不成正比。

> **判断口诀**：会不会截断？会不会丢信息？会不会少能力？只要有一个「会」，就停下来，改为**只提醒**或交由用户拍板。

---

## 1. 阶段一：自查清单（先对齐口径与数据源）

运行分析前，先向用户核对或自动探测以下 4 项：

| 自查项 | 核对内容 |
|---|---|
| **数据源与格式** | 自动识别或显式指定 `--format`：`hermes`（`state.db`）、`claude-code`（`~/.claude/projects`）、`codex`（`~/.codex/sessions`）、`jsonl`（OpenClaw / Orca bots / 自建 Bot 导出日志） |
| **统计时间窗口** | 默认近 30 天（`--days 30`），与平台账单周期保持一致 |
| **计费单价口径** | 默认按公开参考价（`--in-price 0.14 --cache-price 0.0028 --out-price 0.28`）估算；若用户使用 Claude/GPT/Gemini 等模型，按对应官网单价传入 |
| **总账与明细边界** | 若用户提供了 API 平台总账单，明确区分「平台实扣总账」与「本地会话库拆解样本」，绝不混口径 |

### 一键运行脚本生成体检数据与完整报告

```bash
# 自动探测数据源，并在终端输出摘要 + 生成完整 Markdown 体检报告
python3 scripts/decompose_usage.py --days 30 --report-md ./token_health_report.md

# 联动 Skill 治理体检（盘点 0 调用 / 同名重复 / 疑似冲突候选对）
python3 scripts/decompose_usage.py --days 30 \
  --skills-dir ~/.agents/skills --skills-dir ~/.hermes/skills \
  --report-md ./token_health_report.md

# 单独运行 Skill 治理自查
python3 scripts/audit_skills.py --days 30 --skills-dir ~/.agents/skills

# 指定 Claude Code / Codex / Hermes / 通用 JSONL
python3 scripts/decompose_usage.py --format claude-code --days 30 --report-md ./report.md
python3 scripts/decompose_usage.py --format codex --days 30 --report-md ./report.md
python3 scripts/decompose_usage.py --format hermes --input /path/to/state.db --days 30 --json
python3 scripts/decompose_usage.py --format jsonl --input ./bot_usage.jsonl --days 30 --report-md ./report.md
```

> 所有脚本均为纯 Python 3.9+ 标准库、只读模式运行；默认隐藏会话标题以防隐私泄露（传 `--show-titles` 才显示）。Schema 兼容与适配器格式详见 `references/schema-and-troubleshooting.md`。

---

## 2. 阶段二：完整体检报告（必须包含的四大板块）

拿到脚本输出（或 `--report-md` 生成的初稿）后，Agent 需结合用户具体工作场景，交付一份完整、通俗、有证据的体检报告：

### 2.1 体检评级与一句话结论
- 给出综合评级（`A · 健康良好` / `B · 轻度虚胖` / `C · 中度滚雪球` / `D · 明显浪费`）。
- 用一句大白话点明当前最主要的成本杠杆，例如：「你 96% 的 token 都在走便宜的缓存读，真正把账单拉高的是少数超长会话和反复抓进来的新内容。」

### 2.2 账单拆解双表（Token 去哪了 vs 钱花在哪了）
- **Token 三部分构成表**：固定前缀（开口起步价，回归拟合 `Y = a·calls + b·X`） / 动态上下文（随轮数重发滚雪球，自动区分 `assistant`、`user`、`skill_preload` 与各工具返回） / 输出与思考。
- **三笔钱分账表**：新内容（未命中输入）/ 缓存读（重读历史，通俗类比：会计翻旧账本打折）/ 输出（单价最高）。

### 2.3 六项浪费信号红黄绿灯看板
逐项亮灯并给实测数字：
1. **长会话滚雪球**：`101+ 次` 会话 Token 占比 + `>=12 次` 会话首末动态历史涨幅。
2. **短会话碎片化（反向边界）**：`1–10 次` 小会话的 Token 占比 vs 费用占比（避免用户走极端“一句开一个新窗口”）。
3. **技能整篇预载（`skill_preload`）**：首轮全量塞入超大 Skill 并每轮重发的占比。
4. **同会话重复加载**：同一会话内重复 `skill_view` 或反复贴同一长文档的次数。
5. **工具返回与输出控长**：工具返回长度 p50 / p95 / p99 及 `>12k` 占比（判断是否值得调 `tool_output.max_bytes`）+ 输出费用占比。
6. **自动压缩触发现状**：统计窗口内压缩触发次数（常见默认 0.5 阈值导致 30 天 0 触发）。

### 2.4 高消耗会话 Top N（脱敏展示）
列出耗量靠前的会话短 ID、来源、调用次数、Token 占比与估算费用，帮用户定位到底是哪类任务在持续吃量。

### 2.5 Skill 治理清单（可选：传入 `--skills-dir` 或运行 `audit_skills.py` 时输出）
- **脚本确定性筛查**：输出近 N 天 **0 调用 Skill 清单**（附每轮占用的固定前缀索引估算 token）、**同名/多版本重复**、**正文超大 `SKILL.md`（>=15k 字符）**、以及**描述高度重叠候选对**。
- **Agent 语义裁决（关键步骤）**：脚本筛出「疑似重叠/潜在冲突候选对」后，Agent 只读取这几对候选的 `SKILL.md` 核心规则段落，判断它们是否存在触发抢占或指令打架（例如一个要求直接改文件、另一个要求先出大纲），并将明确结论回填进体检报告。
- **红线**：所有停用、合并或归档 Skill 的动作一律归 **B 级（需用户确认）**，绝不自动删除用户的 Skill。

---

## 3. 阶段三：个性化建议方案（严格按风险分级 + 可复测）

**严禁给千篇一律的泛泛建议**——必须根据阶段二命中的红/黄灯项，输出针对性的 A / B / C 三级执行方案：

### A 级：零影响（不丢信息、不降能力，立刻可执行）
- **一件事一个会话，换话题前先交接**：判断标准只有一句——「下一句和上一句是不是同一件事？」不是就让 AI 用 100 字总结现状，贴进新会话开头。
- **同会话不重贴文档/大日志**：同一会话直接引用前文段落；跨会话只摘要用的几百字。
- **管住输出与工具大返回**：日常问答和定时任务明确字数上限（如 200 字内先给结论）；大日志先落盘再 `head`/`grep` 提取关键片段。
- **避免过度碎片化**：同一任务的连续追问留在同一会话复用缓存；纯搬运型定时任务改为 `no_agent` 脚本直跑。
- **按需清理 0 调用延迟工具目录**（仅 Hermes 且版本支持时）：验证 `tools.tool_search.listing off` 并用 `prompt-size` 核对字节数变化，无效则立即回滚。

### B 级：需用户确认（涉及压缩阈值或行为变化）
- **上下文压缩阈值分层方案**：
  - **保守兜底档（首选）**：保持自动压缩不动，先上「只提醒脚本」（见第 4 节）+ 必要时由用户手动发 `/compress here 2`（注意斜杠命令需用户本人发送，Agent 不可代发）。
  - **防失控兜底档**：将 `compression.threshold_tokens` 设为略高于当前峰值（如 `300k–350k`），平时不打扰、极端长会话才兜底。
  - **主动控本档**：设为 `120k–150k`（配 `protect_last_n: 20`、`protect_first_n: 3`、`target_ratio: 0.2`），需用户接受早期记录转为摘要。
- **拆分巨型 Skill**：若 `skill_preload` 亮红灯，把超大 Skill 拆成精简 `SKILL.md` + `references/` 按需读取。

### C 级：明确不做（避坑说明）
- 禁止开启 `micro_compact` 或每轮改写已发送历史（破坏前缀缓存）。
- 禁止把自动压缩阈值压到 `<100k`（高频失真 + 缓存反复重建）。
- 禁止安装黑盒第三方上下文裁剪插件。

### 附：三个高频疑问答疑 + 7 天复测对照表
报告末尾固定附上用户最关心的三问（同会话重贴文档 / 换话题旧上下文 / 新开会话丢不丢记忆）以及「调整前 vs 7 天后复测」对比表，让优化效果可验证。

---

## 4. 超阈值只提醒方案（可选落地）

适用于 Hermes `state.db` 的只读监控脚本 `scripts/context_usage_alert.py`（未超阈值时 `stdout` 为空，配合 `no_agent=true` 定时任务零打扰）：

```bash
# 调试查看当前活跃会话上下文估算
python3 scripts/context_usage_alert.py --debug --db /path/to/state.db

# 正式运行（默认 150k / 220k / 300k 三档，同会话同档位只提醒一次）
python3 scripts/context_usage_alert.py --db /path/to/state.db --bands 150000,220000,300000
```

> 改配置硬规则：修改任何 `config.yaml` 前必须先备份（`cp config.yaml config.yaml.bak.<ts>`），优先用官方 CLI 变更并回读确认，不在运行中的网关进程内强制自重启。

---

## 5. 收尾自检清单

- [ ] 是否完整交付了「自查清单 → 完整体检报告（含评级与六项红黄绿灯）→ 个性化分级方案」三阶段？
- [ ] 是否同时呈现了「Token 占比」与「费用占比」，并交代了单价估算与平台总账的口径边界？
- [ ] 是否明确列出了「不建议做的项」（`micro_compact`、大幅降阈值、黑盒插件）及原因？
- [ ] 若配置了提醒脚本，是否用 `--debug` 跑通并验证未超阈值时无多余输出？
- [ ] 所有配置改动是否留有备份与回滚命令？
