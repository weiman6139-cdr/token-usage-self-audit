#!/usr/bin/env python3
"""多 Agent 通用 Token 用量自审、体检诊断与报告生成脚本（零第三方依赖，纯 Python 标准库）。

支持数据源（--format）：
  - auto        : 自动识别（.db/.sqlite -> hermes；目录含 projects -> claude-code；含 sessions -> codex；.jsonl -> jsonl）
  - hermes      : Hermes SQLite state.db（支持多版本 schema 自动兼容）
  - claude-code : Claude Code 本地会话日志（默认 ~/.claude/projects/**/*.jsonl）
  - codex       : Codex CLI 本地会话日志（默认 ~/.codex/sessions/**/*.jsonl）
  - jsonl       : 通用标准 JSONL（适用于 OpenClaw、Orca bots 及任意自建 Bot）

输出模式：
  - 默认终端摘要
  - --json              : 结构化 JSON（供 Agent 二次分析或绘图）
  - --report-md <file>  : 直接生成「自查清单 + 完整体检报告 + 个性化建议方案」Markdown 文件

用法示例：
    python3 decompose_usage.py --days 30
    python3 decompose_usage.py --format claude-code --days 30 --report-md ./token_health_report.md
    python3 decompose_usage.py --format codex --days 30 --json
    python3 decompose_usage.py --format jsonl --input ./my_bot_usage.jsonl --days 30
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import glob
import json
import os
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
SKILL_PRELOAD_RE = re.compile(
    r"\[IMPORTANT:.*full skill content|full skill content is loaded below",
    re.IGNORECASE,
)


def est_tokens(text: str) -> int:
    """轻量 token 估算：中文字符 0.65 tok/字，其余字符 0.30 tok/字。"""
    if not text:
        return 0
    n_cjk = len(CJK_RE.findall(text))
    return int(0.65 * n_cjk + 0.30 * (len(text) - n_cjk))


def parse_ts(val: Any) -> float:
    """兼容 epoch 秒/毫秒与 ISO8601 字符串时间戳。"""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0.0
        try:
            v = float(s)
            return v / 1000.0 if v > 1e12 else v
        except ValueError:
            pass
        try:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def extract_text(content: Any) -> str:
    """从字符串或 OpenAI/Anthropic block 列表中提取纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content") or item.get("input") or ""
                if isinstance(t, (dict, list)):
                    parts.append(json.dumps(t, ensure_ascii=False))
                elif t:
                    parts.append(str(t))
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def ols_2var(xs1: List[float], xs2: List[float], ys: List[float]) -> Tuple[float, float, float]:
    """纯 Python 二元无截距最小二乘：Y = a * x1 + b * x2，返回 (a, b, R2)。"""
    s11 = sum(x1 * x1 for x1 in xs1)
    s12 = sum(x1 * x2 for x1, x2 in zip(xs1, xs2))
    s22 = sum(x2 * x2 for x2 in xs2)
    sy1 = sum(y * x1 for y, x1 in zip(ys, xs1))
    sy2 = sum(y * x2 for y, x2 in zip(ys, xs2))

    det = s11 * s22 - s12 * s12
    if abs(det) < 1e-12:
        a = (sy1 / s11) if s11 > 1e-12 else 0.0
        b = 1.0
    else:
        a = (s22 * sy1 - s12 * sy2) / det
        b = (-s12 * sy1 + s11 * sy2) / det

    a = max(0.0, a)
    b = max(0.1, min(3.0, b))

    y_mean = sum(ys) / max(1, len(ys))
    ss_tot = sum((y - y_mean) ** 2 for y in ys)
    ss_res = sum((y - (a * x1 + b * x2)) ** 2 for x1, x2, y in zip(xs1, xs2, ys))
    r2 = 1.0 - ss_res / max(1e-9, ss_tot)
    return a, b, r2


