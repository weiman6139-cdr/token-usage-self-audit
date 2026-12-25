#!/usr/bin/env python3
"""Skill 治理自查脚本（只读、零第三方依赖、纯 Python 标准库）。

功能：
  1. 盘点指定目录下所有已安装的 Skill（解析 SKILL.md 的 name / description / 索引体积 / 正文大小）
  2. 结合近 N 天 Agent 日志（hermes / claude-code / codex / jsonl）交叉比对，筛出「长期 0 调用 Skill」
  3. 筛出「同名/多版本重复」与「触发描述高度重叠」候选对，供 Agent 做语义冲突复核
  4. 标记正文过大的 SKILL.md（建议拆分为 SKILL.md + references/）

注意：
  - 全程只读，绝不自动删除或修改任何 Skill。
  - 输出路径自动将用户主目录替换为 `~/`，避免泄露本机用户名。

用法示例：
    python3 audit_skills.py --days 30
    python3 audit_skills.py --days 30 --skills-dir ~/.agents/skills --skills-dir ~/.hermes/skills
    python3 audit_skills.py --days 30 --format claude-code --json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from typing import Dict, List, Optional, Set, Tuple

# 同目录导入 decompose_usage 的通用数据源加载器与 token 估算函数
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from decompose_usage import (  # noqa: E402
    detect_format_and_path,
    est_tokens,
    load_claude_code,
    load_codex,
    load_generic_jsonl,
    load_hermes,
)

VERSION_SUFFIX_RE = re.compile(r"[-_]?v?\d+(\.\d+)*$", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+|localhost(?::\d+)?|127\.0\.0\.1(?::\d+)?", re.IGNORECASE)
EN_WORD_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")
ZH_SEQ_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

STOP_EN = {
    "the", "and", "for", "with", "when", "user", "asks", "use", "this", "skill",
    "that", "from", "into", "your", "you", "can", "will", "not", "are", "have",
    "has", "all", "any", "only", "also", "such", "more", "most", "using", "used",
    "help", "helps", "tool", "tools", "file", "files", "data", "content", "make",
    "token", "http", "https", "com", "api", "get", "set", "run", "auto", "local",
}
STOP_ZH = {
    "使用", "用于", "用户", "当用", "需要", "可以", "支持", "提供", "进行", "通过",
    "包括", "以及", "相关", "操作", "功能", "工具", "技能", "这个", "或者", "如果",
    "不负", "负责", "场景", "适用", "触发", "任务", "内容", "信息", "分析", "处理",
    "自动", "获取", "无需", "手动", "配置", "环境", "变量", "本地", "服务", "接口",
    "输入", "根据", "指定", "时候", "直接", "其他", "不要", "因为", "不是", "路由",
}


def mask_home(path: str) -> str:
    home = os.path.expanduser("~")
    abs_p = os.path.abspath(path)
    if abs_p == home:
        return "~"
    if abs_p.startswith(home + os.sep):
        return "~/" + abs_p[len(home) + 1 :]
    return abs_p


def parse_frontmatter(text: str) -> Tuple[str, str]:
    """轻量解析 YAML frontmatter 中的 name 与 description（无需 PyYAML）。"""
    name = ""
    desc = ""
    if not text.startswith("---"):
        return name, desc
    end = text.find("\n---", 3)
    if end == -1:
        return name, desc
    fm = text[3:end]
    lines = fm.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(name|description)\s*:\s*(.*)$", line.strip())
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val in ("|", ">", "|-", ">-"):
                buf = []
                i += 1
                while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t") or not lines[i].strip()):
                    buf.append(lines[i].strip())
                    i += 1
                val = " ".join(x for x in buf if x)
                if key == "name":
                    name = val
                else:
                    desc = val
                continue
            val = val.strip("\"'")
            if key == "name":
                name = val
            else:
                desc = val
        i += 1
    return name.strip(), desc.strip()


def normalize_skill_name(name: str) -> str:
    base = name.strip().lower()
    base = VERSION_SUFFIX_RE.sub("", base)
    return re.sub(r"[-_\s]+", "-", base).strip("-")


def extract_keywords(text: str) -> Set[str]:
    cleaned = URL_RE.sub(" ", text)
    low = cleaned.lower()
    kws: Set[str] = set()
    for w in EN_WORD_RE.findall(low):
        if w not in STOP_EN:
            kws.add(w)
    for seq in ZH_SEQ_RE.findall(cleaned):
        # 中文 2-gram 切词，兼顾短词与领域词
        for i in range(len(seq) - 1):
            bg = seq[i : i + 2]
            if bg not in STOP_ZH:
                kws.add(bg)
    return kws


def suite_prefix(norm_name: str) -> str:
    parts = norm_name.split("-")
    return parts[0] if len(parts) >= 2 and len(parts[0]) >= 2 else ""


def default_skill_dirs() -> List[str]:
    hermes_home = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    candidates = [
        os.path.join(hermes_home, "skills"),
        os.path.expanduser("~/.hermes/skills"),
        os.path.expanduser("~/.agents/skills"),
        os.path.expanduser("~/.claude/skills"),
        os.path.expanduser("~/.codex/skills"),
    ]
    seen: Set[str] = set()
    out: List[str] = []
    for c in candidates:
        if os.path.isdir(c):
            rp = os.path.realpath(c)
            if rp not in seen:
                seen.add(rp)
                out.append(c)
    return out


def discover_skills(skill_dirs: List[str], max_depth: int = 4) -> List[dict]:
    skills: List[dict] = []
    seen_files: Set[str] = set()
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv"}

    for root in skill_dirs:
        root_exp = os.path.expanduser(root)
        if not os.path.isdir(root_exp):
            continue
        root_depth = root_exp.rstrip(os.sep).count(os.sep)
        for cur_dir, dirs, files in os.walk(root_exp):
            cur_depth = cur_dir.rstrip(os.sep).count(os.sep) - root_depth
            dirs[:] = [d for d in dirs if d not in skip_dirs and cur_depth < max_depth]
            if "SKILL.md" not in files:
                continue
            fp = os.path.join(cur_dir, "SKILL.md")
            rp = os.path.realpath(fp)
            if rp in seen_files:
                continue
            seen_files.add(rp)
            try:
                text = open(fp, "r", encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            fm_name, fm_desc = parse_frontmatter(text)
            folder = os.path.basename(cur_dir)
            name = fm_name or folder
            idx_text = f"{name}: {fm_desc}"
            skills.append(
                {
                    "name": name,
                    "norm_name": normalize_skill_name(name),
                    "folder": folder,
                    "description": fm_desc,
                    "path": mask_home(fp),
                    "index_chars": len(idx_text),
                    "index_est_tokens": est_tokens(idx_text),
                    "body_chars": len(text),
                    "keywords": extract_keywords(f"{name} {fm_desc}"),
                }
            )
    return skills


def count_skill_usage(skills: List[dict], sessions: List[dict]) -> Dict[str, int]:
    """统计每个 skill 在日志窗口内的命中次数（skill_view / SKILL.md 路径 / 显式调用）。"""
    hits: Dict[str, int] = {s["path"]: 0 for s in skills}
    if not sessions or not skills:
        return hits

    # 预编译每个 skill 的轻量匹配模式
    patterns = []
    for s in skills:
        tokens = {s["name"].lower(), s["folder"].lower()}
        tokens = {t for t in tokens if len(t) >= 3}
        patterns.append((s["path"], tokens))

    for sess in sessions:
        for m in sess.get("messages", []):
            tname = (m.get("tool_name") or "").lower()
            tc = (m.get("tool_calls") or "").lower()
            content = (m.get("content") or "")
            content_low = content[:1200].lower()

            is_skill_view = tname == "skill_view"
            mentions_skill_md = "skill.md" in tc or "skill.md" in content_low
            if not is_skill_view and not mentions_skill_md:
                continue

            haystack = tc + "\n" + content_low
            for spath, tokens in patterns:
                for tok in tokens:
                    if is_skill_view and tok in haystack:
                        hits[spath] += 1
                        break
                    if mentions_skill_md and (f"/{tok}/skill.md" in haystack or f"{tok}/skill.md" in haystack):
                        hits[spath] += 1
                        break
    return hits


def detect_overlaps(skills: List[dict], threshold: float = 0.35, max_pairs: int = 15) -> dict:
    # 1. 同名 / 归一化同名重复
    by_norm: Dict[str, List[dict]] = {}
    for s in skills:
        by_norm.setdefault(s["norm_name"], []).append(s)
    exact_dups = [
        {
            "norm_name": k,
            "items": [{"name": x["name"], "path": x["path"]} for x in v],
        }
        for k, v in sorted(by_norm.items())
        if len(v) > 1
    ]

    # 2. 描述重叠系数（|A∩B| / min(|A|,|B|)）筛查疑似功能重叠 / 潜在冲突候选对
    # 相比 Jaccard，重叠系数在「一句简述 vs 长篇说明」的跨套件 Skill 对比中更灵敏；
    # 对同套件前缀（如均属 autoglm-* / lark-*）降权，除非相似度 >=0.85（近乎相同的跳转壳）。
    pairs = []
    n = len(skills)
    for i in range(n):
        ki = skills[i]["keywords"]
        if len(ki) < 4:
            continue
        pi = suite_prefix(skills[i]["norm_name"])
        for j in range(i + 1, n):
            if skills[i]["norm_name"] == skills[j]["norm_name"]:
                continue
            kj = skills[j]["keywords"]
            if len(kj) < 4:
                continue
            inter = ki & kj
            if len(inter) < 4:
                continue
            ov = len(inter) / max(1, min(len(ki), len(kj)))
            pj = suite_prefix(skills[j]["norm_name"])
            same_suite = bool(pi and pi == pj)
            score = ov if (not same_suite or ov >= 0.85) else ov * 0.45
            if score >= threshold:
                pairs.append(
                    {
                        "skill_a": skills[i]["name"],
                        "path_a": skills[i]["path"],
                        "skill_b": skills[j]["name"],
                        "path_b": skills[j]["path"],
                        "similarity": round(score, 2),
                        "same_suite": same_suite,
                        "shared_keywords": sorted(inter)[:8],
                    }
                )
    pairs.sort(key=lambda x: (-x["similarity"], x["same_suite"]))
    return {
        "name_duplicates": exact_dups,
        "overlap_candidates": pairs[:max_pairs],
    }


def run_skill_audit(
    skill_dirs: Optional[List[str]] = None,
    sessions: Optional[List[dict]] = None,
    days: int = 30,
    overlap_threshold: float = 0.35,
) -> dict:
    dirs = skill_dirs if skill_dirs else default_skill_dirs()
    skills = discover_skills(dirs)
    hits = count_skill_usage(skills, sessions or [])

    used = []
    unused = []
    oversized = []
    total_index_tokens = 0
    unused_index_tokens = 0

    for s in skills:
        h = hits.get(s["path"], 0)
        total_index_tokens += s["index_est_tokens"]
        entry = {
            "name": s["name"],
            "path": s["path"],
            "hits": h,
            "index_est_tokens": s["index_est_tokens"],
            "body_chars": s["body_chars"],
        }
        if h > 0:
            used.append(entry)
        else:
            unused.append(entry)
            unused_index_tokens += s["index_est_tokens"]
        if s["body_chars"] >= 15_000:
            oversized.append(entry)

    used.sort(key=lambda x: -x["hits"])
    unused.sort(key=lambda x: -x["index_est_tokens"])
    oversized.sort(key=lambda x: -x["body_chars"])
    overlaps = detect_overlaps(skills, threshold=overlap_threshold)

    return {
        "window_days": days,
        "scanned_dirs": [mask_home(d) for d in dirs],
        "has_usage_logs": bool(sessions),
        "total_skills": len(skills),
        "used_count": len(used),
        "unused_count": len(unused) if sessions else None,
        "total_index_est_tokens": total_index_tokens,
        "unused_index_est_tokens": unused_index_tokens if sessions else None,
        "used_skills": used[:20],
        "unused_skills": unused[:30] if sessions else [],
        "oversized_skills": oversized[:10],
        "name_duplicates": overlaps["name_duplicates"],
        "overlap_candidates": overlaps["overlap_candidates"],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="盘点本机 Skill：0 调用清单 + 同名重复 + 功能重叠候选对")
    ap.add_argument("--days", type=int, default=30, help="调用日志统计窗口（默认 30 天）")
    ap.add_argument("--skills-dir", action="append", default=None, help="Skill 目录（可重复传入多次）")
    ap.add_argument(
        "--format",
        choices=["auto", "hermes", "claude-code", "codex", "jsonl", "none"],
        default="auto",
        help="日志格式（传 none 表示仅扫描目录重复/重叠，不比对调用日志）",
    )
    ap.add_argument("--input", "--db", dest="input_path", default=None, help="日志目录或 state.db 路径")
    ap.add_argument("--overlap-threshold", type=float, default=0.35, help="描述重叠系数阈值（默认 0.35）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    args = ap.parse_args()

    sessions: List[dict] = []
    if args.format != "none":
        cut_ts = (dt.datetime.now() - dt.timedelta(days=args.days - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        adapter, resolved = detect_format_and_path(args.format, args.input_path)
        if os.path.exists(resolved):
            if adapter == "hermes":
                sessions, _ = load_hermes(resolved, cut_ts)
            elif adapter == "claude-code":
                sessions, _ = load_claude_code(resolved, cut_ts)
            elif adapter == "codex":
                sessions, _ = load_codex(resolved, cut_ts)
            else:
                sessions, _ = load_generic_jsonl(resolved, cut_ts)

    res = run_skill_audit(
        skill_dirs=args.skills_dir,
        sessions=sessions,
        days=args.days,
        overlap_threshold=args.overlap_threshold,
    )

    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    print(f"=== Skill 治理自查摘要（扫描目录 {len(res['scanned_dirs'])} 个）===")
    print(f"已安装 Skill: {res['total_skills']} 个 | 技能索引总估算: ~{res['total_index_est_tokens']:,} tok/轮")
    if res["has_usage_logs"]:
        print(
            f"近 {res['window_days']} 天调用情况: 已用 {res['used_count']} 个 | "
            f"0 调用 {res['unused_count']} 个（占索引 ~{res['unused_index_est_tokens']:,} tok/轮）"
        )
    else:
        print("未加载到调用日志（仅完成重复、重叠与体积扫描）")

    if res["name_duplicates"]:
        print(f"\n同名 / 多版本重复 ({len(res['name_duplicates'])} 组):")
        for grp in res["name_duplicates"]:
            paths = " | ".join(x["path"] for x in grp["items"])
            print(f"  - {grp['norm_name']}: {paths}")

    if res["overlap_candidates"]:
        print(f"\n疑似功能重叠 / 潜在规则冲突候选对 ({len(res['overlap_candidates'])} 对，建议由 Agent 读正文复核):")
        for p in res["overlap_candidates"]:
            kws = ", ".join(p["shared_keywords"][:5])
            print(f"  - {p['skill_a']} <-> {p['skill_b']} (相似度 {p['similarity']} | 共同词: {kws})")

    if res["oversized_skills"]:
        print(f"\n正文超大 SKILL.md (>=15k 字符，建议拆分 references/):")
        for x in res["oversized_skills"]:
            print(f"  - {x['name']} ({x['body_chars']:,} 字符) {x['path']}")

    if res["unused_skills"]:
        print(f"\n近 {res['window_days']} 天 0 调用 Skill（按索引开销降序，前 {len(res['unused_skills'])} 个）:")
        for x in res["unused_skills"]:
            print(f"  - {x['name']:28s} ~{x['index_est_tokens']:4d} tok/轮  {x['path']}")


if __name__ == "__main__":
    main()
