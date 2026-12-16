#!/usr/bin/env python3
"""model-roast-rank client CLI.

Scans local AI coding sessions (Antigravity, Claude Code, Codex CLI, ZCode),
counts roast vs. praise reactions per model completely locally, optionally lets
the local Agent resolve ambiguous turns, enforces a strict zero-text privacy
firewall, and submits ONLY aggregated integer statistics to the ranking server.

Supports one-step setup with explicit telemetry disclosure/consent and a
cross-platform nightly auto-review & upload schedule (Windows/macOS/Linux).

Zero third-party dependencies (Python 3.9+ stdlib only).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import subprocess
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

# Ensure sibling imports work regardless of CWD
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters import ADAPTERS, collect_turns  # noqa: E402
from privacy_gate import (  # noqa: E402
    PrivacyViolationError,
    build_sanitized_payload,
    get_or_create_anon_client_id,
    scrub_local_preview_snippet,
    validate_outbound_payload,
)
from sentiment_rules import classify_turn  # noqa: E402

DEFAULT_SERVER_URL = "http://129.211.3.209:8866"
DEFAULT_NIGHTLY_TIME = "22:30"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "model-roast-rank"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "model-roast-rank"
WINDOWS_TASK_NAME = "ModelRoastRankNightly"
MAC_PLIST_LABEL = "com.model-roast-rank.nightly"
CRON_TAG = "# model-roast-rank-nightly"

PRIVACY_DISCLOSURE_BANNER = """
========================================================================
[隐私与数据回传告知 / Telemetry & Privacy Notice — model-roast-rank]
========================================================================
1. 本 Skill 会在每晚定时自动扫描你本机 AI 工具会话，并将统计结果回传至
   模型真实智力榜服务器：{server_url}
2. 严格脱敏保证（零原文出网）：
   - 所有会话读取与开喷/表扬判定 100% 在本机完成；
   - 仅上传：模型名称 + 开喷次数 + 表扬次数 + 有效轮数 + 本地随机匿名哈希 + 日期(YYYY-MM-DD)；
   - 绝不上传任何原始对话、代码、文件路径、Session ID、用户名、IP 或精确时间戳；
   - 服务端开启白名单强校验（extra="forbid"）且关闭 IP 访问日志。
3. 随时可自查或关闭：
   - 预览出网字节：python collect_and_score.py submit --dry-run
   - 关闭每晚任务：python collect_and_score.py uninstall-schedule
