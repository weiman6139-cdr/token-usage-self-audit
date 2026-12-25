#!/usr/bin/env python3
"""上下文用量只读提醒脚本（只提醒，不自动压缩、不改写任何会话数据）。

设计用于定时任务（如每 30 分钟运行一次，no_agent watchdog 模式）：
  - 只读打开 state.db，扫描最近 N 分钟内有活动的交互式会话
  - 估算「下一轮调用预计发送的上下文」= 固定前缀 + 当前活跃消息 token 估算
  - 超过设定档位（默认 150k / 220k / 300k）时输出一段简短提醒
  - 同一会话同一档位只提醒一次；未超阈值时 stdout 为空（不打扰）

用法：
    python3 context_usage_alert.py --debug
    python3 context_usage_alert.py --db /path/to/state.db --bands 150000,220000,300000
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from typing import Dict, List, Optional, Set

DEFAULT_BANDS = [150_000, 220_000, 300_000]
DEFAULT_INTERACTIVE_SOURCES = {"feishu", "weixin", "api_server", "cli", "telegram", "discord", "slack"}
DEFAULT_PREFIX_MAP: Dict[str, int] = {
    "feishu": 21_000,
    "weixin": 23_000,
    "api_server": 21_000,
    "cli": 18_000,
    "cron": 6_500,
}

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def est_tokens(text: str) -> int:
    """轻量 token 估算：中文字符 0.65 tok/字，其余字符 0.30 tok/字。"""
    if not text:
        return 0
    n_cjk = len(CJK_RE.findall(text))
    return int(0.65 * n_cjk + 0.30 * (len(text) - n_cjk))


def resolve_paths(cli_db: Optional[str], cli_state: Optional[str]) -> tuple[str, str]:
    hermes_home = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    db_path = os.path.expanduser(cli_db) if cli_db else os.path.join(hermes_home, "state.db")
    if cli_state:
        state_file = os.path.expanduser(cli_state)
    else:
        base_dir = os.path.dirname(os.path.abspath(db_path))
        state_file = os.path.join(base_dir, "state", "context_alert_state.json")
    return db_path, state_file


def load_state(state_file: str) -> dict:
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state_file: str, state: dict) -> None:
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    tmp = state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, state_file)


def query_active_sessions(
    db_path: str,
    window_sec: int,
    sources: Set[str],
    prefix_default: int,
) -> List[dict]:
    now = time.time()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        sess_cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
        msg_cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
        title_col = "s.title" if "title" in sess_cols else "'' AS title"

        if "last_activity_at" in sess_cols:
            rows = con.execute(
                f"""SELECT s.id, s.source, {title_col}, s.last_activity_at, s.api_call_count
                    FROM sessions s
                    WHERE s.last_activity_at >= ? AND s.api_call_count > 0
                    ORDER BY s.last_activity_at DESC""",
                (now - window_sec,),
            ).fetchall()
        else:
            # 兼容无 last_activity_at 的 schema：用 messages.MAX(timestamp) 判定真实活跃时间
            rows = con.execute(
                f"""SELECT s.id, s.source, {title_col},
                           COALESCE(m.last_ts, s.started_at) AS last_activity_at,
                           s.api_call_count
                    FROM sessions s
                    LEFT JOIN (SELECT session_id, MAX(timestamp) AS last_ts FROM messages GROUP BY session_id) m
                      ON m.session_id = s.id
                    WHERE COALESCE(m.last_ts, s.started_at) >= ? AND s.api_call_count > 0
                    ORDER BY last_activity_at DESC""",
                (now - window_sec,),
            ).fetchall()

        active_filter = "AND active = 1" if "active" in msg_cols else ""
        tc_col = "tool_calls" if "tool_calls" in msg_cols else "NULL AS tool_calls"

        out = []
        for r in rows:
            src = r["source"] or "unknown"
            if sources and src not in sources:
                continue
            msgs = con.execute(
                f"""SELECT content, {tc_col} FROM messages
                    WHERE session_id = ? {active_filter} AND role != 'session_meta'""",
                (r["id"],),
            ).fetchall()
            body = 0
            for m in msgs:
                body += est_tokens(m["content"] or "") + est_tokens(m["tool_calls"] or "")
            prefix = DEFAULT_PREFIX_MAP.get(src, prefix_default)
            out.append(
                {
                    "id": r["id"],
                    "source": src,
                    "title": (r["title"] or "").strip()[:30],
                    "last_activity_at": float(r["last_activity_at"] or now),
                    "tokens": prefix + body,
                }
            )
        return out
    finally:
        con.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="上下文用量只读提醒（超阈值才输出）")
    ap.add_argument("--db", default=None, help="state.db 路径（默认 $HERMES_HOME/state.db 或 ~/.hermes/state.db）")
    ap.add_argument("--state-file", default=None, help="去重状态文件（默认 <db_dir>/state/context_alert_state.json）")
    ap.add_argument("--bands", default="150000,220000,300000", help="逗号分隔的提醒档位（tokens）")
    ap.add_argument("--window-min", type=int, default=60, help="活跃会话窗口分钟数（默认 60）")
    ap.add_argument(
        "--sources",
        default=",".join(sorted(DEFAULT_INTERACTIVE_SOURCES)),
        help="纳入监测的 source 列表（逗号分隔，传 all 表示全部）",
    )
    ap.add_argument("--prefix-default", type=int, default=20_000, help="未知 source 的默认固定前缀估算")
    ap.add_argument("--debug", action="store_true", help="调试模式：打印所有活跃会话估算，不写状态")
    args = ap.parse_args()

    db_path, state_file = resolve_paths(args.db, args.state_file)
    if not os.path.exists(db_path):
        if args.debug:
            print(f"[debug] database not found: {db_path}", file=sys.stderr)
        sys.exit(0)

    bands = sorted(int(x.strip()) for x in args.bands.split(",") if x.strip())
    sources = set() if args.sources.strip().lower() == "all" else {
        x.strip() for x in args.sources.split(",") if x.strip()
    }

    now = time.time()
    state = load_state(state_file)
    alerts: List[str] = []

    for s in query_active_sessions(db_path, args.window_min * 60, sources, args.prefix_default):
        tok = s["tokens"]
        band = None
        for b in bands:
            if tok >= b:
                band = b
        if args.debug:
            print(f"[debug] {s['source']:10s} {tok:>8,d} tokens  #{str(s['id'])[:8]}  {s['title']}")
            continue
        if band is None:
            continue
        prev = state.get(s["id"], {})
        if prev.get("band", 0) >= band:
            continue
        state[s["id"]] = {"band": band, "ts": now}
        when = dt.datetime.fromtimestamp(s["last_activity_at"]).strftime("%m-%d %H:%M")
        title_part = f"，会话「{s['title']}」" if s["title"] else ""
        alerts.append(
            f"⚠️ 上下文用量提醒（只提醒，不自动压缩）\n"
            f"当前会话预计发送约 {tok / 10000:.1f} 万 tokens（{s['source']}，最后活动 {when}{title_part}）。\n"
            f"不影响继续使用；如果当前话题快收尾，可以手动发「/compress here 2」折叠早期记录并保留最近 2 轮原文，"
            f"或让助手用 100 字总结现状后新开会话。历史原文保留在本地数据库，随时可检索。"
        )

    if not args.debug:
        state = {k: v for k, v in state.items() if now - v.get("ts", 0) < 7 * 86400}
        save_state(state_file, state)

    if alerts:
        print("\n\n".join(alerts))


if __name__ == "__main__":
    main()