def percentile(sorted_vals: List[int], p: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return sorted_vals[idx]


def bucket_name(calls: int) -> str:
    if calls <= 10:
        return "1-10"
    if calls <= 50:
        return "11-50"
    if calls <= 100:
        return "51-100"
    return "101+"


# ---------------------------------------------------------------------------
# 数据源适配器：统一产出 List[SessionRecord]
# 每个 SessionRecord = {
#   "id": str, "source": str, "title": str, "calls": int,
#   "inp": int, "cr": int, "cw": int, "out": int, "reas": int,
#   "compressed_count": Optional[int],
#   "messages": [{"id": int, "role": str, "content": str, "tool_name": Optional[str],
#                 "tool_calls": str, "reasoning_text": str}]
# }
# ---------------------------------------------------------------------------


def detect_format_and_path(fmt: str, cli_input: Optional[str]) -> Tuple[str, str]:
    if cli_input:
        path = os.path.expanduser(cli_input)
        if fmt != "auto":
            return fmt, path
        lower = path.lower()
        if lower.endswith((".db", ".sqlite", ".sqlite3")):
            return "hermes", path
        if lower.endswith(".jsonl"):
            return "jsonl", path
        if os.path.isdir(path):
            if os.path.exists(os.path.join(path, "state.db")):
                return "hermes", os.path.join(path, "state.db")
            if "claude" in lower or os.path.isdir(os.path.join(path, "projects")):
                return "claude-code", path
            if "codex" in lower or os.path.isdir(os.path.join(path, "sessions")):
                return "codex", path
            return "jsonl", path
        return "hermes", path

    if fmt == "claude-code":
        return "claude-code", os.path.expanduser("~/.claude/projects")
    if fmt == "codex":
        return "codex", os.path.expanduser("~/.codex/sessions")
    if fmt == "jsonl":
        print("[error] --format jsonl requires --input /path/to/file_or_dir", file=sys.stderr)
        sys.exit(1)

    hermes_home = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    hermes_db = os.path.join(hermes_home, "state.db")
    if fmt == "hermes" or os.path.exists(hermes_db):
        return "hermes", hermes_db

    # auto 兜底探测常见开发 Agent 目录
    cc_dir = os.path.expanduser("~/.claude/projects")
    if os.path.isdir(cc_dir):
        return "claude-code", cc_dir
    codex_dir = os.path.expanduser("~/.codex/sessions")
    if os.path.isdir(codex_dir):
        return "codex", codex_dir
    return "hermes", hermes_db


def load_hermes(db_path: str, cut_ts: float) -> Tuple[List[dict], bool]:
    if not os.path.exists(db_path):
        print(f"[error] database not found: {db_path}", file=sys.stderr)
        print("Hint: pass --input /path/to/state.db or --format claude-code|codex|jsonl", file=sys.stderr)
        sys.exit(1)

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = con.cursor()
    sess_cols = {r[1] for r in cur.execute("PRAGMA table_info(sessions)")}
    msg_cols = {r[1] for r in cur.execute("PRAGMA table_info(messages)")}

    cw_expr = "s.cache_write_tokens" if "cache_write_tokens" in sess_cols else "0"
    reas_expr = "s.reasoning_tokens" if "reasoning_tokens" in sess_cols else "0"
    title_expr = "s.title" if "title" in sess_cols else "''"

    if "last_activity_at" in sess_cols:
        rows = cur.execute(
            f"""SELECT s.id, s.source, s.api_call_count, s.input_tokens, s.cache_read_tokens,
                       {cw_expr}, s.output_tokens, {reas_expr}, {title_expr}
                FROM sessions s
                WHERE s.last_activity_at >= ? AND s.api_call_count > 0""",
            (cut_ts,),
        ).fetchall()
    else:
        rows = cur.execute(
            f"""SELECT s.id, s.source, s.api_call_count, s.input_tokens, s.cache_read_tokens,
                       {cw_expr}, s.output_tokens, {reas_expr}, {title_expr}
                FROM sessions s
                LEFT JOIN (SELECT session_id, MAX(timestamp) AS last_ts FROM messages GROUP BY session_id) m
                  ON m.session_id = s.id
                WHERE COALESCE(m.last_ts, s.started_at) >= ? AND s.api_call_count > 0""",
            (cut_ts,),
        ).fetchall()

    active_filter = "AND active = 1" if "active" in msg_cols else ""
    has_comp = "_compressed_summary" in msg_cols
    tname_expr = "tool_name" if "tool_name" in msg_cols else "NULL"
    tcalls_expr = "tool_calls" if "tool_calls" in msg_cols else "NULL"
    comp_expr = "_compressed_summary" if has_comp else "0"
    rtext_expr = "reasoning_content" if "reasoning_content" in msg_cols else "NULL"

    sessions: List[dict] = []
    for sid, src, calls, inp, cr, cw, out, reas, title in rows:
        msgs_raw = cur.execute(
            f"""SELECT id, role, content, {tname_expr}, {tcalls_expr}, {comp_expr}, {rtext_expr}
                FROM messages
                WHERE session_id = ? {active_filter} AND role != 'session_meta'
                ORDER BY id""",
            (sid,),
        ).fetchall()
        comp_cnt = 0
        messages = []
        for mid, role, content, tname, tc, cflag, rtext in msgs_raw:
            if cflag:
                comp_cnt += 1
            messages.append(
                {
                    "id": int(mid),
                    "role": role or "unknown",
                    "content": content or "",
                    "tool_name": tname,
                    "tool_calls": tc or "",
                    "reasoning_text": rtext or "",
                }
            )
        sessions.append(
            {
                "id": str(sid),
                "source": src or "hermes",
                "title": (title or "").strip(),
                "calls": int(calls or 0),
                "inp": int(inp or 0),
                "cr": int(cr or 0),
                "cw": int(cw or 0),
                "out": int(out or 0),
                "reas": int(reas or 0),
                "compressed_count": comp_cnt if has_comp else None,
                "messages": messages,
            }
        )
    con.close()
    return sessions, has_comp


def _iter_jsonl_files(root: str) -> List[str]:
    if os.path.isfile(root):
        return [root]
    return sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))


def load_claude_code(root_path: str, cut_ts: float) -> Tuple[List[dict], bool]:
    files = _iter_jsonl_files(root_path)
    if not files:
        print(f"[error] no Claude Code .jsonl files found under: {root_path}", file=sys.stderr)
        sys.exit(1)

    sessions: List[dict] = []
    for fp in files:
        try:
            if os.path.getmtime(fp) < cut_ts:
                continue
        except OSError:
            continue

        sid = os.path.splitext(os.path.basename(fp))[0]
        calls = inp = cr = cw = out = reas = 0
        comp_cnt = 0
        messages: List[dict] = []
        last_ts = 0.0
        mid = 0

        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts = parse_ts(ev.get("timestamp"))
                if ts > last_ts:
                    last_ts = ts

                ev_type = ev.get("type") or ""
                if ev.get("isCompactSummary") or ev_type == "summary":
                    comp_cnt += 1

                msg = ev.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role") or ev_type or "unknown"
                content = msg.get("content")
                usage = msg.get("usage") or {}

                if role == "assistant" and isinstance(usage, dict) and usage:
                    calls += 1
                    inp += int(usage.get("input_tokens") or 0)
                    cr += int(usage.get("cache_read_input_tokens") or 0)
                    cw += int(usage.get("cache_creation_input_tokens") or 0)
                    out += int(usage.get("output_tokens") or 0)

                # 拆分 tool_result / tool_use 便于准确归类工具开销
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        mid += 1
                        if btype == "tool_result":
                            messages.append(
                                {
                                    "id": mid,
                                    "role": "tool",
                                    "content": extract_text(block.get("content")),
                                    "tool_name": block.get("tool_name") or "tool_result",
                                    "tool_calls": "",
                                    "reasoning_text": "",
                                }
                            )
                        elif btype == "tool_use":
                            messages.append(
                                {
                                    "id": mid,
                                    "role": "assistant",
                                    "content": "",
                                    "tool_name": block.get("name"),
                                    "tool_calls": extract_text(block.get("input")),
                                    "reasoning_text": "",
                                }
                            )
                        elif btype == "thinking":
                            rtxt = extract_text(block.get("thinking") or block.get("text"))
                            messages.append(
                                {
                                    "id": mid,
                                    "role": "assistant",
                                    "content": "",
                                    "tool_name": None,
                                    "tool_calls": "",
                                    "reasoning_text": rtxt,
                                }
                            )
                        else:
                            messages.append(
                                {
                                    "id": mid,
                                    "role": role,
                                    "content": extract_text(block),
                                    "tool_name": None,
                                    "tool_calls": "",
                                    "reasoning_text": "",
                                }
                            )
                else:
                    mid += 1
                    messages.append(
                        {
                            "id": mid,
                            "role": role,
                            "content": extract_text(content),
                            "tool_name": None,
                            "tool_calls": "",
                            "reasoning_text": "",
                        }
                    )

        if calls > 0 and (last_ts == 0.0 or last_ts >= cut_ts):
            sessions.append(
                {
                    "id": sid,
                    "source": "claude-code",
                    "title": sid[:24],
                    "calls": calls,
                    "inp": inp,
                    "cr": cr,
                    "cw": cw,
                    "out": out,
                    "reas": reas,
                    "compressed_count": comp_cnt,
                    "messages": messages,
                }
            )
    return sessions, True


