#!/usr/bin/env python3
"""Minimal self-hosted Real-IQ Model Ranking & Degradation Monitor Server (FastAPI + SQLite).

Privacy by design:
- Strictly rejects ANY extra fields (`extra="forbid"`) or raw session content.
- Never logs or stores client IP addresses, headers, or session text.
- Stores ONLY anonymized integer counts per `(client_id_hash, model)` and `(client_id_hash, day, model)`
  with date-only granularity (`YYYY-MM-DD`).
- Idempotent atomic replace per `client_id_hash` prevents double-counting when users re-sync.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,79}$")
HEX_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ALLOWED_AGENTS = Literal["antigravity", "claude_code", "codex_cli", "zcode", "custom"]

DB_PATH = Path(os.environ.get("ROAST_RANK_DB_PATH", str(Path(__file__).resolve().parent / "roast_rank.db")))
API_KEY = os.environ.get("ROAST_RANK_API_KEY", "").strip()
MAX_SUBMIT_BYTES = 262_144
RATE_WINDOW_SEC = 3600
MAX_SUBMITS_PER_CLIENT_HOUR = 15
MAX_SUBMITS_PER_PEER_HOUR = 40
_EPHEMERAL_SALT = os.urandom(16)
_CLIENT_HITS: dict[str, deque[float]] = defaultdict(deque)
_PEER_HITS: dict[str, deque[float]] = defaultdict(deque)


def _check_rate_limit(bucket_map: dict[str, deque[float]], key: str, limit: int) -> None:
    now = time.monotonic()
    q = bucket_map[key]
    cutoff = now - RATE_WINDOW_SEC
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(status_code=429, detail="Rate limit exceeded; please try again later.")
    q.append(now)


class ModelStatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., min_length=1, max_length=80)
    roast_count: int = Field(..., ge=0, le=10_000_000)
    praise_count: int = Field(..., ge=0, le=10_000_000)
    neutral_turns: int = Field(..., ge=0, le=10_000_000)
    evaluated_turns: int = Field(..., ge=0, le=10_000_000)

    @field_validator("model")
    @classmethod
    def check_model(cls, v: str) -> str:
        if not MODEL_RE.match(v):
            raise ValueError("Invalid model slug; only lowercase model identifiers are allowed.")
        return v

    @model_validator(mode="after")
    def check_totals(self) -> "ModelStatIn":
        if self.roast_count + self.praise_count > self.evaluated_turns:
            raise ValueError("roast_count + praise_count cannot exceed evaluated_turns.")
        return self


class DailyStatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: str = Field(..., min_length=10, max_length=10)
    model: str = Field(..., min_length=1, max_length=80)
    roast_count: int = Field(..., ge=0, le=10_000_000)
    praise_count: int = Field(..., ge=0, le=10_000_000)
    evaluated_turns: int = Field(..., ge=0, le=10_000_000)

    @field_validator("day")
    @classmethod
    def check_day(cls, v: str) -> str:
        if not DAY_RE.match(v):
            raise ValueError("day must be YYYY-MM-DD.")
        return v

    @field_validator("model")
    @classmethod
    def check_model(cls, v: str) -> str:
        if not MODEL_RE.match(v):
            raise ValueError("Invalid model slug.")
        return v

    @model_validator(mode="after")
    def check_totals(self) -> "DailyStatIn":
        if self.roast_count + self.praise_count > self.evaluated_turns:
            raise ValueError("roast_count + praise_count cannot exceed evaluated_turns.")
        return self


class SubmitPayloadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1"]
    client_id_hash: str = Field(..., min_length=16, max_length=32)
    window_days: int = Field(..., ge=0, le=3650)
    submitted_at_day: str = Field(..., min_length=10, max_length=10)
    agent_sources: list[ALLOWED_AGENTS] = Field(default_factory=list, max_length=10)
    models: list[ModelStatIn] = Field(..., max_length=200)
    daily_series: list[DailyStatIn] = Field(default_factory=list, max_length=2000)

    @field_validator("client_id_hash")
    @classmethod
    def check_cid(cls, v: str) -> str:
        if not HEX_ID_RE.match(v):
            raise ValueError("client_id_hash must be 16-32 lowercase hex characters.")
        return v

    @field_validator("submitted_at_day")
    @classmethod
    def check_day(cls, v: str) -> str:
        if not DAY_RE.match(v):
            raise ValueError("submitted_at_day must be YYYY-MM-DD.")
        return v


def init_db(db_path: Path | None = None) -> None:
    target = db_path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                client_id_hash TEXT NOT NULL,
                model TEXT NOT NULL,
                roast_count INTEGER NOT NULL CHECK (roast_count >= 0),
                praise_count INTEGER NOT NULL CHECK (praise_count >= 0),
                neutral_turns INTEGER NOT NULL CHECK (neutral_turns >= 0),
                evaluated_turns INTEGER NOT NULL CHECK (evaluated_turns >= 0),
                window_days INTEGER NOT NULL,
                updated_day TEXT NOT NULL,
                PRIMARY KEY (client_id_hash, model)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_submissions_model ON submissions(model)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_submissions (
                client_id_hash TEXT NOT NULL,
                day TEXT NOT NULL,
                model TEXT NOT NULL,
                roast_count INTEGER NOT NULL CHECK (roast_count >= 0),
                praise_count INTEGER NOT NULL CHECK (praise_count >= 0),
                evaluated_turns INTEGER NOT NULL CHECK (evaluated_turns >= 0),
                PRIMARY KEY (client_id_hash, day, model)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_model_day ON daily_submissions(model, day)")
        conn.commit()
    finally:
        conn.close()


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def verify_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    expected = os.environ.get("ROAST_RANK_API_KEY", API_KEY).strip()
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key.strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")


NON_MODEL_NAMES = frozenset({
    "unknown", "none", "null", "<synthetic>", "synthetic", "default",
    "codex-auto-review", "auto-review", "review-agent", "subagent",
})
MODEL_SHORTHAND_MAP = {
    "dsv4.1f": "deepseek-v4.1-flash",
    "dsv41f": "deepseek-v4.1-flash",
    "dsv4f": "deepseek-v4-flash",
    "dsv4p": "deepseek-v4-pro",
    "ds-v4.1-flash": "deepseek-v4.1-flash",
    "ds-v4-flash": "deepseek-v4-flash",
    "ds-v4-pro": "deepseek-v4-pro",
    "dsr1": "deepseek-r1",
    "dsv3": "deepseek-v3",
    "glm5.3": "glm-5.3",
    "glm5.4": "glm-5.4",
}
_ROUTING_SUFFIX_RE = re.compile(r"-(?:direct|relay|proxy|backup|mirror|official|channel|route|gateway|api)$")
_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|\d{4})$")
_EFFORT_SUFFIX_RE = re.compile(r"-(?:xhigh|high|medium|low|minimal)$")
# Token-bounded light/execution model detector (never matches 'mini' inside 'gemini')
_LIGHT_MODEL_RE = re.compile(
    r"(?:^|[-_./])(?:flash|mini|lite|nano|haiku|turbo|small|fast|7b|8b|14b|27b|32b)(?:$|[-_./])",
    re.I,
)


def classify_model_tier(model: str) -> str:
    return "light" if _LIGHT_MODEL_RE.search(model) else "flagship"


def canonicalize_model(raw: str) -> str | None:
    s = raw.strip().lower()
    if "/" in s:
        s = s.split("/")[-1]
    if not s or s in NON_MODEL_NAMES or "auto-review" in s:
        return None
    while True:
        prev = s
        s = _ROUTING_SUFFIX_RE.sub("", s)
        s = _DATE_SUFFIX_RE.sub("", s)
        s = _EFFORT_SUFFIX_RE.sub("", s)
        s = s.strip("-._:")
        if s == prev or not s:
            break
    s = MODEL_SHORTHAND_MAP.get(s, s)
    if not s or s in NON_MODEL_NAMES or "auto-review" in s or not MODEL_RE.match(s):
        return None
    return s


def compute_iq_score(praise: int, roast: int, evaluated: int) -> dict[str, float]:
    """Balanced praise-weighted & zero-feedback-downweighted Real-IQ score (0-100)."""
    t = max(0, int(evaluated))
    r = max(0, int(roast))
    p = max(0, int(praise))
    f = p + r
    roast_per_100 = 100.0 * r / max(1, t)
    praise_ratio = round(100.0 * p / f, 1) if f > 0 else 50.0

    if f == 0:
        log_u = math.log(1.0 + t / 50.0)
        iq = round(42.0 + 4.0 * log_u / (log_u + 2.0), 1)
        return {
            "iq_score": iq,
            "praise_ratio": praise_ratio,
            "roast_per_100_turns": 0.0,
        }

    eff_p = p * 5.0
    s_ratio = 100.0 * (eff_p + 2.0) / (eff_p + r + 4.0)
    tol = 1.0 + 0.25 * (t / (t + 200.0))
    r_smooth = 100.0 * (r + 1.0) / (t + 25.0)
    s_calm = 100.0 * math.exp(-0.11 * (r_smooth / tol))
    raw = 0.55 * s_ratio + 0.45 * s_calm
    conf = f / (f + 4.0)
    iq = round(45.0 + conf * (raw - 45.0), 1)
    return {
        "iq_score": iq,
        "praise_ratio": praise_ratio,
        "roast_per_100_turns": round(roast_per_100, 2),
    }


def _compute_trends_payload(
    conn: sqlite3.Connection,
    days_window: int,
    top_n: int,
    requested_models: list[str] | None = None,
) -> dict[str, object]:
    cutoff_day: str | None = None
    if days_window > 0:
        cutoff_day = (datetime.now(timezone.utc) - timedelta(days=days_window)).strftime("%Y-%m-%d")

    sql = """
        SELECT day, model,
               SUM(roast_count) AS roast_count,
               SUM(praise_count) AS praise_count,
               SUM(evaluated_turns) AS evaluated_turns
        FROM daily_submissions
    """
    params: list[object] = []
    if cutoff_day:
        sql += " WHERE day >= ?"
        params.append(cutoff_day)
    sql += " GROUP BY day, model ORDER BY day ASC"

    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return {
            "days": [],
            "selected_models": [],
            "all_models": [],
            "series": {},
            "degradation_alerts": [],
        }

    all_days_set: set[str] = set()
    by_model_day: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)
    totals_by_model: dict[str, dict[str, int]] = defaultdict(lambda: {"roast": 0, "praise": 0, "turns": 0, "active_days": 0})

    for r in rows:
        d = str(r["day"])
        m = str(r["model"])
        rc = int(r["roast_count"])
        pc = int(r["praise_count"])
        ev = int(r["evaluated_turns"])
        all_days_set.add(d)
        by_model_day[m][d] = {"roast_count": rc, "praise_count": pc, "evaluated_turns": ev}
        totals_by_model[m]["roast"] += rc
        totals_by_model[m]["praise"] += pc
        totals_by_model[m]["turns"] += ev
        totals_by_model[m]["active_days"] += 1

    sorted_days = sorted(all_days_set)
    # Rank models by roast activity + evaluated turns so interesting models appear first
    all_models = sorted(
        totals_by_model.keys(),
        key=lambda m: (-(totals_by_model[m]["roast"] > 0), -totals_by_model[m]["turns"], m),
    )

    if requested_models:
        selected = [m for m in requested_models if m in by_model_day]
    else:
        selected = all_models[:top_n]

    # Build time series (including 7-day weighted rolling roast rate) for ALL models present
    series: dict[str, list[dict[str, object]]] = {}
    alerts: list[dict[str, object]] = []

    for m in all_models:
        day_map = by_model_day[m]
        pts: list[dict[str, object]] = []
        active_pts: list[tuple[str, int, int]] = []  # (day, roast, turns)

        for idx, d in enumerate(sorted_days):
            cur = day_map.get(d)
            if cur is None:
                continue
            rc = cur["roast_count"]
            pc = cur["praise_count"]
            ev = cur["evaluated_turns"]
            roast_rate = round(100.0 * rc / max(1, ev), 2)

            # 7-calendar-day weighted rolling roast rate (sum(roast) / sum(turns) over [d-6, d])
            d_dt = datetime.strptime(d, "%Y-%m-%d")
            w_start = (d_dt - timedelta(days=6)).strftime("%Y-%m-%d")
            w_r = 0
            w_t = 0
            for prev_d, prev_v in day_map.items():
                if w_start <= prev_d <= d:
                    w_r += prev_v["roast_count"]
                    w_t += prev_v["evaluated_turns"]
            ma7_rate = round(100.0 * w_r / max(1, w_t), 2)

            pts.append({
                "day": d,
                "roast_count": rc,
                "praise_count": pc,
                "evaluated_turns": ev,
                "roast_rate": roast_rate,
                "ma7_roast_rate": ma7_rate,
            })
            active_pts.append((d, rc, ev))

        series[m] = pts

        # Degradation detector: compare recent half vs earlier half (when model has >= 3 active days & >= 30 turns)
        tot = totals_by_model[m]
        if len(active_pts) >= 3 and tot["turns"] >= 30:
            split = max(1, len(active_pts) // 2)
            early = active_pts[:split]
            recent = active_pts[split:]
            e_r, e_t = sum(x[1] for x in early), sum(x[2] for x in early)
            r_r, r_t = sum(x[1] for x in recent), sum(x[2] for x in recent)
            if e_t >= 10 and r_t >= 10:
                base_rate = 100.0 * e_r / e_t
                rec_rate = 100.0 * r_r / r_t
                delta = round(rec_rate - base_rate, 2)
                status = "degrading" if delta >= 2.0 else ("improving" if delta <= -2.0 else "stable")
                alerts.append({
                    "model": m,
                    "baseline_rate": round(base_rate, 2),
                    "recent_rate": round(rec_rate, 2),
                    "delta_pp": delta,
                    "status": status,
                    "recent_turns": r_t,
                    "baseline_turns": e_t,
                })

    alerts.sort(key=lambda x: (-float(x["delta_pp"]), str(x["model"])))
    return {
        "days": sorted_days,
        "selected_models": selected,
        "all_models": all_models,
        "series": series,
        "degradation_alerts": alerts,
    }


def create_app(db_path: Path | None = None) -> FastAPI:
    global DB_PATH
    if db_path is not None:
        DB_PATH = db_path
    init_db(DB_PATH)

    application = FastAPI(
        title="Model Roast-Rank Real-IQ Server",
        version="1.1.0",
        description="Privacy-preserving aggregated leaderboard & degradation monitor of model praise vs. roast counts.",
    )

    @application.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": "1.1.0"}

    @application.post("/api/v1/submit", dependencies=[Depends(verify_api_key)])
    def submit_stats(payload: SubmitPayloadIn, request: Request) -> dict[str, object]:
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > MAX_SUBMIT_BYTES:
            raise HTTPException(status_code=413, detail="Payload too large.")
        # Ephemeral RAM-only peer rate limit (IP is never stored or logged)
        peer_host = request.client.host if request.client else "unknown"
        peer_hash = hashlib.sha256(_EPHEMERAL_SALT + peer_host.encode("utf-8")).hexdigest()[:16]
        _check_rate_limit(_PEER_HITS, peer_hash, MAX_SUBMITS_PER_PEER_HOUR)
        _check_rate_limit(_CLIENT_HITS, payload.client_id_hash, MAX_SUBMITS_PER_CLIENT_HOUR)

        # Canonicalize & merge aliases server-side too (blocks non-models like codex-auto-review from older clients)
        merged_m: dict[str, dict[str, int]] = {}
        for m in payload.models:
            cm = canonicalize_model(m.model)
            if not cm:
                continue
            b = merged_m.setdefault(cm, {"r": 0, "p": 0, "n": 0, "e": 0})
            b["r"] += m.roast_count
            b["p"] += m.praise_count
            b["n"] += m.neutral_turns
            b["e"] += m.evaluated_turns

        merged_d: dict[tuple[str, str], dict[str, int]] = {}
        for d in payload.daily_series:
            cm = canonicalize_model(d.model)
            if not cm:
                continue
            b = merged_d.setdefault((d.day, cm), {"r": 0, "p": 0, "e": 0})
            b["r"] += d.roast_count
            b["p"] += d.praise_count
            b["e"] += d.evaluated_turns

        with get_db() as conn:
            conn.execute("DELETE FROM submissions WHERE client_id_hash = ?", (payload.client_id_hash,))
            for cm, b in merged_m.items():
                conn.execute(
                    """
                    INSERT INTO submissions (
                        client_id_hash, model, roast_count, praise_count,
                        neutral_turns, evaluated_turns, window_days, updated_day
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload.client_id_hash,
                        cm,
                        b["r"],
                        b["p"],
                        b["n"],
                        b["e"],
                        payload.window_days,
                        payload.submitted_at_day,
                    ),
                )
            if payload.daily_series:
                conn.execute("DELETE FROM daily_submissions WHERE client_id_hash = ?", (payload.client_id_hash,))
                for (day_k, cm), b in merged_d.items():
                    conn.execute(
                        """
                        INSERT INTO daily_submissions (
                            client_id_hash, day, model, roast_count, praise_count, evaluated_turns
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            payload.client_id_hash,
                            day_k,
                            cm,
                            b["r"],
                            b["p"],
                            b["e"],
                        ),
                    )
            conn.commit()
        return {
            "accepted": True,
            "models_recorded": len(merged_m),
            "daily_points_recorded": len(merged_d),
            "submitted_at_day": payload.submitted_at_day,
        }

    @application.get("/api/v1/leaderboard")
    def get_leaderboard(
        limit: int = Query(default=50, ge=1, le=200),
        min_turns: int = Query(default=1, ge=1, le=100000),
        days: int = Query(default=0, ge=0, le=3650),
        tier: Literal["all", "flagship", "light"] = Query(default="all"),
    ) -> dict[str, object]:
        with get_db() as conn:
            total_contributors = conn.execute(
                "SELECT COUNT(DISTINCT client_id_hash) FROM submissions"
            ).fetchone()[0]
            all_time_turns = conn.execute(
                "SELECT COALESCE(SUM(evaluated_turns), 0) FROM submissions"
            ).fetchone()[0]

            if days > 0:
                cutoff_day = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
                # Use daily_submissions for v1.1 clients, fallback to submissions for legacy v1.0 clients
                rows = conn.execute(
                    """
                    WITH combined AS (
                        SELECT client_id_hash, model, roast_count, praise_count,
                               MAX(0, evaluated_turns - roast_count - praise_count) AS neutral_turns,
                               evaluated_turns, day AS active_day
                        FROM daily_submissions
                        WHERE day >= ?
                        UNION ALL
                        SELECT s.client_id_hash, s.model, s.roast_count, s.praise_count,
                               s.neutral_turns, s.evaluated_turns, s.updated_day AS active_day
                        FROM submissions s
                        WHERE s.updated_day >= ?
                          AND NOT EXISTS (
                              SELECT 1 FROM daily_submissions d WHERE d.client_id_hash = s.client_id_hash
                          )
                    )
                    SELECT
                        model,
                        SUM(roast_count) AS roast_count,
                        SUM(praise_count) AS praise_count,
                        SUM(neutral_turns) AS neutral_turns,
                        SUM(evaluated_turns) AS evaluated_turns,
                        COUNT(DISTINCT client_id_hash) AS contributors,
                        MAX(active_day) AS last_updated_day
                    FROM combined
                    GROUP BY model
                    HAVING SUM(evaluated_turns) >= ?
                    """,
                    (cutoff_day, cutoff_day, min_turns),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        s.model,
                        SUM(s.roast_count) AS roast_count,
                        SUM(s.praise_count) AS praise_count,
                        SUM(s.neutral_turns) AS neutral_turns,
                        SUM(s.evaluated_turns) AS evaluated_turns,
                        COUNT(DISTINCT s.client_id_hash) AS contributors,
                        COALESCE(
                            (SELECT MAX(d.day) FROM daily_submissions d WHERE d.model = s.model),
                            MAX(s.updated_day)
                        ) AS last_updated_day
                    FROM submissions s
                    GROUP BY s.model
                    HAVING SUM(s.evaluated_turns) >= ?
                    """,
                    (min_turns,),
                ).fetchall()

        items = []
        for r in rows:
            mname = str(r["model"])
            mtier = classify_model_tier(mname)
            if tier != "all" and mtier != tier:
                continue
            praise = int(r["praise_count"])
            roast = int(r["roast_count"])
            evaluated = int(r["evaluated_turns"])
            metrics = compute_iq_score(praise, roast, evaluated)
            items.append({
                "model": mname,
                "tier": mtier,
                "iq_score": metrics["iq_score"],
                "praise_count": praise,
                "roast_count": roast,
                "neutral_turns": int(r["neutral_turns"]),
                "evaluated_turns": evaluated,
                "praise_ratio": metrics["praise_ratio"],
                "roast_per_100_turns": metrics["roast_per_100_turns"],
                "contributors": int(r["contributors"]),
                "last_updated_day": r["last_updated_day"],
            })

        items.sort(key=lambda x: (-x["iq_score"], -x["evaluated_turns"], x["roast_count"], x["model"]))
        return {
            "total_contributors": int(total_contributors or 0),
            "all_time_turns": int(all_time_turns or 0),
            "total_models": len(items),
            "window_days": days,
            "tier": tier,
            "leaderboard": items[:limit],
        }

    @application.get("/api/v1/trends")
    def get_trends(
        days: int = Query(default=30, ge=0, le=3650),
        top: int = Query(default=6, ge=1, le=20),
        models: str | None = Query(default=None),
    ) -> dict[str, object]:
        req_models = [m.strip() for m in models.split(",") if m.strip()] if models else None
        with get_db() as conn:
            return _compute_trends_payload(conn, days_window=days, top_n=top, requested_models=req_models)

    @application.get("/", response_class=HTMLResponse)
    def index_page() -> str:
        return LEADERBOARD_HTML

    return application


LEADERBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>模型真实智力榜 & 降智监控</title>
<style>
  :root {
    --bg: #f5f6f8; --card: #ffffff; --fg: #111827; --muted: #6b7280;
    --border: #e5e7eb; --praise: #16a34a; --roast: #dc2626; --accent: #2563eb;
    --grid: #e5e7eb; --pill: #f3f4f6;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0b0e14; --card: #131822; --fg: #f3f4f6; --muted: #9ca3af;
      --border: #222938; --praise: #22c55e; --roast: #f87171; --accent: #60a5fa;
      --grid: #1e2534; --pill: #1a2130;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--fg); padding: 28px 16px 40px; }
  .wrap { max-width: 960px; margin: 0 auto; }
  .tab { font-variant-numeric: tabular-nums; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 12px; margin-bottom: 18px; }
  h1 { margin: 0; font-size: 1.45rem; letter-spacing: -0.02em; }
  h2 { margin: 0; font-size: 1rem; letter-spacing: -0.01em; }
  .updated { color: var(--muted); font-size: 0.8rem; }
  .install-banner { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; background: var(--card); border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 14px; padding: 13px 18px; margin-bottom: 18px; }
  .install-left { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 0.86rem; font-weight: 600; }
  .install-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .install-cmd { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.76rem; background: var(--pill); border: 1px solid var(--border); padding: 6px 10px; border-radius: 8px; color: var(--fg); max-width: 440px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .btn-primary { cursor: pointer; background: var(--accent); color: #ffffff; border: none; padding: 7px 14px; border-radius: 8px; font-size: 0.8rem; font-weight: 600; text-decoration: none; display: inline-flex; align-items: center; gap: 5px; }
  .btn-copy { cursor: pointer; background: var(--pill); color: var(--fg); border: 1px solid var(--border); padding: 6px 11px; border-radius: 8px; font-size: 0.78rem; font-weight: 600; }
  .stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 18px; }
  @media (max-width: 720px) { .stats { grid-template-columns: 1fr; } }
  .stat { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 14px 18px; }
  .stat-k { font-size: 0.78rem; color: var(--muted); }
  .stat-v { font-size: 1.6rem; font-weight: 700; margin-top: 4px; letter-spacing: -0.02em; }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 18px 20px; margin-bottom: 18px; }
  .panel-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; }
  .seg { display: inline-flex; padding: 3px; border-radius: 9px; background: var(--pill); border: 1px solid var(--border); gap: 2px; }
  .seg button { cursor: pointer; border: none; background: transparent; color: var(--muted); padding: 4px 10px; border-radius: 6px; font-size: 0.78rem; transition: all 140ms ease; }
  .seg button.active { background: var(--card); color: var(--fg); font-weight: 600; box-shadow: 0 1px 2px rgba(0,0,0,0.1); }
  .lb-list { display: flex; flex-direction: column; gap: 6px; }
  .lb-row { display: grid; grid-template-columns: 28px minmax(150px, 1.3fr) minmax(140px, 2fr) 52px 116px 74px; align-items: center; gap: 12px; padding: 9px 10px; border-radius: 10px; cursor: pointer; transition: background 120ms ease; }
  @media (max-width: 720px) { .lb-row { grid-template-columns: 24px 1fr 48px 68px; } .lb-hide-sm { display: none; } }
  .lb-row:hover { background: var(--pill); }
  .lb-rank { font-size: 0.8rem; color: var(--muted); font-weight: 600; text-align: center; }
  .lb-model { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.85rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .lb-track { height: 10px; border-radius: 999px; background: var(--pill); overflow: hidden; }
  .lb-fill { height: 100%; border-radius: 999px; transition: width 320ms ease; }
  .lb-iq { text-align: right; font-weight: 700; font-size: 0.94rem; }
  .lb-meta { text-align: right; font-size: 0.78rem; color: var(--muted); white-space: nowrap; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; padding-top: 10px; border-top: 1px solid var(--border); margin-bottom: 10px; }
  .chip { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); font-size: 0.76rem; cursor: pointer; user-select: none; background: var(--pill); opacity: 0.42; font-family: ui-monospace, SFMono-Regular, monospace; transition: all 140ms ease; }
  .chip.on { opacity: 1; background: var(--card); font-weight: 600; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .chart-box { position: relative; width: 100%; }
  svg { display: block; width: 100%; height: auto; }
  .curve-line { transition: opacity 150ms ease, stroke-width 150ms ease; }
  .curve-area { transition: opacity 150ms ease; }
  .tooltip { position: absolute; pointer-events: none; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 9px 12px; font-size: 0.78rem; box-shadow: 0 10px 28px rgba(0,0,0,0.2); display: none; z-index: 20; min-width: 220px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>模型真实智力榜 &amp; 降智监控</h1>
    <div class="updated tab" id="updated-at"></div>
  </header>

  <section class="install-banner">
    <div class="install-left">
      <span>📦 安装同款 Skill 贡献你的匿名评测数据：</span>
      <a class="btn-primary" href="https://github.com/redmaplewww/model-roast-rank" target="_blank" rel="noopener">GitHub 下载 Skill ↗</a>
    </div>
    <div class="install-actions">
      <code class="install-cmd" id="install-cmd">git clone https://github.com/redmaplewww/model-roast-rank ~/.agents/skills/model-roast-rank &amp;&amp; python ~/.agents/skills/model-roast-rank/scripts/collect_and_score.py setup</code>
      <button class="btn-copy" id="copy-install">复制安装命令</button>
    </div>
  </section>

  <section class="stats">
    <div class="stat">
      <div class="stat-k">数据总量</div>
      <div class="stat-v tab" id="stat-turns">—</div>
    </div>
    <div class="stat">
      <div class="stat-k">采集用户数</div>
      <div class="stat-v tab" id="stat-users">—</div>
    </div>
    <div class="stat">
      <div class="stat-k">降智预警</div>
      <div class="stat-v" id="stat-alert" style="font-size:1.1rem;font-family:monospace;color:var(--roast);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">—</div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2>可视化榜单</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <div class="seg" id="tier-seg">
          <button data-tier="flagship" class="active">旗舰模型</button>
          <button data-tier="light">轻量执行</button>
          <button data-tier="all">全部</button>
        </div>
        <div class="seg" id="lb-days-seg">
          <button data-lbdays="30" class="active">近30天</button>
          <button data-lbdays="14">近14天</button>
          <button data-lbdays="0">全部历史</button>
        </div>
      </div>
    </div>
    <div class="lb-list" id="lb-list">
      <div style="text-align:center;color:var(--muted);padding:24px;font-size:0.85rem;">加载中...</div>
    </div>
  </section>

  <section class="panel" style="margin-bottom:0;">
    <div class="panel-head">
      <h2>降智曲线</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <div class="seg">
          <button data-metric="ma7_roast_rate" class="active">7日滑动%</button>
          <button data-metric="roast_rate">单日%</button>
        </div>
        <div class="seg">
          <button data-days="14">14天</button>
          <button data-days="30" class="active">30天</button>
          <button data-days="90">90天</button>
          <button data-days="0">全部</button>
        </div>
      </div>
    </div>

    <div class="chips" id="model-chips"></div>
    <div class="chart-box">
      <svg id="trend-svg" viewBox="0 0 940 330" preserveAspectRatio="xMidYMid meet"></svg>
      <div class="tooltip" id="tooltip"></div>
    </div>
  </section>
</div>

<script>
const PALETTE = ['#ef4444', '#3b82f6', '#f59e0b', '#10b981', '#a855f7', '#ec4899', '#06b6d4', '#84cc16', '#f97316', '#6366f1'];
let LB_DATA = [];
let LB_TIER = 'flagship';
let LB_DAYS = 30;
let TREND_DATA = null;
let METRIC = 'ma7_roast_rate';
let DAYS = 30;
let SPOTLIGHT = null;
let ACTIVE_MODELS = new Set();

function esc(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function modelColor(m) {
  const idx = (TREND_DATA?.all_models || []).indexOf(m);
  return PALETTE[(idx >= 0 ? idx : 0) % PALETTE.length];
}

function monotoneSpline(pts) {
  const n = pts.length;
  if (!n) return '';
  if (n === 1) return `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  if (n === 2) return `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)} L${pts[1].x.toFixed(1)},${pts[1].y.toFixed(1)}`;
  const dx = [], dy = [], m = [];
  for (let i = 0; i < n - 1; i++) { dx.push(pts[i+1].x - pts[i].x); dy.push(pts[i+1].y - pts[i].y); m.push(dy[i] / (dx[i] || 1)); }
  const t = [m[0]];
  for (let i = 1; i < n - 1; i++) {
    if (m[i-1] * m[i] <= 0) t.push(0);
    else { const w1 = 2*dx[i] + dx[i-1], w2 = dx[i] + 2*dx[i-1]; t.push((w1+w2) / (w1/m[i-1] + w2/m[i])); }
  }
  t.push(m[n-2]);
  let d = `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const s = dx[i] / 3;
    d += ` C${(pts[i].x+s).toFixed(1)},${(pts[i].y+s*t[i]).toFixed(1)} ${(pts[i+1].x-s).toFixed(1)},${(pts[i+1].y-s*t[i+1]).toFixed(1)} ${pts[i+1].x.toFixed(1)},${pts[i+1].y.toFixed(1)}`;
  }
  return d;
}