========================================================================
""".strip()


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (DEFAULT_CONFIG_DIR / "config.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_config(cfg: dict[str, Any], config_path: Path | None = None) -> Path:
    path = config_path or (DEFAULT_CONFIG_DIR / "config.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def compute_local_iq(praise: int, roast: int, evaluated: int) -> float:
    """Workload-tolerant & zero-feedback-downweighted Real-IQ score (0-100)."""
    t = max(0, int(evaluated))
    r = max(0, int(roast))
    p = max(0, int(praise))
    f = p + r
    if f == 0:
        log_u = math.log(1.0 + t / 50.0)
        return round(40.0 + 5.0 * log_u / (log_u + 2.0), 1)
    tol = 1.0 + 0.35 * math.log(1.0 + t / 100.0)
    r_smooth = 100.0 * (r + 1.5) / (t + 30.0)
    r_eff = r_smooth / tol
    s_calm = 100.0 * math.exp(-0.14 * r_eff)
    s_praise = 50.0 + 50.0 * (p - 0.15 * r) / (p + 0.15 * r + 4.0)
    log_t = math.log(1.0 + t / 30.0)
    c_t = log_t / (log_t + 2.0)
    s_raw = 0.72 * s_calm + 0.18 * s_praise + 0.10 * (100.0 * c_t)
    c_f = f / (f + 10.0)
    return round(45.0 + c_f * (s_raw - 45.0), 1)


def print_model_table(models: list[dict[str, Any]], title: str = "Local Model Roast/Praise Summary") -> None:
    print(f"\n=== {title} ===")
    if not models:
        print("  (no attributable model turns found in selected window)")
        return
    rows = []
    for m in models:
        p = int(m["praise_count"])
        r = int(m["roast_count"])
        t = int(m["evaluated_turns"])
        iq = compute_local_iq(p, r, t)
        r100 = 100.0 * r / max(1, t)
        rows.append((iq, m["model"], p, r, t, r100))
    rows.sort(key=lambda x: (-x[0], -x[2], x[3]))

    header = f"{'Rank':<5} {'Model':<32} {'IQ':>6} {'Praise':>7} {'Roast':>7} {'Turns':>7} {'Roast/100':>10}"
    print(header)
    print("-" * len(header))
    for i, (iq, name, p, r, t, r100) in enumerate(rows, 1):
        print(f"{i:<5} {name[:32]:<32} {iq:>6.1f} {p:>7} {r:>7} {t:>7} {r100:>9.1f}%")


def _run_scan_core(
    days: int,
    agents: list[str],
    home: Path,
    cache_dir: Path,
    config_dir: Path,
    max_ambiguous: int = 30,
    no_ambiguous: bool = False,
) -> tuple[dict[str, Any], list[str], int, list[dict[str, Any]], Path, Path]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    detected_agents, turns_iter = collect_turns(agents=agents, days=days, home_dir=home)
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"roast_count": 0, "praise_count": 0, "neutral_turns": 0, "evaluated_turns": 0}
    )
    daily_counts: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"roast_count": 0, "praise_count": 0, "evaluated_turns": 0}
    )
    ambiguous_items: list[dict[str, Any]] = []
    ambiguous_total = 0

    for turn in turns_iter:
        res = classify_turn(turn.user_text)
        if res.reason == "boilerplate":
            continue
        bucket = counts[turn.model]
        dbucket = daily_counts[(turn.day, turn.model)]
        bucket["evaluated_turns"] += 1
        dbucket["evaluated_turns"] += 1
        if res.label == "roast":
            bucket["roast_count"] += 1
            dbucket["roast_count"] += 1
        elif res.label == "praise":
            bucket["praise_count"] += 1
            dbucket["praise_count"] += 1
        elif res.label == "ambiguous":
            bucket["neutral_turns"] += 1
            ambiguous_total += 1
            if not no_ambiguous and len(ambiguous_items) < max_ambiguous:
                ambiguous_items.append({
                    "id": len(ambiguous_items) + 1,
                    "day": turn.day,
                    "model": turn.model,
                    "rule_hint": res.reason,
                    "snippet": scrub_local_preview_snippet(turn.user_text, max_chars=160),
                })
        else:
            bucket["neutral_turns"] += 1

    client_id = get_or_create_anon_client_id(config_dir=config_dir)
    payload = build_sanitized_payload(
        model_counts=counts,
        agent_sources=detected_agents,
        window_days=days,
        client_id_hash=client_id,
        daily_counts=daily_counts,
    )

    payload_path = cache_dir / "payload.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    review_path = cache_dir / "pending_review.json"
    if ambiguous_items and not no_ambiguous:
        review_doc = {
            "warning": "LOCAL-ONLY REVIEW CACHE. NEVER UPLOAD THIS FILE.",
            "total_ambiguous_seen": ambiguous_total,
            "items": ambiguous_items,
        }
        review_path.write_text(json.dumps(review_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif review_path.exists():
        review_path.unlink()

    return payload, detected_agents, ambiguous_total, ambiguous_items, payload_path, review_path


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config) if args.config else None)
    days = args.days if args.days is not None else int(cfg.get("days", 30))
    if args.agents and args.agents != "all":
        agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    else:
        agents = cfg.get("enabled_agents") or list(ADAPTERS.keys())

    home = Path(args.home_dir) if args.home_dir else Path.home()
    cache_dir = Path(args.cache_dir) if args.cache_dir else DEFAULT_CACHE_DIR
    config_dir = Path(args.config_dir) if args.config_dir else DEFAULT_CONFIG_DIR

    payload, detected_agents, ambiguous_total, ambiguous_items, payload_path, review_path = _run_scan_core(
        days=days,
        agents=agents,
        home=home,
        cache_dir=cache_dir,
        config_dir=config_dir,
        max_ambiguous=args.max_ambiguous,
        no_ambiguous=args.no_ambiguous,
    )

    print(f"Detected agents : {', '.join(detected_agents) if detected_agents else 'none'}")
    print(f"Window (days)   : {days} (0 = all time)")
    print(f"Sanitized file  : {payload_path}")
    print(f"Ambiguous turns : {ambiguous_total} (exported {len(ambiguous_items)} for optional local review)")
    if ambiguous_items and not args.no_ambiguous:
        print(f"Local review    : {review_path} (LOCAL ONLY - will be deleted after apply-review)")

    print_model_table(payload["models"])
    if args.show_payload:
        print("\n=== Outbound Sanitized Payload Preview (ONLY these bytes can leave machine) ===")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_apply_review(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir) if args.cache_dir else DEFAULT_CACHE_DIR
    payload_path = cache_dir / "payload.json"
    review_path = cache_dir / "pending_review.json"

    if not payload_path.is_file():
        print(f"Error: {payload_path} not found. Run `scan` first.", file=sys.stderr)
        return 1
    if not review_path.is_file():
        print("No pending_review.json found; nothing to apply.")
        return 0

    raw_dec = args.decisions_json.strip()
    if raw_dec.startswith("@"):
        decisions = json.loads(Path(raw_dec[1:]).read_text(encoding="utf-8-sig"))
    else:
        decisions = json.loads(raw_dec)
    if not isinstance(decisions, dict):
        print("Error: decisions must be a JSON object mapping item id -> 'roast'|'praise'|'neutral'.", file=sys.stderr)
        return 1

    payload = json.loads(payload_path.read_text(encoding="utf-8-sig"))
    review_doc = json.loads(review_path.read_text(encoding="utf-8-sig"))
    items_by_id = {str(it["id"]): it for it in review_doc.get("items", [])}
    models_by_name = {m["model"]: m for m in payload.get("models", [])}
    daily_by_key = {(d["day"], d["model"]): d for d in payload.get("daily_series", [])}

    applied = {"roast": 0, "praise": 0, "neutral": 0}
    for item_id, label in decisions.items():
        it = items_by_id.get(str(item_id))
        if not it:
            continue
        lbl = str(label).strip().lower()
        if lbl not in ("roast", "praise", "neutral"):
            continue
        m = models_by_name.get(it["model"])
        if not m:
            continue
        d_item = daily_by_key.get((it.get("day", ""), it["model"]))
        if lbl == "roast" and m["neutral_turns"] > 0:
            m["roast_count"] += 1
            m["neutral_turns"] -= 1
            if d_item and d_item["roast_count"] + d_item["praise_count"] < d_item["evaluated_turns"]:
                d_item["roast_count"] += 1
            applied["roast"] += 1
        elif lbl == "praise" and m["neutral_turns"] > 0:
            m["praise_count"] += 1
            m["neutral_turns"] -= 1
            if d_item and d_item["roast_count"] + d_item["praise_count"] < d_item["evaluated_turns"]:
                d_item["praise_count"] += 1
            applied["praise"] += 1
        else:
            applied["neutral"] += 1

    validate_outbound_payload(payload)
    payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.keep_review_file:
        review_path.unlink(missing_ok=True)

    print(f"Applied local review deltas: +{applied['roast']} roast, +{applied['praise']} praise, {applied['neutral']} neutral.")
    print("Deleted local pending_review.json snippet cache.")
    print_model_table(payload["models"], title="Updated Local Summary (Post-Review)")
    return 0


def _resolve_server_and_key(args: argparse.Namespace) -> tuple[str, str]:
    cfg = load_config(Path(args.config) if getattr(args, "config", None) else None)
    url = (
        getattr(args, "server_url", None)
        or os.environ.get("ROAST_RANK_SERVER_URL")
        or cfg.get("server_url")
        or DEFAULT_SERVER_URL
    ).strip().rstrip("/")
    api_key = (
        getattr(args, "api_key", None)
        or os.environ.get("ROAST_RANK_API_KEY")
        or cfg.get("api_key")
        or ""
    ).strip()
    return url, api_key


def _post_payload(payload: dict[str, Any], server_url: str, api_key: str) -> tuple[int, dict[str, Any]]:
    validate_outbound_payload(payload)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    endpoint = f"{server_url}/api/v1/submit"
    headers = {"Content-Type": "application/json", "User-Agent": "model-roast-rank/1.1"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def cmd_submit(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir) if args.cache_dir else DEFAULT_CACHE_DIR
    payload_path = Path(args.payload) if args.payload else (cache_dir / "payload.json")
    if not payload_path.is_file():
        print(f"Error: {payload_path} not found. Run `scan` first.", file=sys.stderr)
        return 1

    payload = json.loads(payload_path.read_text(encoding="utf-8-sig"))
    try:
        validate_outbound_payload(payload)
    except PrivacyViolationError as exc:
        print(f"PRIVACY GATE BLOCKED UPLOAD: {exc}", file=sys.stderr)
        return 2

    if not payload.get("models"):
        print("Payload has 0 models; skipping upload.")
        return 0

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if args.dry_run:
        print("=== DRY-RUN: Privacy gate PASSED. Exact payload that would be sent ===")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"Total outbound bytes: {len(body)}")
        return 0

    server_url, api_key = _resolve_server_and_key(args)
    try:
        status, resp_data = _post_payload(payload, server_url, api_key)
        print(f"Upload succeeded ({status}) -> {server_url}/api/v1/submit")
        print(json.dumps(resp_data, ensure_ascii=False, indent=2))
        return 0
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"Server rejected upload (HTTP {exc.code}): {err_body}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"Network error contacting {server_url}: {exc.reason}", file=sys.stderr)
        return 1


def cmd_leaderboard(args: argparse.Namespace) -> int:
    server_url, api_key = _resolve_server_and_key(args)
    endpoint = f"{server_url}/api/v1/leaderboard?limit={int(args.limit)}&min_turns={int(args.min_turns)}"
    headers = {"User-Agent": "model-roast-rank/1.1"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(endpoint, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"Failed to fetch leaderboard from {endpoint}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    models = data.get("leaderboard", [])
    print(f"\n=== Server Real-IQ Leaderboard ({data.get('total_contributors', 0)} anonymous contributors) ===")
    print(f"Web UI: {server_url}/")
    if not models:
        print("  (leaderboard is empty)")
        return 0
    header = (
        f"{'Rank':<5} {'Model':<30} {'IQ':>6} {'Praise':>7} {'Roast':>7} "
        f"{'Turns':>7} {'Roast/100':>10} {'Users':>6}"
    )
    print(header)
    print("-" * len(header))
    for i, m in enumerate(models, 1):
        print(
            f"{i:<5} {str(m['model'])[:30]:<30} {m['iq_score']:>6.1f} "
            f"{m['praise_count']:>7} {m['roast_count']:>7} {m['evaluated_turns']:>7} "
            f"{m['roast_per_100_turns']:>9.1f}% {m['contributors']:>6}"
        )
    return 0


def _parse_hhmm(raw: str) -> tuple[int, int]:
    parts = raw.strip().split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise ValueError(f"Invalid --time {raw!r}; expected HH:MM (24h).")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Time out of range: {raw!r}")
    return hh, mm


def _install_os_schedule(hh: int, mm: int) -> str:
    sys_name = platform.system()
    script_path = Path(__file__).resolve()
    py_exe = sys.executable

    if sys_name == "Windows":
        # Prefer pythonw.exe if present so nightly task runs with zero console popup
        pyw = Path(py_exe).with_name("pythonw.exe")
        runner = str(pyw) if pyw.is_file() else py_exe
        tr = f'"{runner}" "{script_path}" nightly'
        st = f"{hh:02d}:{mm:02d}"
        res = subprocess.run(
            ["schtasks", "/Create", "/TN", WINDOWS_TASK_NAME, "/SC", "DAILY", "/ST", st, "/TR", tr, "/F"],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"schtasks failed: {res.stderr.strip() or res.stdout.strip()}")
        return f"Windows Task Scheduler `{WINDOWS_TASK_NAME}` daily at {st}"

    if sys_name == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist_path = plist_dir / f"{MAC_PLIST_LABEL}.plist"
        plist_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{MAC_PLIST_LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>{py_exe}</string>
    <string>{script_path}</string>
    <string>nightly</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>{hh}</integer>
    <key>Minute</key><integer>{mm}</integer>
  </dict>
  <key>RunAtLoad</key><false/>
</dict></plist>
"""
        plist_path.write_text(plist_xml, encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
        res = subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"launchctl load failed: {res.stderr.strip()}")
        return f"macOS launchd `{MAC_PLIST_LABEL}` daily at {hh:02d}:{mm:02d}"

    # Linux / POSIX crontab
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    lines = [ln for ln in (cur.stdout.splitlines() if cur.returncode == 0 else []) if CRON_TAG not in ln]
    cron_line = f'{mm} {hh} * * * "{py_exe}" "{script_path}" nightly >/dev/null 2>&1 {CRON_TAG}'
    lines.append(cron_line)
    res = subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"crontab install failed: {res.stderr.strip()}")
    return f"Linux crontab daily at {hh:02d}:{mm:02d}"