def load_codex(root_path: str, cut_ts: float) -> Tuple[List[dict], bool]:
    files = _iter_jsonl_files(root_path)
    if not files:
        print(f"[error] no Codex .jsonl files found under: {root_path}", file=sys.stderr)
        sys.exit(1)

    sessions: List[dict] = []
    for fp in files:
        try:
            if os.path.getmtime(fp) < cut_ts:
                continue
        except OSError:
            continue

        sid = os.path.splitext(os.path.basename(fp))[0]
        calls = 0
        total_inp = total_cr = total_out = total_reas = 0
        seen_total = False
        messages: List[dict] = []
        last_ts = 0.0
        mid = 0

        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts = parse_ts(ev.get("timestamp"))
                if ts > last_ts:
                    last_ts = ts

                etype = ev.get("type") or ""
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

                if etype == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    tot = info.get("total_token_usage")
                    last_u = info.get("last_token_usage")
                    if isinstance(tot, dict):
                        seen_total = True
                        calls += 1
                        # Codex total_token_usage 为累计值，取最新快照
                        raw_in = int(tot.get("input_tokens") or 0)
                        cached_in = int(tot.get("cached_input_tokens") or 0)
                        total_cr = cached_in
                        total_inp = max(0, raw_in - cached_in)
                        total_out = int(tot.get("output_tokens") or 0)
                        total_reas = int(tot.get("reasoning_output_tokens") or 0)
                    elif isinstance(last_u, dict) and not seen_total:
                        calls += 1
                        raw_in = int(last_u.get("input_tokens") or 0)
                        cached_in = int(last_u.get("cached_input_tokens") or 0)
                        total_cr += cached_in
                        total_inp += max(0, raw_in - cached_in)
                        total_out += int(last_u.get("output_tokens") or 0)
                        total_reas += int(last_u.get("reasoning_output_tokens") or 0)
                elif etype == "response_item":
                    ptype = payload.get("type")
                    mid += 1
                    if ptype == "message":
                        messages.append(
                            {
                                "id": mid,
                                "role": payload.get("role") or "assistant",
                                "content": extract_text(payload.get("content")),
                                "tool_name": None,
                                "tool_calls": "",
                                "reasoning_text": "",
                            }
                        )
                    elif ptype in ("function_call_output", "custom_tool_call_output"):
                        messages.append(
                            {
                                "id": mid,
                                "role": "tool",
                                "content": extract_text(payload.get("output")),
                                "tool_name": payload.get("name") or "tool",
                                "tool_calls": "",
                                "reasoning_text": "",
                            }
                        )

        if calls > 0 and (last_ts == 0.0 or last_ts >= cut_ts):
            sessions.append(
                {
                    "id": sid,
                    "source": "codex",
                    "title": sid[:24],
                    "calls": calls,
                    "inp": total_inp,
                    "cr": total_cr,
                    "cw": 0,
                    "out": total_out,
                    "reas": total_reas,
                    "compressed_count": None,
                    "messages": messages,
                }
            )
    return sessions, False


def load_generic_jsonl(root_path: str, cut_ts: float) -> Tuple[List[dict], bool]:
    """加载通用 JSONL（适合 OpenClaw / Orca bots / 自建 Bot）。

    每行支持字段：
      session_id (str), source (str, 可选), timestamp (epoch/ISO),
      role (user/assistant/tool), content (str), tool_name (可选),
      input_tokens (未命中输入, int), cache_read_tokens (int),
      cache_write_tokens (int), output_tokens (int), reasoning_tokens (int)
    """
    files = _iter_jsonl_files(root_path)
    if not files:
        print(f"[error] no .jsonl files found at: {root_path}", file=sys.stderr)
        sys.exit(1)

    grouped: Dict[str, dict] = {}
    mid = 0
    for fp in files:
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = str(ev.get("session_id") or os.path.basename(fp))
                ts = parse_ts(ev.get("timestamp"))
                rec = grouped.setdefault(
                    sid,
                    {
                        "id": sid,
                        "source": str(ev.get("source") or "custom-bot"),
                        "title": str(ev.get("title") or "").strip(),
                        "calls": 0,
                        "inp": 0,
                        "cr": 0,
                        "cw": 0,
                        "out": 0,
                        "reas": 0,
                        "last_ts": 0.0,
                        "compressed_count": 0,
                        "messages": [],
                    },
                )
                if ts > rec["last_ts"]:
                    rec["last_ts"] = ts
                if ev.get("compressed_summary"):
                    rec["compressed_count"] += 1

                u_in = int(ev.get("input_tokens") or 0)
                u_cr = int(ev.get("cache_read_tokens") or 0)
                u_cw = int(ev.get("cache_write_tokens") or 0)
                u_out = int(ev.get("output_tokens") or 0)
                u_reas = int(ev.get("reasoning_tokens") or 0)
                if u_in or u_cr or u_cw or u_out:
                    rec["calls"] += 1
                    rec["inp"] += u_in
                    rec["cr"] += u_cr
                    rec["cw"] += u_cw
                    rec["out"] += u_out
                    rec["reas"] += u_reas

                role = str(ev.get("role") or "assistant")
                mid += 1
                rec["messages"].append(
                    {
                        "id": mid,
                        "role": role,
                        "content": extract_text(ev.get("content")),
                        "tool_name": ev.get("tool_name"),
                        "tool_calls": extract_text(ev.get("tool_calls")),
                        "reasoning_text": extract_text(ev.get("reasoning_content")),
                    }
                )

    sessions = [
        r for r in grouped.values()
        if r["calls"] > 0 and (r["last_ts"] == 0.0 or r["last_ts"] >= cut_ts)
    ]
    return sessions, True


# ---------------------------------------------------------------------------
# 体检评分与个性化建议引擎
# ---------------------------------------------------------------------------