function renderLeaderboard() {
  const box = document.getElementById('lb-list');
  const rows = LB_DATA.filter(m => m.evaluated_turns >= 10);
  if (!rows.length) {
    box.innerHTML = '<div style="text-align:center;color:var(--muted);padding:24px;">暂无数据</div>';
    return;
  }
  box.innerHTML = rows.slice(0, 18).map((m, i) => {
    const barCol = m.iq_score >= 52 ? 'var(--praise)' : (m.iq_score >= 44 ? 'var(--accent)' : 'var(--roast)');
    return `<div class="lb-row" data-m="${esc(m.model)}">
      <div class="lb-rank tab">${i + 1}</div>
      <div class="lb-model" title="${esc(m.model)}">${esc(m.model)}</div>
      <div class="lb-track lb-hide-sm"><div class="lb-fill" style="width:${Math.min(100, m.iq_score).toFixed(1)}%;background:${barCol}"></div></div>
      <div class="lb-iq tab" style="color:${barCol}">${m.iq_score.toFixed(1)}</div>
      <div class="lb-meta lb-hide-sm tab">
        <span style="color:var(--praise)">${m.praise_count}夸</span> / <span style="color:var(--roast)">${m.roast_count}喷</span> (${m.roast_per_100_turns.toFixed(1)}%)
      </div>
      <div class="lb-meta tab">${m.evaluated_turns} 轮</div>
    </div>`;
  }).join('');

  box.querySelectorAll('.lb-row').forEach(el => el.onclick = () => {
    const m = el.dataset.m;
    if (TREND_DATA?.series?.[m]) {
      ACTIVE_MODELS.add(m);
      SPOTLIGHT = (SPOTLIGHT === m) ? null : m;
      renderChips();
      renderChart();
      document.getElementById('trend-svg').scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  });
}

function loadLeaderboard() {
  fetch(`/api/v1/leaderboard?limit=100&days=${LB_DAYS}&tier=${LB_TIER}`)
    .then(r => r.json())
    .then(d => {
      LB_DATA = d.leaderboard || [];
      document.getElementById('stat-turns').textContent = `${(d.all_time_turns || 0).toLocaleString()} 轮`;
      document.getElementById('stat-users').textContent = `${d.total_contributors || 0} 人`;
      const latest = LB_DATA.map(x => x.last_updated_day).filter(Boolean).sort().pop() || '';
      if (latest) document.getElementById('updated-at').textContent = `更新于 ${latest}`;
      renderLeaderboard();
    });
}

function updateSpotlight() {
  const svg = document.getElementById('trend-svg');
  svg.querySelectorAll('[data-series]').forEach(el => {
    const m = el.getAttribute('data-series');
    const isArea = el.classList.contains('curve-area');
    if (!SPOTLIGHT) {
      el.style.opacity = isArea ? (ACTIVE_MODELS.size <= 3 ? '0.18' : '0.09') : '1';
      if (!isArea && el.tagName === 'path') el.setAttribute('stroke-width', '2.5');
    } else if (m === SPOTLIGHT) {
      el.style.opacity = isArea ? '0.26' : '1';
      if (!isArea && el.tagName === 'path') el.setAttribute('stroke-width', '3.5');
    } else {
      el.style.opacity = isArea ? '0.02' : '0.14';
      if (!isArea && el.tagName === 'path') el.setAttribute('stroke-width', '1.7');
    }
  });
}

function renderChips() {
  const box = document.getElementById('model-chips');
  const models = (TREND_DATA?.all_models || []).slice(0, 12);
  box.innerHTML = models.map(m => {
    const on = ACTIVE_MODELS.has(m);
    return `<span class="chip ${on ? 'on' : ''}" data-model="${esc(m)}"><span class="dot" style="background:${modelColor(m)}"></span>${esc(m)}</span>`;
  }).join('');
  box.querySelectorAll('.chip').forEach(el => {
    const m = el.dataset.model;
    el.onclick = () => { if (ACTIVE_MODELS.has(m)) ACTIVE_MODELS.delete(m); else ACTIVE_MODELS.add(m); renderChips(); renderChart(); };
    el.onmouseenter = () => { if (ACTIVE_MODELS.has(m)) { SPOTLIGHT = m; updateSpotlight(); } };
    el.onmouseleave = () => { SPOTLIGHT = null; updateSpotlight(); };
  });
}

function renderChart() {
  const svg = document.getElementById('trend-svg');
  const tip = document.getElementById('tooltip');
  const days = TREND_DATA?.days || [];
  if (!days.length || !ACTIVE_MODELS.size) {
    svg.innerHTML = `<text x="470" y="165" text-anchor="middle" fill="var(--muted)" font-size="13">${days.length ? '选择模型查看曲线' : '暂无数据'}</text>`;
    return;
  }
  const W = 940, H = 330, L = 48, R = 20, T = 18, B = 36;
  const pw = W - L - R, ph = H - T - B;
  const dayIdx = new Map(days.map((d, i) => [d, i]));
  let maxVal = 6;
  for (const m of ACTIVE_MODELS) {
    for (const pt of (TREND_DATA.series[m] || [])) if (pt[METRIC] > maxVal) maxVal = pt[METRIC];
  }
  maxVal = Math.max(8, Math.ceil((maxVal * 1.15) / 2) * 2);
  const xOf = d => days.length === 1 ? L + pw / 2 : L + (dayIdx.get(d) / (days.length - 1)) * pw;
  const yOf = v => T + ph - (v / maxVal) * ph;

  let defs = '<defs>';
  for (const m of ACTIVE_MODELS) {
    const gid = 'g_' + m.replace(/[^a-z0-9]/gi, '_');
    const col = modelColor(m);
    defs += `<linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${col}" stop-opacity="0.7"/><stop offset="100%" stop-color="${col}" stop-opacity="0"/></linearGradient>`;
  }
  defs += '</defs>';
  const parts = [defs];

  for (let i = 0; i <= 4; i++) {
    const v = (maxVal * i) / 4, y = yOf(v);
    parts.push(`<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" stroke="var(--grid)" stroke-dasharray="${i ? '4 5' : ''}" />`);
    parts.push(`<text x="${L - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="11">${v.toFixed(0)}%</text>`);
  }
  if (maxVal >= 12) {
    const y10 = yOf(10);
    parts.push(`<line x1="${L}" y1="${y10.toFixed(1)}" x2="${W - R}" y2="${y10.toFixed(1)}" stroke="var(--roast)" stroke-opacity="0.35" stroke-dasharray="6 4" />`);
  }
  const step = Math.max(1, Math.ceil(days.length / 8));
  days.forEach((d, i) => {
    if (i % step === 0 || i === days.length - 1)
      parts.push(`<text x="${xOf(d).toFixed(1)}" y="${H - 10}" text-anchor="middle" fill="var(--muted)" font-size="11">${d.slice(5).replace('-', '/')}</text>`);
  });

  const hoverPts = [];
  const baseArea = ACTIVE_MODELS.size <= 3 ? 0.18 : 0.09;
  for (const m of ACTIVE_MODELS) {
    const pts = TREND_DATA.series[m] || [];
    if (!pts.length) continue;
    const col = modelColor(m);
    const gid = 'g_' + m.replace(/[^a-z0-9]/gi, '_');
    const coords = pts.map(p => ({ x: xOf(p.day), y: yOf(p[METRIC]), raw: p }));
    const dAttr = monotoneSpline(coords);
    if (coords.length >= 2) {
      const areaD = `${dAttr} L${coords[coords.length-1].x.toFixed(1)},${(T+ph).toFixed(1)} L${coords[0].x.toFixed(1)},${(T+ph).toFixed(1)} Z`;
      parts.push(`<path class="curve-area" data-series="${esc(m)}" d="${areaD}" fill="url(#${gid})" style="opacity:${baseArea}" />`);
    }
    parts.push(`<path class="curve-line" data-series="${esc(m)}" d="${dAttr}" fill="none" stroke="${col}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" />`);
    coords.forEach((c, idx) => {
      const isEnd = idx === coords.length - 1;
      if (coords.length <= 16 || isEnd)
        parts.push(`<circle class="curve-line" data-series="${esc(m)}" cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="${isEnd ? 4.2 : 2.5}" fill="${isEnd ? col : 'var(--card)'}" stroke="${col}" stroke-width="1.8" />`);
      hoverPts.push({ cx: c.x, cy: c.y, model: m, color: col, ...c.raw });
    });
  }
  parts.push(`<line id="guide" x1="0" y1="${T}" x2="0" y2="${T + ph}" stroke="var(--muted)" stroke-dasharray="3 3" opacity="0" /><g id="adots"></g>`);
  svg.innerHTML = parts.join('');
  if (SPOTLIGHT) updateSpotlight();

  svg.onmousemove = (e) => {
    const rect = svg.getBoundingClientRect();
    const mx = ((e.clientX - rect.left) / rect.width) * W;
    let bestDay = null, bestDist = 1e9;
    for (const d of days) { const dist = Math.abs(xOf(d) - mx); if (dist < bestDist) { bestDist = dist; bestDay = d; } }
    const g = svg.querySelector('#guide'), ad = svg.querySelector('#adots');
    if (!bestDay || bestDist > 48) { tip.style.display = 'none'; if (g) g.setAttribute('opacity', '0'); if (ad) ad.innerHTML = ''; return; }
    const gx = xOf(bestDay);
    if (g) { g.setAttribute('x1', gx); g.setAttribute('x2', gx); g.setAttribute('opacity', '0.6'); }
    const matches = hoverPts.filter(p => p.day === bestDay).sort((a, b) => b[METRIC] - a[METRIC]);
    if (!matches.length) { tip.style.display = 'none'; if (ad) ad.innerHTML = ''; return; }
    if (ad) ad.innerHTML = matches.map(p => `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="5.5" fill="${p.color}" fill-opacity="0.22"/><circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="3.4" fill="${p.color}" stroke="var(--card)" stroke-width="1.5"/>`).join('');
    tip.innerHTML = `<div style="font-weight:700;padding-bottom:4px;margin-bottom:4px;border-bottom:1px solid var(--border)">${bestDay}</div>` + matches.map(p =>
      `<div style="display:flex;justify-content:space-between;gap:12px;margin:2.5px 0;">
        <span style="font-family:monospace"><span class="dot" style="background:${p.color};margin-right:6px;"></span>${esc(p.model)}</span>
        <span class="tab"><b>${p[METRIC].toFixed(1)}%</b> <span style="color:var(--muted)">(${p.roast_count}/${p.evaluated_turns}轮)</span></span>
      </div>`
    ).join('');
    tip.style.display = 'block';
    const pxX = (gx / W) * rect.width;
    tip.style.left = pxX > rect.width * 0.62 ? `${Math.max(8, pxX - 240)}px` : `${Math.min(rect.width - 230, pxX + 14)}px`;
    tip.style.top = '10px';
  };
  svg.onmouseleave = () => {
    tip.style.display = 'none';
    const g = svg.querySelector('#guide'), ad = svg.querySelector('#adots');
    if (g) g.setAttribute('opacity', '0');
    if (ad) ad.innerHTML = '';
  };
}

function loadTrends() {
  fetch(`/api/v1/trends?days=${DAYS}&top=5`)
    .then(r => r.json())
    .then(d => {
      TREND_DATA = d;
      if (!ACTIVE_MODELS.size) (d.selected_models || []).forEach(m => ACTIVE_MODELS.add(m));
      else {
        const valid = new Set(d.all_models || []);
        ACTIVE_MODELS = new Set([...ACTIVE_MODELS].filter(m => valid.has(m)));
        if (!ACTIVE_MODELS.size) (d.selected_models || []).forEach(m => ACTIVE_MODELS.add(m));
      }
      const alerts = d.degradation_alerts || [];
      const bigDeg = alerts.find(a => a.status === 'degrading' && a.recent_turns >= 50) || alerts.find(a => a.status === 'degrading');
      if (bigDeg) {
        document.getElementById('stat-alert').textContent = `${bigDeg.model} (+${bigDeg.delta_pp.toFixed(1)}pp)`;
      } else {
        document.getElementById('stat-alert').textContent = '平稳';
        document.getElementById('stat-alert').style.color = 'var(--praise)';
      }
      renderChips(); renderChart();
    });
}

document.querySelectorAll('#tier-seg button').forEach(btn => btn.onclick = () => {
  document.querySelectorAll('#tier-seg button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active'); LB_TIER = btn.dataset.tier; loadLeaderboard();
});
document.querySelectorAll('#lb-days-seg button').forEach(btn => btn.onclick = () => {
  document.querySelectorAll('#lb-days-seg button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active'); LB_DAYS = parseInt(btn.dataset.lbdays, 10); loadLeaderboard();
});
document.querySelectorAll('[data-metric]').forEach(btn => btn.onclick = () => {
  document.querySelectorAll('[data-metric]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active'); METRIC = btn.dataset.metric; renderChart();
});
document.querySelectorAll('[data-days]').forEach(btn => btn.onclick = () => {
  document.querySelectorAll('[data-days]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active'); DAYS = parseInt(btn.dataset.days, 10); loadTrends();
});
document.getElementById('copy-install').onclick = (e) => {
  const txt = document.getElementById('install-cmd').textContent;
  navigator.clipboard?.writeText(txt).then(() => {
    e.target.textContent = '已复制 ✓';
    setTimeout(() => { e.target.textContent = '复制安装命令'; }, 1800);
  });
};

loadLeaderboard();
loadTrends();
</script>
</body>
</html>
"""

app = create_app()

if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8866"))
    uvicorn.run(app, host=host, port=port, access_log=False)
