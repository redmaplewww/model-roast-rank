"""Read-only local session adapters for Antigravity, Claude Code, Codex CLI, and ZCode.

Each adapter yields `(model_name, user_reaction_text)` pairs where `model_name`
is strictly the model that produced the IMMEDIATELY PRECEDING assistant turn.
First user prompts (with no prior model output) are skipped so initial task
descriptions or pasted error logs are never misattributed.
"""
from __future__ import annotations

import glob
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from privacy_gate import normalize_model_name


def load_local_model_alias_map(home: Path) -> dict[str, str]:
    """Read-only lookup of custom provider/card aliases -> real upstream model IDs.

    Inspects ONLY model slug/id fields; never reads API keys, tokens, or URLs.
    """
    alias_map: dict[str, str] = {}
    candidates = [
        home / ".zcode" / "cli" / "config.json",
        home / ".zcode" / "v2" / "provider_config.json",
        home / ".codex" / "magpie-models.json",
    ]
    for p in candidates:
        if not p.is_file():
            continue
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig", errors="ignore"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        # Codex magpie-models.json format
        if isinstance(obj.get("models"), list):
            for m in obj["models"]:
                if not isinstance(m, dict):
                    continue
                slug = m.get("slug") or m.get("id")
                real = m.get("upstream_model") or m.get("base_model") or m.get("real_model")
                if isinstance(slug, str) and isinstance(real, str) and slug.strip() and real.strip():
                    alias_map[slug.strip().lower()] = real.strip().lower()
        # ZCode provider -> models dict format
        providers = obj.get("provider") or obj.get("providers")
        if isinstance(providers, dict):
            for pcfg in providers.values():
                if not isinstance(pcfg, dict):
                    continue
                models = pcfg.get("models")
                if isinstance(models, dict):
                    for alias_k, mval in models.items():
                        if not isinstance(mval, dict):
                            continue
                        real = mval.get("upstream_model") or mval.get("real_model") or mval.get("model") or mval.get("id")
                        if isinstance(alias_k, str) and isinstance(real, str) and alias_k.strip() and real.strip():
                            alias_map[alias_k.strip().lower()] = real.strip().lower()
    return alias_map


@dataclass
class ReactionTurn:
    agent: str
    model: str
    user_text: str
    day: str  # YYYY-MM-DD (date granularity only)


