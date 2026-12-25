# 多 Agent 数据源适配、Schema 兼容与常见误区速查

本文整理各主流 Agent 的日志结构、数据库 Schema 兼容经验、单价参考与常见误区，供 Agent 在执行 `token-usage-self-audit` 时按需查阅。

---

## 1. 四种内置数据源适配器说明

| `--format` | 适用对象 | 读取内容 |
|---|---|---|
| `hermes` | Hermes 主部署 / 多 Profile 部署 | SQLite `state.db` 中的 `sessions` 与 `messages` 表（只读打开） |
| `claude-code` | Claude Code | `~/.claude/projects/**/*.jsonl` 中的 `message.usage`（`input_tokens` / `cache_read_input_tokens` / `cache_creation_input_tokens` / `output_tokens`）与 `tool_use` / `tool_result` / `thinking` 块 |
| `codex` | Codex CLI | `~/.codex/sessions/**/*.jsonl` 中的 `event_msg`（`token_count`）与 `response_item`（`message` / `function_call_output`） |
| `jsonl` | OpenClaw、Orca bots、自建 Bot | 任意按标准字段导出的 `.jsonl` 文件或目录 |

### 通用 `jsonl` 字段约定
每行一条 JSON 记录，支持以下字段：
- 必填：`session_id`（字符串）、`role`（`user` / `assistant` / `tool`）
- 推荐：`source`（来源标签）、`timestamp`（Unix 秒/毫秒或 ISO8601）、`content`（文本或 content block）、`tool_name`
- 用量字段（挂在每次模型调用对应的行上即可）：`input_tokens`（未命中输入）、`cache_read_tokens`、`cache_write_tokens`、`output_tokens`、`reasoning_tokens`、`compressed_summary`（布尔）

---

## 2. Hermes SQLite Schema 常见差异与兼容策略

执行自定义 SQL 前应先用 `PRAGMA table_info(sessions)` 和 `PRAGMA table_info(messages)` 探测字段。脚本已内置全部兜底：

| 常见差异 | 可能引发的问题 | 兼容处理方式 |
|---|---|---|
| `sessions` 缺少 `last_activity_at` | 直接按 `started_at` 开窗会漏掉「早期创建、近期仍活跃」的长会话（可能漏掉 90%+ 活动） | 用 `LEFT JOIN (SELECT session_id, MAX(timestamp) AS last_ts FROM messages GROUP BY session_id)` 聚合真实活跃时间，`COALESCE(last_ts, started_at)` 兜底 |
| 缺少 `cache_write_tokens` / `reasoning_tokens` | SQL 报 `no such column` 或思考 token 恒为 0 | 动态探测字段；缺失按 `0` 处理，并用 `messages.reasoning_content` 字符量做估算代理 |
| `messages` 缺少 `_compressed_summary` | 无法直接统计历史压缩次数 | 退化为检查 `message_count < api_call_count * 1.5` 识别被裁剪会话 |
| 存在被裁剪或清理过的历史会话 | 直接回归拟合会把固定前缀算成 `>100%` | 回归前自动剔除 `message_count < api_call_count * 1.5` 的异常会话 |
| `estimated_cost_usd` 为空或 `unknown` | 无法直接汇总账单金额 | 按 `--in-price` / `--cache-price` / `--out-price` 自算，并在报告中声明「估算口径」 |

---

## 3. 配置与命令排障经验

1. **多 Profile 路径指定**：通过环境变量 `HERMES_HOME=/path/to/profile` 或 `--input /path/to/state.db` 显式传入，不要在脚本里写死本机路径。
2. **部分版本 `hermes prompt-size` 不可用**：如子环境遇到权限/venv 报错（如 exit code 126），以 `decompose_usage.py` 回归输出的 `prefix_per_source` 作为前缀基线。
3. **配置项版本差异**：例如 `tools.tool_search.listing` 在部分版本不被识别（`config set` 提示 unrecognized key 且 `prompt-size` 无变化）；验证无效时立即 `config unset` 回滚。
4. **斜杠命令归属**：`/compress here N` 属于会话内交互命令，需由用户亲自发送，Agent 不可代发。
5. **只读提醒去重验证**：第 1 次 `--debug` 看估算 → 第 2 次正式跑触发提醒 → 第 3 次立刻重跑验证 `stdout` 为空不刷屏。

---

## 4. 常见模型单价参考（$/1M tokens）

不同模型及渠道价格随时变动，请以服务商最新定价为准并通过 CLI 参数传入：

| 参数 | 含义 | 默认值（示例） |
|---|---|---|
| `--in-price` | 未命中输入单价（$/1M tokens） | `0.14` |
| `--cache-price` | 缓存读单价（$/1M tokens） | `0.0028` |
| `--out-price` | 输出单价（$/1M tokens） | `0.28` |

> **口径提醒**：平台账单与本地日志自算存在差异时，常见原因有二：① 平台账单包含该 API Key 下的全部原始请求（含重试、子代理或未落库调用）；② 实际扣费模型单价与默认估算价不同。报告中应明确区分「平台实扣总账」与「本地明细样本」。

---

## 5. 用户最容易踩的四个认知误区

1. **「缓存命中这么多，是不是在重复付没用的账？」** 不是。缓存读是打大折的便宜项，没有「无效缓存」单独收费；真正拉高账单的是每轮滚大的动态历史与高单价新内容/输出。
2. **「那我每说一句话就新开一个会话，是不是最省钱？」** 恰恰相反。极短会话（1–10 次调用）无法摊薄首轮未命中前缀，每 token 均价往往是长会话的数倍。正确节奏是「一件事一个会话，换话题再新开」。
3. **「系统提示词太长，砍掉一半就能省一半钱？」** 固定前缀在连续对话中走缓存价且不随轮数增长；若动态历史和工具返回占 70%～90%，把精力全花在抠系统提示词上投入产出比很低。
4. **「开 `micro_compact` 或把自动压缩阈值压到很低就能省钱？」** 改写已发送历史会导致前缀缓存失效重建，往往「token 少了但钱没省甚至更贵」，同时丢掉关键上下文。优先用「超阈值提醒 + 话题收口新开」。