def build_diagnosis(result: dict) -> dict:
    """根据实测指标生成 6 项红黄绿灯体检与分级行动方案。"""
    checks = []
    plan_a: List[str] = []
    plan_b: List[str] = []
    plan_c: List[str] = [
        "禁止开启 `micro_compact` 或每轮主动改写/裁剪已发送历史：会破坏前缀缓存，反而推高账单。",
        "禁止把自动压缩阈值压到 100k 以下：高频摘要会导致上下文失真和缓存反复重建。",
        "禁止安装黑盒第三方上下文裁剪插件：安全边界不可控且实测收益有限。",
    ]

    buckets = result["call_buckets"]
    long_tok = buckets["101+"]["token_share_pct"]
    short_tok = buckets["1-10"]["token_share_pct"]
    short_cost = buckets["1-10"]["cost_share_pct"]
    growth = result["long_session_growth"]
    waste = result["waste_signals"]
    dyn_bd = result["dynamic_breakdown"]
    dyn_total = max(1, result["dynamic_tokens"])
    cost_pct = result["cost_split_pct"]
    fixed_pct = result["fixed_share_pct"]

    # 1. 长会话滚雪球
    if long_tok >= 35 or (growth and growth["ratio"] >= 1.8):
        checks.append(
            {
                "item": "长会话滚雪球",
                "status": "🔴 偏高",
                "evidence": (
                    f"101+ 次长会话占 {long_tok}% token"
                    + (f"；>=12 次会话首末平均膨胀 x{growth['ratio']}" if growth else "")
                ),
            }
        )
        plan_a.append(
            "【一件事一个会话】换话题前问自己「下一句和上一句是不是同一件事」，不是就让 AI 用 100 字总结现状，贴进新会话开头。"
        )
        plan_b.append(
            "【上线只提醒脚本】配置 `scripts/context_usage_alert.py`（每 30 分钟，`no_agent`），按 150k / 220k / 300k 三档提醒收口，不自动改写历史。"
        )
    elif long_tok >= 20 or (growth and growth["ratio"] >= 1.4):
        checks.append(
            {
                "item": "长会话滚雪球",
                "status": "🟡 留意",
                "evidence": (
                    f"101+ 次长会话占 {long_tok}% token"
                    + (f"；>=12 次会话首末膨胀 x{growth['ratio']}" if growth else "")
                ),
            }
        )
        plan_a.append("【话题收口】长任务阶段性完成时，主动总结交接并新开会话，避免单窗口无限拉长。")
    else:
        checks.append(
            {
                "item": "长会话滚雪球",
                "status": "🟢 良好",
                "evidence": f"101+ 次长会话仅占 {long_tok}% token，会话长度控制较好。",
            }
        )

    # 2. 短会话碎片化（反向边界）
    if short_cost >= 28 and short_tok <= 18:
        checks.append(
            {
                "item": "短会话碎片化",
                "status": "🟡 留意",
                "evidence": f"1–10 次短会话仅占 {short_tok}% token，却花掉 {short_cost}% 的钱（单 token 成本显著更高）。",
            }
        )
        plan_a.append("【避免过度新开】同一件事的连续追问留在同一会话里复用缓存，不要说一句话就开一个新窗口；纯定时搬运任务可改为脚本直跑（`no_agent`）。")
    else:
        checks.append(
            {
                "item": "短会话碎片化",
                "status": "🟢 良好",
                "evidence": f"1–10 次会话占 {short_tok}% token / {short_cost}% 费用，分布合理。",
            }
        )

    # 3. 技能整篇预载
    preload_pct = round(dyn_bd.get("skill_preload", 0) * 100.0 / dyn_total, 1)
    if preload_pct >= 20:
        checks.append(
            {
                "item": "技能整篇预载",
                "status": "🔴 偏高",
                "evidence": f"`skill_preload` 占动态上下文 {preload_pct}%，超大技能首轮全量塞入并每轮重发。",
            }
        )
        plan_b.append("【拆分巨型 Skill】把超过 2 万字符的 Skill 拆成精简 `SKILL.md` + `references/`，改为按需读取。")
    else:
        checks.append(
            {
                "item": "技能整篇预载",
                "status": "🟢 良好",
                "evidence": f"`skill_preload` 占动态上下文 {preload_pct}%，未见明显整篇灌入浪费。",
            }
        )

    # 4. 同会话重复加载
    dup = waste["skill_view_duplicate_in_same_session"]
    tot_sv = waste["skill_view_total"]
    dup_rate = round(dup * 100.0 / max(1, tot_sv), 1)
    if dup >= 5 or dup_rate >= 15:
        checks.append(
            {
                "item": "同会话重复加载",
                "status": "🟡 留意",
                "evidence": f"同会话重复 `skill_view` {dup}/{tot_sv} 次（{dup_rate}%），重复付全价新内容并叠加重读。",
            }
        )
        plan_a.append("【杜绝重复贴入】同一会话内不重复贴同一文档链接或重复 `skill_view`，直接指代前文段落；跨会话只摘录需要的几百字。")
    else:
        checks.append(
            {
                "item": "同会话重复加载",
                "status": "🟢 良好",
                "evidence": f"同会话重复 `skill_view` {dup}/{tot_sv} 次，重复加载较少。",
            }
        )

    # 5. 工具输出体积与输出费用
    tool_p99 = waste["tool_output_chars"]["p99_chars"]
    over12k = waste["tool_output_chars"]["over_12k_pct"]
    if over12k >= 5.0 or cost_pct["output"] >= 30.0:
        checks.append(
            {
                "item": "工具返回与输出控长",
                "status": "🟡 留意",
                "evidence": f"工具输出 >12k 字符占 {over12k}%（p99={tool_p99:,}）；模型输出占总费用 {cost_pct['output']}%。",
            }
        )
        plan_a.append("【管住输出与大日志】命令行大输出先落盘再 `head`/`grep` 提取关键行；日常问答和定时任务明确回复字数上限（如 200 字内先给结论）。")
    else:
        checks.append(
            {
                "item": "工具返回与输出控长",
                "status": "🟢 良好",
                "evidence": f"工具输出 p99={tool_p99:,} 字符（>12k 仅 {over12k}%），无需盲目下调 `tool_output.max_bytes`；输出占费用 {cost_pct['output']}%。",
            }
        )

    # 6. 自动压缩现状与阈值建议
    comp_cnt = waste["compressed_summary_messages"]
    if comp_cnt == 0:
        checks.append(
            {
                "item": "自动压缩触发",
                "status": "🟡 未触发",
                "evidence": "统计窗口内自动压缩触发 0 次（默认阈值通常过高，如 0.5×1M=50 万，实际形同虚设）。",
            }
        )
        plan_b.append(
            "【压缩阈值分层建议】若追求零信息丢失：保持自动压缩不变，优先启用「只提醒脚本 + 手动 `/compress here 2`」；"
            "若希望自动兜底：将 `compression.threshold_tokens` 设为 300k–350k（仅防失控）或 150k（主动控本，需接受早期摘要有损）。"
        )
    elif comp_cnt is None:
        checks.append(
            {
                "item": "自动压缩触发",
                "status": "⚪ 无字段",
                "evidence": "当前日志格式不含压缩标记字段，建议通过上下文提醒脚本人工把控收口时机。",
            }
        )
    else:
        checks.append(
            {
                "item": "自动压缩触发",
                "status": "🟢 已工作",
                "evidence": f"统计窗口内触发压缩 {comp_cnt} 次，请确认是否伴随缓存命中率骤降。",
            }
        )

    if fixed_pct >= 35 and not result.get("low_confidence_fit_sources"):
        plan_a.append(
            "【核查固定前缀】固定前缀占比偏高（>=35%），若存在长期 0 调用的延迟加载工具目录，可验证关闭 `tools.tool_search.listing` 并用 `prompt-size` 核对前后字节数。"
        )

    if not plan_a:
        plan_a.append("保持现有「一件事一会话」习惯，在定时任务与常规问答中持续约束输出长度。")

    red_n = sum(1 for c in checks if c["status"].startswith("🔴"))
    yel_n = sum(1 for c in checks if c["status"].startswith("🟡"))
    if red_n >= 2:
        grade = "D · 明显浪费（建议立即治理）"
    elif red_n == 1:
        grade = "C · 中度滚雪球（优先处理红灯项）"
    elif yel_n >= 2:
        grade = "B · 轻度虚胖（微调习惯即可见效）"
    else:
        grade = "A · 健康良好（保持当前节奏）"

    return {
        "grade": grade,
        "checks": checks,
        "plan_a_zero_impact": plan_a,
        "plan_b_need_confirm": plan_b,
        "plan_c_do_not": plan_c,
    }