def _day_from_iso(val: object, fallback_ts: float) -> str:
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.astimezone().strftime("%Y-%m-%d")
        except Exception:
            if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
                return s[:10]
    return datetime.fromtimestamp(fallback_ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")


def _day_from_ms(ms: object, fallback_ts: float) -> str:
    try:
        v = float(ms)  # type: ignore[arg-type]
        if v > 1e12:
            v /= 1000.0
        if v > 1e8:
            return datetime.fromtimestamp(v, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
    except Exception:
        pass
    return datetime.fromtimestamp(fallback_ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")


def _extract_text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("text", "input_text"):
                    txt = item.get("text")
                    if isinstance(txt, str):
                        parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            return txt
    return ""


def iter_antigravity_turns(home: Path, days: int, alias_map: dict[str, str] | None = None) -> Iterator[ReactionTurn]:
    brain_dir = home / ".gemini" / "antigravity" / "brain"
    if not brain_dir.is_dir():
        return
    cutoff = (time.time() - days * 86400) if days > 0 else 0.0
    pattern = str(brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
    for path in glob.glob(pattern):
        try:
            mtime = os.path.getmtime(path)
            if cutoff > 0 and mtime < cutoff:
                continue
        except OSError:
            continue

        last_model: str | None = None
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    typ = obj.get("type")
                    if typ == "PLANNER_RESPONSE":
                        m = normalize_model_name(obj.get("model"), alias_map=alias_map)
                        if m:
                            last_model = m
                    elif typ == "USER_INPUT":
                        src = str(obj.get("source") or "").lower()
                        if src in ("system", "subagent", "background_task"):
                            continue
                        txt = _extract_text_from_content(obj.get("content"))
                        if last_model and txt.strip():
                            day = _day_from_iso(obj.get("created_at"), mtime)
                            yield ReactionTurn(agent="antigravity", model=last_model, user_text=txt, day=day)
        except OSError:
            continue


def iter_claude_code_turns(home: Path, days: int, alias_map: dict[str, str] | None = None) -> Iterator[ReactionTurn]:
    proj_dir = home / ".claude" / "projects"
    if not proj_dir.is_dir():
        return
    cutoff = (time.time() - days * 86400) if days > 0 else 0.0
    seen_uuids: set[str] = set()
    for path in glob.glob(str(proj_dir / "*" / "*.jsonl")):
        try:
            mtime = os.path.getmtime(path)
            if cutoff > 0 and mtime < cutoff:
                continue
        except OSError:
            continue

        last_model: str | None = None
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    typ = obj.get("type")
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    if typ == "assistant" or msg.get("role") == "assistant":
                        m = normalize_model_name(msg.get("model") or obj.get("model"), alias_map=alias_map)
                        if m:
                            last_model = m
                    elif typ == "user" and msg.get("role") == "user":
                        if obj.get("isSidechain"):
                            continue
                        uid = obj.get("uuid")
                        if isinstance(uid, str) and uid:
                            if uid in seen_uuids:
                                continue
                            seen_uuids.add(uid)
                        content = msg.get("content")
                        # Skip pure tool_result user turns
                        if isinstance(content, list) and all(
                            isinstance(x, dict) and x.get("type") == "tool_result" for x in content
                        ):
                            continue
                        txt = _extract_text_from_content(content)
                        if last_model and txt.strip():
                            day = _day_from_iso(obj.get("timestamp"), mtime)
                            yield ReactionTurn(agent="claude_code", model=last_model, user_text=txt, day=day)
        except OSError:
            continue


def iter_codex_turns(home: Path, days: int, alias_map: dict[str, str] | None = None) -> Iterator[ReactionTurn]:
    sess_dir = home / ".codex" / "sessions"
    if not sess_dir.is_dir():
        return
    cutoff = (time.time() - days * 86400) if days > 0 else 0.0
    seen_msg_ids: set[str] = set()
    # Sort chronologically so original rollout claims the message ID before forked replays
    codex_files = sorted(glob.glob(str(sess_dir / "**" / "*.jsonl"), recursive=True))
    for path in codex_files:
        try:
            mtime = os.path.getmtime(path)
            if cutoff > 0 and mtime < cutoff:
                continue
        except OSError:
            continue

        cur_model: str | None = None
        assistant_replied = False
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    typ = obj.get("type")
                    pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

                    if typ in ("turn_context", "token_usage_record"):
                        m = normalize_model_name(pl.get("model"), alias_map=alias_map)
                        if m:
                            cur_model = m
                    elif typ == "response_item":
                        ptyp = pl.get("type")
                        role = pl.get("role")
                        if ptyp in ("message", "agent_message") and role == "assistant":
                            assistant_replied = True
                        elif ptyp == "message" and role == "user":
                            mid = pl.get("id")
                            if isinstance(mid, str) and mid:
                                if mid in seen_msg_ids:
                                    continue
                                seen_msg_ids.add(mid)
                            txt = _extract_text_from_content(pl.get("content"))
                            if assistant_replied and cur_model and txt.strip():
                                day = _day_from_iso(obj.get("timestamp"), mtime)
                                yield ReactionTurn(agent="codex_cli", model=cur_model, user_text=txt, day=day)
        except OSError:
            continue


def iter_zcode_turns(home: Path, days: int, alias_map: dict[str, str] | None = None) -> Iterator[ReactionTurn]:
    zdir = home / ".zcode"
    if not zdir.is_dir():
        return
    preferred = zdir / "cli" / "db" / "db.sqlite"
    candidates = [str(preferred)] if preferred.is_file() and preferred.stat().st_size > 0 else []
    if not candidates:
        candidates = [
            p for p in glob.glob(str(zdir / "**" / "db.sqlite"), recursive=True)
            if os.path.getsize(p) > 0
        ]
    if not candidates:
        return

    db_path = Path(candidates[0])
    cutoff_ms = int((time.time() - days * 86400) * 1000) if days > 0 else 0
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "message" not in tables or "part" not in tables:
            conn.close()
            return

        # Preload assistant_message_id -> model_id map from model_usage if available
        usage_model_by_msg: dict[str, str] = {}
        if "model_usage" in tables:
            q_mu = "SELECT assistant_message_id, model_id FROM model_usage WHERE assistant_message_id IS NOT NULL"
            params_mu: tuple[object, ...] = ()
            if cutoff_ms > 0:
                q_mu += " AND started_at >= ?"
                params_mu = (cutoff_ms,)
            for amid, mid in cur.execute(q_mu, params_mu):
                nm = normalize_model_name(mid, alias_map=alias_map)
                if amid and nm:
                    usage_model_by_msg[str(amid)] = nm

        # Load text parts for recent messages
        q_msg = "SELECT id, session_id, data, time_created, sequence FROM message"
        params: tuple[object, ...] = ()
        if cutoff_ms > 0:
            q_msg += " WHERE time_created >= ?"
            params = (cutoff_ms,)
        q_msg += " ORDER BY session_id ASC, time_created ASC, sequence ASC"

        msg_rows = cur.execute(q_msg, params).fetchall()
        if not msg_rows:
            conn.close()
            return

        # Fetch text parts only for user messages we will inspect
        fallback_ts = time.time()
        user_msg_ids: list[str] = []
        parsed_msgs: list[tuple[str, str, str, str | None, bool, str]] = []
        for mid, sid, raw_data, tc, _seq in msg_rows:
            try:
                data = json.loads(raw_data) if isinstance(raw_data, str) else {}
            except Exception:
                data = {}
            role = str(data.get("role") or "")
            is_syn = bool(data.get("synthetic"))
            mdl = normalize_model_name(
                data.get("modelId") or data.get("model") or usage_model_by_msg.get(str(mid)),
                alias_map=alias_map,
            )
            day = _day_from_ms(tc, fallback_ts)
            parsed_msgs.append((str(mid), str(sid), role, mdl, is_syn, day))
            if role == "user" and not is_syn:
                user_msg_ids.append(str(mid))

        parts_by_msg: dict[str, list[str]] = {}
        # Query parts in chunks of 400 to respect SQLite bind parameter limit
        for i in range(0, len(user_msg_ids), 400):
            chunk = user_msg_ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            sql_p = f"SELECT message_id, data FROM part WHERE message_id IN ({placeholders}) ORDER BY sequence ASC"
            for pmid, pdata in cur.execute(sql_p, chunk):
                try:
                    po = json.loads(pdata) if isinstance(pdata, str) else {}
                except Exception:
                    continue
                if po.get("type") == "text" and not po.get("synthetic"):
                    txt = po.get("text")
                    if isinstance(txt, str) and txt.strip():
                        parts_by_msg.setdefault(str(pmid), []).append(txt)

        conn.close()

        cur_sid: str | None = None
        last_model: str | None = None
        for mid, sid, role, mdl, is_syn, day in parsed_msgs:
            if sid != cur_sid:
                cur_sid = sid
                last_model = None
            if role == "assistant":
                if mdl:
                    last_model = mdl
            elif role == "user" and not is_syn:
                if last_model and mid in parts_by_msg:
                    txt = "\n".join(parts_by_msg[mid])
                    if txt.strip():
                        yield ReactionTurn(agent="zcode", model=last_model, user_text=txt, day=day)
    except (sqlite3.Error, OSError):
        return


ADAPTERS = {
    "antigravity": iter_antigravity_turns,
    "claude_code": iter_claude_code_turns,
    "codex_cli": iter_codex_turns,
    "zcode": iter_zcode_turns,
}


def collect_turns(
    agents: list[str] | None = None,
    days: int = 30,
    home_dir: Path | None = None,
) -> tuple[list[str], Iterator[ReactionTurn]]:
    """Return `(active_agents, turn_iterator)` across requested local tools."""
    home = home_dir or Path.home()
    chosen = [a for a in (agents or list(ADAPTERS.keys())) if a in ADAPTERS]
    detected: list[str] = []
    if "antigravity" in chosen and (home / ".gemini" / "antigravity" / "brain").is_dir():
        detected.append("antigravity")
    if "claude_code" in chosen and (home / ".claude" / "projects").is_dir():
        detected.append("claude_code")
    if "codex_cli" in chosen and (home / ".codex" / "sessions").is_dir():
        detected.append("codex_cli")
    if "zcode" in chosen and (home / ".zcode").is_dir():
        detected.append("zcode")

    alias_map = load_local_model_alias_map(home)

    def _gen() -> Iterator[ReactionTurn]:
        for name in detected:
            yield from ADAPTERS[name](home, days, alias_map)

    return detected, _gen()
