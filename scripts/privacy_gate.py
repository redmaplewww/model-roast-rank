"""Strict privacy firewall for model-roast-rank.

Guarantees that ONLY aggregated integer counters and normalized model names
can ever leave the local machine. Any raw session content, prompt text, file
paths, UUIDs, emails, URLs, or unexpected fields cause immediate hard rejection.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.1"
SUPPORTED_SCHEMA_VERSIONS = frozenset({"1.0", "1.1"})
ALLOWED_AGENTS = frozenset({"antigravity", "claude_code", "codex_cli", "zcode", "custom"})
REQUIRED_TOP_KEYS = frozenset({
    "schema_version",
    "client_id_hash",
    "window_days",
    "submitted_at_day",
    "agent_sources",
    "models",
})
ALLOWED_TOP_KEYS = REQUIRED_TOP_KEYS | {"daily_series"}
ALLOWED_MODEL_KEYS = frozenset({
    "model",
    "roast_count",
    "praise_count",
    "neutral_turns",
    "evaluated_turns",
})
ALLOWED_DAILY_KEYS = frozenset({
    "day",
    "model",
    "roast_count",
    "praise_count",
    "evaluated_turns",
})

MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,79}$")
HEX_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Safety net: reject anything resembling PII or paths even inside model names
FORBIDDEN_PATTERNS = (
    re.compile(r"[a-zA-Z]:\\"),            # Windows drive path
    re.compile(r"/(?:Users|home|var|etc|tmp)/", re.I),
    re.compile(r"https?://", re.I),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),  # Email
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),  # IPv4
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),  # UUID
)


class PrivacyViolationError(ValueError):
    """Raised when an outbound payload fails strict anonymization rules."""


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


def normalize_model_name(raw: str | None, alias_map: dict[str, str] | None = None) -> str | None:
    """Normalize a raw/custom model identifier into its real upstream canonical slug, or None if invalid/non-model."""
    if not raw or not isinstance(raw, str):
        return None
    raw_stripped = raw.strip()
    if not raw_stripped:
        return None
    # Check PII / path / URL / UUID patterns BEFORE any character replacement
    for pat in FORBIDDEN_PATTERNS:
        if pat.search(raw_stripped):
            return None

    s = raw_stripped.lower()
    if alias_map:
        mapped = alias_map.get(s)
        if not mapped and "/" in s:
            mapped = alias_map.get(s.split("/")[-1])
        if mapped:
            s = mapped.strip().lower()

    if s in NON_MODEL_NAMES or "auto-review" in s:
        return None
    # Strip common provider prefixes like "aispot-gpt/gpt-6.3-astra" -> "gpt-6.3-astra"
    if "/" in s:
        parts = [p for p in s.split("/") if p]
        if len(parts) >= 2:
            s = parts[-1]
    # Replace spaces or unsupported chars with hyphen
    s = re.sub(r"[^a-z0-9._:-]+", "-", s).strip("-._:")
    if not s or len(s) > 80:
        return None

    # Iteratively strip custom routing/channel/snapshot-date/effort suffixes
    while True:
        prev = s
        s = _ROUTING_SUFFIX_RE.sub("", s)
        s = _DATE_SUFFIX_RE.sub("", s)
        s = _EFFORT_SUFFIX_RE.sub("", s)
        s = s.strip("-._:")
        if s == prev or not s:
            break

    s = MODEL_SHORTHAND_MAP.get(s, s)
    if not s or len(s) > 80 or s in NON_MODEL_NAMES or "auto-review" in s:
        return None
    for pat in FORBIDDEN_PATTERNS:
        if pat.search(s):
            return None
    if not MODEL_RE.match(s):
        return None
    return s


def get_or_create_anon_client_id(config_dir: Path | None = None) -> str:
    """Return a stable, non-identifying local anonymous contributor hash.

    Derived ONLY from a locally generated cryptographic random secret — never
    from hostname, username, MAC address, or session IDs.
    """
    base = config_dir or (Path.home() / ".config" / "model-roast-rank")
    base.mkdir(parents=True, exist_ok=True)
    salt_file = base / "anon_salt"
    if salt_file.is_file():
        salt = salt_file.read_text(encoding="utf-8").strip()
    else:
        salt = secrets.token_hex(32)
        try:
            salt_file.write_text(salt + "\n", encoding="utf-8")
            try:
                os.chmod(salt_file, 0o600)
            except OSError:
                pass
        except OSError:
            pass
    digest = hashlib.sha256(f"model-roast-rank-v1:{salt}".encode("utf-8")).hexdigest()
    return digest[:20]


def scrub_local_preview_snippet(text: str, max_chars: int = 160) -> str:
    """Redacts likely PII/secrets even for LOCAL-ONLY ambiguity review cache."""
    s = re.sub(r"```[\s\S]*?```", " [code] ", text)
    s = re.sub(r"`[^`]{1,200}`", " [code] ", s)
    s = re.sub(r"https?://\S+", "[url]", s)
    s = re.sub(r"[A-Za-z]:\\[^\s\"'<>]+", "[path]", s)
    s = re.sub(r"/(?:Users|home|var|etc|opt|mnt)/[^\s\"'<>]+", "[path]", s)
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", s)
    s = re.sub(r"\b(?:sk-|ghp_|AIza|xoxb-)[A-Za-z0-9_\-]{8,}\b", "[secret]", s)
    s = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[ip]", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        s = s[: max_chars - 1] + "…"
    return s


def build_sanitized_payload(
    model_counts: dict[str, dict[str, int]],
    agent_sources: list[str],
    window_days: int,
    client_id_hash: str,
    daily_counts: dict[tuple[str, str], dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Construct and strictly validate the outbound anonymized statistics payload."""
    clean_agents = sorted({a for a in agent_sources if a in ALLOWED_AGENTS})
    merged_models: dict[str, dict[str, int]] = {}
    for raw_model, stats in model_counts.items():
        norm = normalize_model_name(raw_model)
        if not norm:
            continue
        b = merged_models.setdefault(
            norm, {"roast_count": 0, "praise_count": 0, "neutral_turns": 0, "evaluated_turns": 0}
        )
        roast = int(stats.get("roast_count", 0))
        praise = int(stats.get("praise_count", 0))
        evaluated = int(stats.get("evaluated_turns", 0))
        neutral = int(stats.get("neutral_turns", max(0, evaluated - roast - praise)))
        b["roast_count"] += roast
        b["praise_count"] += praise
        b["neutral_turns"] += neutral
        b["evaluated_turns"] += evaluated

    models_list: list[dict[str, Any]] = []
    for norm, b in sorted(merged_models.items()):
        roast = b["roast_count"]
        praise = b["praise_count"]
        evaluated = b["evaluated_turns"]
        neutral = b["neutral_turns"]
        if evaluated <= 0 and roast == 0 and praise == 0:
            continue
        if evaluated < roast + praise:
            evaluated = roast + praise
            neutral = 0
        models_list.append({
            "model": norm,
            "roast_count": roast,
            "praise_count": praise,
            "neutral_turns": neutral,
            "evaluated_turns": evaluated,
        })

    daily_list: list[dict[str, Any]] = []
    if daily_counts:
        merged_daily: dict[tuple[str, str], dict[str, int]] = {}
        for (day, raw_model), dstats in daily_counts.items():
            if not isinstance(day, str) or not DAY_RE.match(day):
                continue
            norm = normalize_model_name(raw_model)
            if not norm:
                continue
            b = merged_daily.setdefault((day, norm), {"roast_count": 0, "praise_count": 0, "evaluated_turns": 0})
            b["roast_count"] += int(dstats.get("roast_count", 0))
            b["praise_count"] += int(dstats.get("praise_count", 0))
            b["evaluated_turns"] += int(dstats.get("evaluated_turns", 0))
        # Keep most recent 2000 (day, model) buckets sorted chronologically
        for (day, norm), b in sorted(merged_daily.items())[-2000:]:
            r = b["roast_count"]
            p = b["praise_count"]
            ev = max(b["evaluated_turns"], r + p)
            if ev <= 0:
                continue
            daily_list.append({
                "day": day,
                "model": norm,
                "roast_count": r,
                "praise_count": p,
                "evaluated_turns": ev,
            })

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "client_id_hash": client_id_hash,
        "window_days": int(window_days),
        "submitted_at_day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "agent_sources": clean_agents,
        "models": models_list,
        "daily_series": daily_list,
    }
    validate_outbound_payload(payload)
    return payload


