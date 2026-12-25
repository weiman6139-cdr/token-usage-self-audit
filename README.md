# token-usage-self-audit

一个适用于 **Hermes、Claude Code、Codex、OpenClaw、Orca bots 及各类自建 Agent/Bot** 的 **Token 用量自审、体检报告与优化方案 Skill**。

核心认知来自实战账单复盘《AI 的隐性账单》：
> **AI 的账单，不是按你问了多少算的，是按它每轮要重读多少算的。**
> 在开启前缀缓存（Prompt Caching）的模型上，90%+ 的 Token 往往只占 20%～30% 的费用——**省 Token ≠ 省钱**。

---

## 效果预览

下面是脚本在真实 Hermes 档案（近 30 天 / 19 场会话 / 1147 次调用）上跑出的体检报告截图：

**① 核心账本拆解：Token 去哪了 vs 钱花在哪了**

![核心账本拆解](docs/preview-ledger.png)

**② 六项浪费信号体检看板 + 调用轮数分桶**

![体检看板](docs/preview-dashboard.png)

---

## 核心价值：三步交付闭环

这个 Skill 不只输出冷冰冰的统计数字，而是帮用户完成从排查到落地的完整闭环：

1. **自查清单**：先核对数据源、时间窗口、模型单价与口径（区分平台总账 vs 本地明细），守住「不丢信息、不砍能力、不破缓存」红线。
2. **完整体检报告**：一键生成带**综合评级（A–D）**、**Token/费用双表**、**六项浪费信号红黄绿灯看板**、**高消耗会话 Top N** 以及可选的 **Skill 治理清单（长期 0 调用 / 同名重复 / 疑似冲突候选对）** 的 Markdown 体检报告。
3. **个性化建议方案**：根据命中的红/黄灯项自动匹配 **A 级零影响 / B 级需确认（含压缩阈值分层）/ C 级避坑** 方案，并附「高频三问答疑」与「7 天复测对照表」。

---

## 支持的 Agent 与数据源

| Agent / 场景 | `--format` 参数 | 默认路径 / 接入方式 |
|---|---|---|
| **Hermes** | `hermes` | `$HERMES_HOME/state.db` 或 `~/.hermes/state.db`（自动兼容多版本 schema） |
| **Claude Code** | `claude-code` | `~/.claude/projects/**/*.jsonl` |
| **Codex CLI** | `codex` | `~/.codex/sessions/**/*.jsonl` |
| **OpenClaw / Orca bots / 自建 Bot** | `jsonl` | 任意按标准字段导出的 `.jsonl` 文件或目录 |
| **自动识别** | `auto`（默认） | 按路径后缀或本机目录自动匹配 |

---

## 目录结构

```text
token-usage-self-audit/
├── README.md                                  # 开源说明、多 Agent 接入与快速上手
├── SKILL.md                                   # Agent 执行规范（三阶段闭环交付）
├── docs/                                      # README 效果预览截图
├── references/
│   └── schema-and-troubleshooting.md          # 多 Agent 日志格式、Schema 兼容与误区速查
└── scripts/
    ├── decompose_usage.py                     # 多 Agent 用量拆解、体检评分与 Markdown 报告生成（纯标准库）
    ├── audit_skills.py                        # Skill 治理自查（0 调用清单 + 同名重复 + 疑似冲突初筛）
    └── context_usage_alert.py                 # 超阈值只读提醒脚本（支持 cron no_agent）
```

---

## 环境要求

- **Python 3.9+**（**零第三方依赖**，纯标准库即可完成回归拟合、体检打分与报告生成）

---

## 快速开始

### 1. 一键生成完整体检报告（Markdown）

```bash
# 自动探测本机数据源，生成完整体检报告与建议方案
python3 scripts/decompose_usage.py --days 30 --report-md ./token_health_report.md

# 联动 Skill 治理体检（同时查出长期 0 调用、同名重复与疑似冲突的 Skill）
python3 scripts/decompose_usage.py --days 30 \
  --skills-dir ~/.agents/skills --skills-dir ~/.hermes/skills \
  --report-md ./token_health_report.md

# 或单独运行 Skill 治理自查
python3 scripts/audit_skills.py --days 30 --skills-dir ~/.agents/skills

# 体检 Claude Code（可按实际模型传入单价，单位 $/1M tokens）
python3 scripts/decompose_usage.py --format claude-code --days 30 \
  --in-price 3.0 --cache-price 0.30 --out-price 15.0 \
  --report-md ./claude_code_health_report.md

# 体检 Codex CLI
python3 scripts/decompose_usage.py --format codex --days 30 \
  --report-md ./codex_health_report.md

# 体检 OpenClaw / Orca bots / 自建 Bot（通用 JSONL）
python3 scripts/decompose_usage.py --format jsonl --input ./my_bot_usage.jsonl --days 30 \
  --report-md ./bot_health_report.md
```

### 2. 通用 JSONL 格式示例（OpenClaw / Orca bots / 自建 Bot）

只需每行一条 JSON，包含以下常用字段即可直接接入：

```json
{"session_id": "s001", "source": "my-bot", "timestamp": 1766600000, "role": "user", "content": "帮我总结这段日志"}
{"session_id": "s001", "source": "my-bot", "timestamp": 1766600005, "role": "tool", "tool_name": "terminal", "content": "...工具返回..."}
{"session_id": "s001", "source": "my-bot", "timestamp": 1766600010, "role": "assistant", "content": "总结如下...", "input_tokens": 1200, "cache_read_tokens": 48000, "output_tokens": 350}
```

### 3. 启用「超阈值只提醒」脚本（Hermes 可选）

```bash
# 调试查看当前活跃会话的上下文体积
python3 scripts/context_usage_alert.py --debug --db /path/to/state.db

# 正式运行（默认 150k / 220k / 300k 三档，未超阈值 stdout 为空）
python3 scripts/context_usage_alert.py --db /path/to/state.db --bands 150000,220000,300000
```

---

## 安全与隐私说明

- 所有脚本均以**只读模式**读取本地日志/数据库，绝不修改历史消息或配置文件。
- `decompose_usage.py` 默认隐藏会话原始标题，仅输出脱敏短 ID；只有在本地主动传入 `--show-titles` 时才显示标题。
- 报告中的费用为按公开单价估算，若平台账单包含多模型或未落库请求，请以 API 服务商控制台实扣为准。