def render_markdown_report(result: dict) -> str:
    m = 1e6
    diag = result["diagnosis"]
    cp = result["cost_split_pct"]
    cu = result["cost_split_usd"]
    lines = [
        f"# Token 用量自查体检报告与优化方案（近 {result['window_days']} 天）",
        "",
        f"> **体检评级**：**{diag['grade']}**",
        f"> **数据源**：`{result['adapter']}` ｜ **样本规模**：{result['sessions']} 场会话 / {result['calls']} 次调用（回归剔除异常裁剪会话 {result['excluded_trimmed_from_fit']} 场）",
        f"> **计费口径**：按未命中 `${result['pricing_usd_per_m']['uncached_in']}/M`、缓存读 `${result['pricing_usd_per_m']['cache_read']}/M`、输出 `${result['pricing_usd_per_m']['output']}/M` 自算估算；核对实际扣费请对照 API 平台总账单。",
    ]
    low_conf = result.get("low_confidence_fit_sources") or []
    if low_conf:
        lines.append(
            f"> **拟合提示**：来源 `{', '.join(low_conf)}` 样本量较少或消息体不完整，固定前缀与动态拆分已启用保守兜底估算，费用归因与分桶数据不受影响。"
        )
    lines += [
        "",
        "---",
        "",
        "## 一、自查前口径核对清单",
        "",
        f"- [x] 数据源已确认：`{result['adapter']}`（只读读取，未改动任何会话与配置）",
        f"- [x] 时间窗口已对齐：近 {result['window_days']} 天",
        "- [x] 区分「Token 占比」与「费用占比」，不把缓存重读总量当成费用大头",
        "- [ ] 若与 API 平台总账单存在差异，核对是否包含多模型定价或未落库的重试/子代理请求",
        "",
        "---",
        "",
        "## 二、核心账本拆解：Token 去哪了 vs 钱花在哪了",
        "",
        "### 1. Token 三部分构成",
        "",
        "| 构成 | Token 量 | 占输入/总量 | 说明 |",
        "|---|---:|---:|---|",
        f"| 固定前缀 | {result['fixed_tokens']/m:.2f}M | {result['fixed_share_pct']}%（占输入） | 每轮开口起步价（系统提示词 + 工具定义 + 记忆） |",
        f"| 动态上下文 | {result['dynamic_tokens']/m:.2f}M | {result['dynamic_share_pct']}%（占输入） | 随轮数滚雪球的主体（历史对话 + 工具返回） |",
        f"| 模型输出 | {result['output_tokens']/m:.2f}M | — | 单价最高（通常为输入全价 2 倍以上） |",
        "",
        "### 2. 三笔钱分账（为什么省 Token ≠ 省钱）",
        "",
        "| 费用来源 | Token 量 | 估算金额 (USD) | 占总费用 |",
        "|---|---:|---:|---:|",
        f"| 新内容（未命中输入） | {result['uncached_tokens']/m:.2f}M | ${cu['uncached']:.4f} | **{cp['uncached']}%** |",
        f"| 缓存读（重读历史） | {result['cached_tokens']/m:.2f}M（命中率 {result['cache_hit_pct']}%） | ${cu['cache']:.4f} | {cp['cache']}% |",
        f"| 输出（含思考） | {result['output_tokens']/m:.2f}M | ${cu['output']:.4f} | **{cp['output']}%** |",
        f"| **合计** | **{(result['prompt_tokens']+result['output_tokens'])/m:.2f}M** | **${result['est_cost_usd']:.4f}** | **100%** |",
        "",
        "### 3. 动态上下文 Top 来源（按重发次数加权）",
        "",
        "| 来源 | 加权 Token | 占动态上下文 |",
        "|---|---:|---:|",
    ]
    dyn_total = max(1, result["dynamic_tokens"])
    for k, v in result["dynamic_breakdown"].items():
        lines.append(f"| `{k}` | {v/m:.2f}M | {v*100.0/dyn_total:.1f}% |")

    lines += [
        "",
        "### 4. 按调用轮数分桶（长会话滚雪球 vs 短会话碎片化）",
        "",
        "| 调用轮数分桶 | 会话数 | Token 占比 | 费用占比 |",
        "|---|---:|---:|---:|",
    ]
    for b in ["1-10", "11-50", "51-100", "101+"]:
        bs = result["call_buckets"][b]
        lines.append(
            f"| {b} 次 | {bs['sessions']} | {bs['token_share_pct']}% | {bs['cost_share_pct']}% |"
        )

    lines += [
        "",
        "---",
        "",
        "## 三、六项浪费信号体检看板",
        "",
        "| 体检项 | 状态 | 实测依据 |",
        "|---|---|---|",
    ]
    for c in diag["checks"]:
        lines.append(f"| {c['item']} | {c['status']} | {c['evidence']} |")

    if result.get("skill_audit"):
        sa = result["skill_audit"]
        lines += [
            "",
            "---",
            "",
            "## 四、Skill 治理清单（长期未调用 / 重复 / 疑似冲突）",
            "",
            f"- 已扫描目录：{', '.join(f'`{d}`' for d in sa['scanned_dirs'])}",
            f"- 共发现 **{sa['total_skills']}** 个 Skill，技能索引总计约 **{sa['total_index_est_tokens']:,} tok/轮**。",
        ]
        if sa.get("has_usage_logs"):
            lines.append(
                f"- 近 {sa['window_days']} 天：**{sa['used_count']}** 个有调用，**{sa['unused_count']}** 个 0 调用"
                f"（0 调用 Skill 占索引约 **{sa['unused_index_est_tokens']:,} tok/轮**）。"
            )
        if sa["name_duplicates"]:
            lines += ["", "### 1. 同名 / 多版本重复（建议归 B 级确认合并）", ""]
            for grp in sa["name_duplicates"]:
                paths = " ｜ ".join(f"`{x['path']}`" for x in grp["items"])
                lines.append(f"- **{grp['norm_name']}**：{paths}")
        if sa["overlap_candidates"]:
            lines += [
                "",
                "### 2. 疑似功能重叠 / 潜在规则冲突候选对（需 Agent 读正文做语义裁决）",
                "",
                "| Skill A | Skill B | 相似度 | 共同触发词 | 语义核查结论 |",
                "|---|---|---:|---|---|",
            ]
            for p in sa["overlap_candidates"]:
                kws = "、".join(p["shared_keywords"][:5])
                lines.append(f"| `{p['skill_a']}` | `{p['skill_b']}` | {p['similarity']} | {kws} | _待 Agent 复核正文_ |")
        if sa["oversized_skills"]:
            lines += ["", "### 3. 正文超大 SKILL.md（>=15,000 字符，建议拆分 `references/`）", ""]
            for x in sa["oversized_skills"]:
                lines.append(f"- `{x['name']}`（{x['body_chars']:,} 字符）：`{x['path']}`")
        if sa["unused_skills"]:
            shown_unused = sa["unused_skills"][:20]
            lines += ["", f"### 4. 近 {sa['window_days']} 天 0 调用 Skill（按索引开销降序，展示前 {len(shown_unused)} 个）", ""]
            for x in shown_unused:
                lines.append(f"- `{x['name']}`（约 {x['index_est_tokens']} tok/轮）：`{x['path']}`")
            lines += ["", "> ⚠️ 提示：0 调用仅代表近窗口内未命中日志，停用或移出目录一律归 **B 级（需用户确认）**，切勿自动删除。"]

    lines += [
        "",
        "---",
        "",
        "## 五、个性化建议方案（严格按风险分级）",
        "",
        "### A 级：零影响（不丢信息、不降能力，立刻可执行）",
        "",
    ]
    for item in diag["plan_a_zero_impact"]:
        lines.append(f"- {item}")

    lines += [
        "",
        "### B 级：需你确认（涉及压缩阈值或行为变化）",
        "",
    ]
    if diag["plan_b_need_confirm"]:
        for item in diag["plan_b_need_confirm"]:
            lines.append(f"- {item}")
    else:
        lines.append("- 当前无必须立刻调整的 B 级配置，可按需开启 `context_usage_alert.py` 做长期监测。")

    lines += [
        "",
        "### C 级：明确不做（在「不影响日常体验」前提下避坑）",
        "",
    ]
    for item in diag["plan_c_do_not"]:
        lines.append(f"- {item}")

    lines += [
        "",
        "---",
        "",
        "## 六、高频三问速查与 7 天复测对照",
        "",
        "1. **同一会话重复贴文档/链接会不会重复花钱？** 会。链接不贵，贵在抓回来的正文按全价「新内容」计费；同会话直接引用前文，跨会话只贴需要的段落。",
        "2. **换话题不新开会话，旧话题在白花钱吗？** 会。虽然走缓存价便宜，但会随轮数反复重读并拖慢响应；判断标准就是「下一句和上一句是不是同一件事」。",
        "3. **新开会话会不会丢记忆？** 对话记录不自动带入（这正是省钱的关键），原文仍保留在本地日志/数据库可随时检索；长期记忆与技能跨会话自动生效。",
        "",
        "| 复测指标 | 调整前（本次） | 7 天后复测 | 变化 |",
        "|---|---:|---:|---:|",
        f"| 101+ 次长会话 Token 占比 | {result['call_buckets']['101+']['token_share_pct']}% | _待填_ | _待填_ |",
        f"| 缓存命中率 | {result['cache_hit_pct']}% | _待填_ | _待填_ |",
        f"| 新内容费用占比 | {cp['uncached']}% | _待填_ | _待填_ |",
        f"| 输出费用占比 | {cp['output']}% | _待填_ | _待填_ |",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="多 Agent 通用 Token 用量自审、体检诊断与报告生成")
    ap.add_argument("--days", type=int, default=30, help="统计最近 N 天（默认 30）")
    ap.add_argument(
        "--format",
        choices=["auto", "hermes", "claude-code", "codex", "jsonl"],
        default="auto",
        help="数据源格式（默认 auto 自动识别）",
    )
    ap.add_argument("--input", "--db", dest="input_path", default=None, help="数据库文件或日志目录路径")
    ap.add_argument("--json", action="store_true", dest="as_json", help="输出结构化 JSON")
    ap.add_argument("--report-md", default=None, help="直接生成完整 Markdown 体检报告到指定路径")
    ap.add_argument("--in-price", type=float, default=0.14, help="未命中输入单价 $/M（默认 0.14）")
    ap.add_argument("--cache-price", type=float, default=0.0028, help="缓存读单价 $/M（默认 0.0028）")
    ap.add_argument("--out-price", type=float, default=0.28, help="输出单价 $/M（默认 0.28）")
    ap.add_argument("--top", type=int, default=5, help="输出高消耗会话 Top N（默认 5）")
    ap.add_argument("--show-titles", action="store_true", help="在 Top 会话中显示原始标题（默认脱敏隐藏）")
    ap.add_argument("--skills-dir", action="append", default=None, help="可选：纳入 Skill 治理体检的目录（可重复传入）")
    args = ap.parse_args()

    cut_ts = (dt.datetime.now() - dt.timedelta(days=args.days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    adapter, resolved_path = detect_format_and_path(args.format, args.input_path)
    if adapter == "hermes":
        raw_sessions, has_comp_col = load_hermes(resolved_path, cut_ts)
    elif adapter == "claude-code":
        raw_sessions, has_comp_col = load_claude_code(resolved_path, cut_ts)
    elif adapter == "codex":
        raw_sessions, has_comp_col = load_codex(resolved_path, cut_ts)
    else:
        raw_sessions, has_comp_col = load_generic_jsonl(resolved_path, cut_ts)

    if not raw_sessions:
        print("no sessions in window")
        return

    recs = []
    cats: Dict[str, Dict[str, int]] = {}
    excluded_trimmed = 0
    compressed_count = 0
    tool_char_lens: List[int] = []
    skill_view_total = 0
    skill_view_dup = 0
    long_session_growth: List[Tuple[float, float]] = []
    reasoning_proxy_tokens = 0

    for s in raw_sessions:
        sid = s["id"]
        calls = s["calls"]
        inp, cr, cw, out, reas = s["inp"], s["cr"], s["cw"], s["out"], s["reas"]
        prompt_total = inp + cr + cw
        msgs = s["messages"]
        if s["compressed_count"] is not None:
            compressed_count += s["compressed_count"]

        asst_ids = [m["id"] for m in msgs if m["role"] == "assistant"]
        is_trimmed = len(msgs) < calls * 1.5
        if is_trimmed:
            excluded_trimmed += 1

        weighted_total = 0
        cat_map: Dict[str, int] = {}
        seen_skills: set[str] = set()
        cum_tokens = 0
        turn_snapshots: List[int] = []

        for idx, m in enumerate(msgs):
            rtext = m["reasoning_text"]
            if rtext:
                reasoning_proxy_tokens += est_tokens(rtext)

            text_c = m["content"]
            text_tc = m["tool_calls"]
            t_est = est_tokens(text_c) + est_tokens(text_tc)

            if m["role"] == "tool":
                tool_char_lens.append(len(text_c))
                if m["tool_name"] == "skill_view":
                    skill_view_total += 1
                    sig = text_c[:160].strip()
                    if sig and sig in seen_skills:
                        skill_view_dup += 1
                    elif sig:
                        seen_skills.add(sig)

            if m["role"] == "assistant":
                turn_snapshots.append(cum_tokens)
            cum_tokens += t_est

            w = len(asst_ids) - bisect.bisect_right(asst_ids, m["id"])
            if w <= 0:
                continue
            weighted_total += w * t_est

            if m["role"] == "tool":
                k = "tool:" + (m["tool_name"] or "unknown")
            elif m["role"] == "user" and idx <= 2 and SKILL_PRELOAD_RE.search(text_c[:600]):
                k = "skill_preload"
            else:
                k = m["role"] or "unknown"
            cat_map[k] = cat_map.get(k, 0) + w * t_est

        if calls >= 12 and len(turn_snapshots) >= 10:
            first5 = sum(turn_snapshots[:5]) / 5.0
            last5 = sum(turn_snapshots[-5:]) / 5.0
            if first5 > 0:
                long_session_growth.append((first5, last5))

        sess_cost = (
            (inp + cw) / 1e6 * args.in_price
            + cr / 1e6 * args.cache_price
            + out / 1e6 * args.out_price
        )
        recs.append(
            {
                "id": sid,
                "source": s["source"],
                "calls": calls,
                "prompt": prompt_total,
                "inp": inp + cw,
                "cr": cr,
                "out": out,
                "reas": reas,
                "weighted": weighted_total,
                "trimmed": is_trimmed,
                "cost": sess_cost,
                "title": s["title"],
            }
        )
        cats[sid] = cat_map

    prefix_a: Dict[str, float] = {}
    scale_b: Dict[str, float] = {}
    fit_r2: Dict[str, float] = {}
    fit_low_conf: List[str] = []
    for src in sorted({r["source"] for r in recs}):
        clean_rs = [r for r in recs if r["source"] == src and not r["trimmed"]]
        if len(clean_rs) < 3:
            prefix_a[src], scale_b[src], fit_r2[src] = 0.0, 1.0, 0.0
            fit_low_conf.append(src)
            continue
        a_val, b_val, r2_val = ols_2var(
            [float(r["calls"]) for r in clean_rs],
            [float(r["weighted"]) for r in clean_rs],
            [float(r["prompt"]) for r in clean_rs],
        )
        src_prompt = sum(r["prompt"] for r in clean_rs)
        src_calls = sum(r["calls"] for r in clean_rs)
        src_weighted = sum(r["weighted"] for r in clean_rs)
        est_fixed_share = (a_val * src_calls) / max(1, src_prompt)
        # 防止少样本或消息不完整时回归过拟合（b 撞下限或固定前缀虚高 >90% 导致动态归零）
        if (b_val <= 0.15 or est_fixed_share > 0.90) and src_weighted > 0:
            dyn_fallback = min(src_prompt * 0.85, float(src_weighted))
            a_val = max(0.0, (src_prompt - dyn_fallback) / max(1, src_calls))
            b_val = 1.0
            fit_low_conf.append(src)
            print(
                f"[fit] {src}: clean_sessions={len(clean_rs)} low-confidence fallback -> prefix~{a_val:.0f} tok/call",
                file=sys.stderr,
            )
        else:
            print(
                f"[fit] {src}: clean_sessions={len(clean_rs)} prefix={a_val:.0f} tok/call  b={b_val:.2f}  R2={r2_val:.3f}",
                file=sys.stderr,
            )
        prefix_a[src], scale_b[src], fit_r2[src] = a_val, b_val, r2_val

    total_calls = sum(r["calls"] for r in recs)
    total_prompt = sum(r["prompt"] for r in recs)
    total_fixed = min(
        float(total_prompt),
        sum(prefix_a.get(r["source"], 0.0) * r["calls"] for r in recs),
    )
    total_dyn = max(0.0, total_prompt - total_fixed)
    total_out = sum(r["out"] for r in recs)
    total_reas = sum(r["reas"] for r in recs)
    total_uncached = sum(r["inp"] for r in recs)
    total_cached = sum(r["cr"] for r in recs)

    cost_unc = total_uncached / 1e6 * args.in_price
    cost_cache = total_cached / 1e6 * args.cache_price
    cost_out = total_out / 1e6 * args.out_price
    cost_total = cost_unc + cost_cache + cost_out

    cat_agg: Dict[str, float] = {}
    for r in recs:
        f = scale_b.get(r["source"], 1.0)
        for k, v in cats[r["id"]].items():
            cat_agg[k] = cat_agg.get(k, 0.0) + v * f
    cat_sum = sum(cat_agg.values()) or 1.0
    dynamic_breakdown = {
        k: round(v / cat_sum * total_dyn)
        for k, v in sorted(cat_agg.items(), key=lambda x: -x[1])[:12]
    }

    bucket_order = ["1-10", "11-50", "51-100", "101+"]
    buckets: Dict[str, Dict[str, float]] = {
        b: {"sessions": 0, "calls": 0, "tokens": 0, "cost_usd": 0.0}
        for b in bucket_order
    }
    for r in recs:
        b = bucket_name(r["calls"])
        buckets[b]["sessions"] += 1
        buckets[b]["calls"] += r["calls"]
        buckets[b]["tokens"] += r["prompt"] + r["out"]
        buckets[b]["cost_usd"] += r["cost"]

    total_tokens_all = total_prompt + total_out
    bucket_summary = {
        b: {
            "sessions": int(buckets[b]["sessions"]),
            "calls": int(buckets[b]["calls"]),
            "token_share_pct": round(buckets[b]["tokens"] * 100.0 / max(1, total_tokens_all), 1),
            "cost_share_pct": round(buckets[b]["cost_usd"] * 100.0 / max(1e-9, cost_total), 1),
        }
        for b in bucket_order
    }

    growth_summary = None
    if long_session_growth:
        n_g = len(long_session_growth)
        avg_first = sum(x[0] for x in long_session_growth) / n_g
        avg_last = sum(x[1] for x in long_session_growth) / n_g
        n_up = sum(1 for f5, l5 in long_session_growth if l5 > f5)
        growth_summary = {
            "qualified_sessions": n_g,
            "rising_sessions": n_up,
            "avg_first5_body_tokens": round(avg_first),
            "avg_last5_body_tokens": round(avg_last),
            "ratio": round(avg_last / max(1.0, avg_first), 2),
        }

    tool_char_lens.sort()
    tool_len_stats = {
        "count": len(tool_char_lens),
        "p50_chars": percentile(tool_char_lens, 0.50),
        "p95_chars": percentile(tool_char_lens, 0.95),
        "p99_chars": percentile(tool_char_lens, 0.99),
        "over_12k_pct": round(
            sum(1 for x in tool_char_lens if x > 12000) * 100.0 / max(1, len(tool_char_lens)),
            2,
        ),
    }

    top_sessions = []
    for r in sorted(recs, key=lambda x: -(x["prompt"] + x["out"]))[: max(1, args.top)]:
        item = {
            "session_ref": str(r["id"])[:8],
            "source": r["source"],
            "calls": r["calls"],
            "tokens": r["prompt"] + r["out"],
            "token_share_pct": round((r["prompt"] + r["out"]) * 100.0 / max(1, total_tokens_all), 1),
            "est_cost_usd": round(r["cost"], 4),
        }
        if args.show_titles:
            item["title"] = r["title"][:40]
        top_sessions.append(item)

    result = {
        "adapter": adapter,
        "window_days": args.days,
        "sessions": len(recs),
        "calls": total_calls,
        "excluded_trimmed_from_fit": excluded_trimmed,
        "prompt_tokens": total_prompt,
        "fixed_tokens": round(total_fixed),
        "dynamic_tokens": round(total_dyn),
        "output_tokens": total_out,
        "reasoning_tokens": total_reas,
        "reasoning_proxy_tokens": reasoning_proxy_tokens if total_reas == 0 else None,
        "fixed_share_pct": round(total_fixed * 100.0 / max(1, total_prompt), 1),
        "dynamic_share_pct": round(total_dyn * 100.0 / max(1, total_prompt), 1),
        "uncached_tokens": total_uncached,
        "cached_tokens": total_cached,
        "cache_hit_pct": round(total_cached * 100.0 / max(1, total_uncached + total_cached), 1),
        "pricing_usd_per_m": {
            "uncached_in": args.in_price,
            "cache_read": args.cache_price,
            "output": args.out_price,
        },
        "est_cost_usd": round(cost_total, 4),
        "cost_split_usd": {
            "uncached": round(cost_unc, 4),
            "cache": round(cost_cache, 4),
            "output": round(cost_out, 4),
        },
        "cost_split_pct": {
            "uncached": round(cost_unc * 100.0 / max(1e-9, cost_total), 1),
            "cache": round(cost_cache * 100.0 / max(1e-9, cost_total), 1),
            "output": round(cost_out * 100.0 / max(1e-9, cost_total), 1),
        },
        "prefix_per_source": {k: round(v) for k, v in prefix_a.items() if v > 0},
        "low_confidence_fit_sources": fit_low_conf,
        "dynamic_breakdown": dynamic_breakdown,
        "call_buckets": bucket_summary,
        "long_session_growth": growth_summary,
        "waste_signals": {
            "compressed_summary_messages": compressed_count if has_comp_col else None,
            "skill_view_total": skill_view_total,
            "skill_view_duplicate_in_same_session": skill_view_dup,
            "tool_output_chars": tool_len_stats,
        },
        "top_sessions": top_sessions,
    }
    result["diagnosis"] = build_diagnosis(result)

    if args.skills_dir:
        _sdir = os.path.dirname(os.path.abspath(__file__))
        if _sdir not in sys.path:
            sys.path.insert(0, _sdir)
        from audit_skills import run_skill_audit

        sa = run_skill_audit(skill_dirs=args.skills_dir, sessions=raw_sessions, days=args.days)
        result["skill_audit"] = sa
        if sa.get("unused_count") and sa["unused_count"] >= 10:
            result["diagnosis"]["plan_b_need_confirm"].append(
                f"【清理长期 0 调用 Skill】检测到 {sa['unused_count']} 个 Skill 近 {args.days} 天 0 调用（约占索引 {sa['unused_index_est_tokens']:,} tok/轮），"
                "建议逐项确认后归档或停用，切勿自动删除。"
            )
        if sa.get("name_duplicates") or sa.get("overlap_candidates"):
            result["diagnosis"]["plan_b_need_confirm"].append(
                f"【复核重复/疑似冲突 Skill】发现 {len(sa['name_duplicates'])} 组同名重复、"
                f"{len(sa['overlap_candidates'])} 对高相似度候选，请由 Agent 读取对应 SKILL.md 复核规则冲突后再决定合并。"
            )

    if args.report_md:
        md = render_markdown_report(result)
        out_path = os.path.expanduser(args.report_md)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"[ok] health report written to: {out_path}", file=sys.stderr)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    m = 1e6
    diag = result["diagnosis"]
    print(f"=== Token 用量自审体检报告（{adapter} · 近 {args.days} 天）===")
    print(f"体检评级: {diag['grade']}")
    print(f"会话: {result['sessions']} 场 | 调用: {total_calls} 次 | 回归剔除异常裁剪会话: {excluded_trimmed} 场")
    print(
        f"输入总量: {total_prompt/m:.2f}M = 固定前缀 {total_fixed/m:.2f}M ({result['fixed_share_pct']}%) "
        f"+ 动态上下文 {total_dyn/m:.2f}M ({result['dynamic_share_pct']}%)"
    )
    print(
        f"估算费用: ${result['est_cost_usd']:.4f} | "
        f"新内容 {result['cost_split_pct']['uncached']}% / 缓存读 {result['cost_split_pct']['cache']}% / 输出 {result['cost_split_pct']['output']}%"
    )
    print("\n六项浪费信号体检:")
    for c in diag["checks"]:
        print(f"  {c['status']} {c['item']}: {c['evidence']}")
    print("\n优先行动建议 (A 级零影响):")
    for item in diag["plan_a_zero_impact"]:
        print(f"  - {item}")
    if diag["plan_b_need_confirm"]:
        print("\n需确认建议 (B 级):")
        for item in diag["plan_b_need_confirm"]:
            print(f"  - {item}")


if __name__ == "__main__":
    main()