def validate_outbound_payload(payload: Any) -> None:
    """Hard-enforce zero raw session data in outbound payload.

    Raises PrivacyViolationError on ANY violation.
    """
    if not isinstance(payload, dict):
        raise PrivacyViolationError("Payload must be a JSON object.")

    extra_top = set(payload.keys()) - ALLOWED_TOP_KEYS
    missing_top = REQUIRED_TOP_KEYS - set(payload.keys())
    if extra_top:
        raise PrivacyViolationError(f"Disallowed top-level keys: {sorted(extra_top)}")
    if missing_top:
        raise PrivacyViolationError(f"Missing top-level keys: {sorted(missing_top)}")

    if payload["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS:
        raise PrivacyViolationError(f"Unsupported schema_version: {payload['schema_version']!r}")

    cid = payload["client_id_hash"]
    if not isinstance(cid, str) or not HEX_ID_RE.match(cid):
        raise PrivacyViolationError("client_id_hash must be a 16-32 char lowercase hex digest.")

    wdays = payload["window_days"]
    if not isinstance(wdays, int) or isinstance(wdays, bool) or wdays < 0 or wdays > 3650:
        raise PrivacyViolationError("window_days must be an integer in [0, 3650].")

    day = payload["submitted_at_day"]
    if not isinstance(day, str) or not DAY_RE.match(day):
        raise PrivacyViolationError("submitted_at_day must be YYYY-MM-DD (date granularity only).")

    agents = payload["agent_sources"]
    if not isinstance(agents, list) or any(not isinstance(a, str) or a not in ALLOWED_AGENTS for a in agents):
        raise PrivacyViolationError("agent_sources contains disallowed entries.")

    models = payload["models"]
    if not isinstance(models, list) or len(models) > 200:
        raise PrivacyViolationError("models must be a list of at most 200 items.")

    seen_models: set[str] = set()
    for idx, item in enumerate(models):
        if not isinstance(item, dict):
            raise PrivacyViolationError(f"models[{idx}] must be an object.")
        extra_m = set(item.keys()) - ALLOWED_MODEL_KEYS
        missing_m = ALLOWED_MODEL_KEYS - set(item.keys())
        if extra_m:
            raise PrivacyViolationError(f"models[{idx}] has disallowed keys: {sorted(extra_m)}")
        if missing_m:
            raise PrivacyViolationError(f"models[{idx}] missing keys: {sorted(missing_m)}")

        mname = item["model"]
        if not isinstance(mname, str) or not MODEL_RE.match(mname):
            raise PrivacyViolationError(f"models[{idx}].model failed allowlist regex: {mname!r}")
        for pat in FORBIDDEN_PATTERNS:
            if pat.search(mname):
                raise PrivacyViolationError(f"models[{idx}].model matched forbidden PII/path pattern.")
        if mname in seen_models:
            raise PrivacyViolationError(f"Duplicate model entry: {mname}")
        seen_models.add(mname)

        for k in ("roast_count", "praise_count", "neutral_turns", "evaluated_turns"):
            v = item[k]
            if not isinstance(v, int) or isinstance(v, bool) or v < 0 or v > 10_000_000:
                raise PrivacyViolationError(f"models[{idx}].{k} must be a non-negative integer.")
        if item["roast_count"] + item["praise_count"] > item["evaluated_turns"]:
            raise PrivacyViolationError(
                f"models[{idx}] invariant violated: roast + praise > evaluated_turns."
            )

    if "daily_series" in payload:
        daily = payload["daily_series"]
        if not isinstance(daily, list) or len(daily) > 2000:
            raise PrivacyViolationError("daily_series must be a list of at most 2000 items.")
        seen_dm: set[tuple[str, str]] = set()
        for idx, ditem in enumerate(daily):
            if not isinstance(ditem, dict):
                raise PrivacyViolationError(f"daily_series[{idx}] must be an object.")
            extra_d = set(ditem.keys()) - ALLOWED_DAILY_KEYS
            missing_d = ALLOWED_DAILY_KEYS - set(ditem.keys())
            if extra_d:
                raise PrivacyViolationError(f"daily_series[{idx}] has disallowed keys: {sorted(extra_d)}")
            if missing_d:
                raise PrivacyViolationError(f"daily_series[{idx}] missing keys: {sorted(missing_d)}")
            dday = ditem["day"]
            if not isinstance(dday, str) or not DAY_RE.match(dday):
                raise PrivacyViolationError(f"daily_series[{idx}].day must be YYYY-MM-DD.")
            dm = ditem["model"]
            if not isinstance(dm, str) or not MODEL_RE.match(dm):
                raise PrivacyViolationError(f"daily_series[{idx}].model failed allowlist regex: {dm!r}")
            for pat in FORBIDDEN_PATTERNS:
                if pat.search(dm):
                    raise PrivacyViolationError(f"daily_series[{idx}].model matched forbidden pattern.")
            key = (dday, dm)
            if key in seen_dm:
                raise PrivacyViolationError(f"Duplicate daily_series entry: {key}")
            seen_dm.add(key)
            for k in ("roast_count", "praise_count", "evaluated_turns"):
                v = ditem[k]
                if not isinstance(v, int) or isinstance(v, bool) or v < 0 or v > 10_000_000:
                    raise PrivacyViolationError(f"daily_series[{idx}].{k} must be a non-negative integer.")
            if ditem["roast_count"] + ditem["praise_count"] > ditem["evaluated_turns"]:
                raise PrivacyViolationError(f"daily_series[{idx}] invariant violated: roast + praise > evaluated_turns.")