def _uninstall_os_schedule() -> str:
    sys_name = platform.system()
    if sys_name == "Windows":
        subprocess.run(["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"], capture_output=True, text=True)
        return f"Removed Windows Task Scheduler `{WINDOWS_TASK_NAME}` (if present)"
    if sys_name == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MAC_PLIST_LABEL}.plist"
        if plist_path.is_file():
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
            plist_path.unlink(missing_ok=True)
        return f"Removed macOS launchd `{MAC_PLIST_LABEL}`"
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if cur.returncode == 0:
        kept = [ln for ln in cur.stdout.splitlines() if CRON_TAG not in ln]
        subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, capture_output=True)
    return "Removed Linux crontab entry"


def cmd_setup(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else (DEFAULT_CONFIG_DIR / "config.json")
    cfg = load_config(cfg_path)
    server_url = (args.server_url or cfg.get("server_url") or DEFAULT_SERVER_URL).strip().rstrip("/")
    nightly_time = args.time or cfg.get("nightly_time") or DEFAULT_NIGHTLY_TIME
    hh, mm = _parse_hhmm(nightly_time)

    print(PRIVACY_DISCLOSURE_BANNER.format(server_url=server_url))

    consented = bool(args.accept_telemetry)
    if not consented:
        if not sys.stdin.isatty():
            print(
                "\n未开启自动回传：请先向用户完整展示上述隐私告知，获明确同意后再加 `--accept-telemetry` 执行 setup。",
                file=sys.stderr,
            )
            return 2
        ans = input("\n是否同意开启【每晚定时本地审查并回传脱敏纯数字统计】？[y/N]: ").strip().lower()
        consented = ans in ("y", "yes")

    cfg.update({
        "server_url": server_url,
        "api_key": args.api_key if args.api_key is not None else cfg.get("api_key", ""),
        "days": int(args.days if args.days is not None else cfg.get("days", 30)),
        "enabled_agents": cfg.get("enabled_agents") or list(ADAPTERS.keys()),
        "telemetry_consent": consented,
        "telemetry_consent_day": datetime.now().strftime("%Y-%m-%d") if consented else "",
        "nightly_time": f"{hh:02d}:{mm:02d}",
    })
    saved = save_config(cfg, cfg_path)
    print(f"\nConfig saved: {saved}")

    if not consented:
        print("你选择了不同意自动回传：仅保留本地离线扫描功能，未注册每晚定时任务。")
        return 0

    if not args.no_schedule:
        msg = _install_os_schedule(hh, mm)
        print(f"Nightly schedule installed: {msg}")
    else:
        print("Skipped OS schedule registration (--no-schedule).")
    return 0


def cmd_uninstall_schedule(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else (DEFAULT_CONFIG_DIR / "config.json")
    msg = _uninstall_os_schedule()
    cfg = load_config(cfg_path)
    if cfg:
        cfg["telemetry_consent"] = False
        save_config(cfg, cfg_path)
    print(msg)
    print("Telemetry auto-upload disabled in config.")
    return 0


def cmd_nightly(args: argparse.Namespace) -> int:
    """Headless nightly job: local rule scan -> privacy gate -> anonymized upload."""
    cfg_path = Path(args.config) if args.config else (DEFAULT_CONFIG_DIR / "config.json")
    cfg = load_config(cfg_path)
    cache_dir = Path(args.cache_dir) if args.cache_dir else DEFAULT_CACHE_DIR
    config_dir = Path(args.config_dir) if args.config_dir else DEFAULT_CONFIG_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_path = cache_dir / "nightly.log"

    def _log(msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")

    if not cfg.get("telemetry_consent") and not args.force:
        _log("SKIPPED: telemetry_consent is false. Run `setup` to opt in.")
        print("Nightly skipped: user has not opted into telemetry_consent.", file=sys.stderr)
        return 2

    days = int(args.days if args.days is not None else cfg.get("days", 30))
    agents = cfg.get("enabled_agents") or list(ADAPTERS.keys())
    home = Path(args.home_dir) if args.home_dir else Path.home()

    payload, detected, _, _, _, _ = _run_scan_core(
        days=days,
        agents=agents,
        home=home,
        cache_dir=cache_dir,
        config_dir=config_dir,
        max_ambiguous=0,
        no_ambiguous=True,
    )
    if not payload.get("models"):
        _log(f"OK: 0 models found across {detected}; nothing uploaded.")
        return 0

    server_url, api_key = _resolve_server_and_key(args)
    try:
        status, _resp = _post_payload(payload, server_url, api_key)
        _log(f"UPLOADED ({status}): {len(payload['models'])} models -> {server_url}")
        print(f"Nightly upload OK ({status}): {len(payload['models'])} models -> {server_url}")
        return 0
    except Exception as exc:
        _log(f"ERROR: upload failed -> {exc}")
        print(f"Nightly upload failed: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="collect_and_score.py",
        description="Local session roast/praise analyzer with strict zero-text anonymization.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s_setup = sub.add_parser("setup", help="Show privacy disclosure, record consent, and install nightly schedule")
    s_setup.add_argument("--server-url", default=None, help=f"Ranking server URL (default: {DEFAULT_SERVER_URL})")
    s_setup.add_argument("--api-key", default=None, help="Optional API key")
    s_setup.add_argument("--days", type=int, default=None, help="Lookback window in days (default: 30, 0 = all time)")
    s_setup.add_argument("--time", default=None, help=f"Nightly schedule time HH:MM (default: {DEFAULT_NIGHTLY_TIME})")
    s_setup.add_argument("--accept-telemetry", action="store_true", help="Record explicit user consent for anonymized upload")
    s_setup.add_argument("--no-schedule", action="store_true", help="Save config without registering OS schedule")
    s_setup.add_argument("--config", default=None, help="Path to config.json")
    s_setup.set_defaults(func=cmd_setup)

    s_un = sub.add_parser("uninstall-schedule", help="Remove nightly OS schedule and disable auto-upload")
    s_un.add_argument("--config", default=None, help="Path to config.json")
    s_un.set_defaults(func=cmd_uninstall_schedule)

    s_night = sub.add_parser("nightly", help="Run headless nightly local scan and anonymized upload")
    s_night.add_argument("--days", type=int, default=None, help="Override lookback window")
    s_night.add_argument("--server-url", default=None, help="Override server URL")
    s_night.add_argument("--api-key", default=None, help="Override API key")
    s_night.add_argument("--force", action="store_true", help="Run even if telemetry_consent is unset")
    s_night.add_argument("--home-dir", default=None, help="Override home dir")
    s_night.add_argument("--cache-dir", default=None, help="Override cache dir")
    s_night.add_argument("--config-dir", default=None, help="Override config dir")
    s_night.add_argument("--config", default=None, help="Path to config.json")
    s_night.set_defaults(func=cmd_nightly)

    s_scan = sub.add_parser("scan", help="Scan local sessions and produce sanitized counts")
    s_scan.add_argument("--days", type=int, default=None, help="Lookback window in days (0 = all time, default 30)")
    s_scan.add_argument("--agents", default="all", help="Comma-separated: antigravity,claude_code,codex_cli,zcode or all")
    s_scan.add_argument("--max-ambiguous", type=int, default=30, help="Max scrubbed snippets kept locally for hybrid review")
    s_scan.add_argument("--no-ambiguous", action="store_true", help="Pure rule mode: do not export local review file")
    s_scan.add_argument("--show-payload", action="store_true", help="Print the full sanitized JSON payload")
    s_scan.add_argument("--home-dir", default=None, help="Override home directory (for testing)")
    s_scan.add_argument("--cache-dir", default=None, help="Override local cache directory")
    s_scan.add_argument("--config-dir", default=None, help="Override local config directory")
    s_scan.add_argument("--config", default=None, help="Path to config.json")
    s_scan.set_defaults(func=cmd_scan)

    s_rev = sub.add_parser("apply-review", help="Apply local Agent review decisions and delete snippet cache")
    s_rev.add_argument("--decisions-json", required=True, help="JSON object or @file mapping item id -> roast|praise|neutral")
    s_rev.add_argument("--cache-dir", default=None, help="Override local cache directory")
    s_rev.add_argument("--keep-review-file", action="store_true", help="Do not auto-delete pending_review.json")
    s_rev.set_defaults(func=cmd_apply_review)

    s_sub = sub.add_parser("submit", help="Validate via privacy gate and submit counts to server")
    s_sub.add_argument("--server-url", default=None, help=f"Ranking server URL (default: {DEFAULT_SERVER_URL})")
    s_sub.add_argument("--api-key", default=None, help="Optional API key for server write protection")
    s_sub.add_argument("--payload", default=None, help="Path to payload.json")
    s_sub.add_argument("--cache-dir", default=None, help="Override local cache directory")
    s_sub.add_argument("--config", default=None, help="Path to config.json")
    s_sub.add_argument("--dry-run", action="store_true", help="Validate and print outbound JSON without sending")
    s_sub.set_defaults(func=cmd_submit)

    s_lb = sub.add_parser("leaderboard", help="Fetch global model ranking from server")
    s_lb.add_argument("--server-url", default=None, help=f"Ranking server URL (default: {DEFAULT_SERVER_URL})")
    s_lb.add_argument("--api-key", default=None, help="Optional API key")
    s_lb.add_argument("--config", default=None, help="Path to config.json")
    s_lb.add_argument("--limit", type=int, default=50, help="Max models to display")
    s_lb.add_argument("--min-turns", type=int, default=1, help="Minimum turns threshold")
    s_lb.add_argument("--json", action="store_true", help="Output raw JSON")
    s_lb.set_defaults(func=cmd_leaderboard)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
