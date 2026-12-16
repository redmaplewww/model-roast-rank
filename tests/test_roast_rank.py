"""Comprehensive tests for model-roast-rank client, privacy firewall, and FastAPI server."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT / "server"))

import adapters  # noqa: E402
import app as server_app  # noqa: E402
import collect_and_score as cli  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from privacy_gate import (  # noqa: E402
    PrivacyViolationError,
    build_sanitized_payload,
    normalize_model_name,
    scrub_local_preview_snippet,
    validate_outbound_payload,
)
from sentiment_rules import classify_turn  # noqa: E402


class TestSentimentRules(unittest.TestCase):
    def test_roast_and_praise_bilingual(self) -> None:
        self.assertEqual(classify_turn("你又改坏了，完全不对！").label, "roast")
        self.assertEqual(classify_turn("这也太蠢了，胡说八道").label, "roast")
        self.assertEqual(classify_turn("你是sb吗，这个完全不合格").label, "roast")
        self.assertEqual(classify_turn("cnm，给我预览和打开").label, "roast")
        self.assertEqual(classify_turn("你哪个脑子能想出来配图就给一张的").label, "roast")
        self.assertEqual(classify_turn("You broke everything, completely wrong!").label, "roast")
        self.assertEqual(classify_turn("牛逼，一次过，太丝滑了！").label, "praise")
        self.assertEqual(classify_turn("Awesome, worked on the first try!").label, "praise")
        self.assertEqual(classify_turn("帮我把第 12 行改成异步函数").label, "neutral")
        # Ensure pinyin profanity regex does NOT false-match English words or uppercase scientific acronyms
        self.assertEqual(classify_turn("请排查 usb 驱动连接问题").label, "neutral")
        self.assertEqual(classify_turn("拟合四元合金的 TMD 参数").label, "neutral")
        self.assertEqual(classify_turn("执行吧").label, "neutral")
        self.assertEqual(classify_turn("改一下，确保旋转放大操作流畅丝滑").label, "neutral")
        self.assertEqual(classify_turn("之前的PPT感太强了，改一下").label, "neutral")
        self.assertEqual(classify_turn("侧边栏登录不稳定，给个持久化方案").label, "neutral")

    def test_code_fence_and_stacktrace_stripped(self) -> None:
        text = "请看下这个报错：\n```python\nraise ValueError('stupid garbage idiot')\n```\n帮我修一下"
        self.assertEqual(classify_turn(text).label, "neutral")

    def test_negation_and_sarcasm(self) -> None:
        self.assertEqual(classify_turn("不太好用，根本不行").label, "roast")
        self.assertEqual(classify_turn("真棒，又报错了").label, "ambiguous")
        self.assertEqual(classify_turn("无语，你认真的吗").label, "ambiguous")

    def test_system_boilerplate_ignored(self) -> None:
        self.assertEqual(classify_turn("<SYSTEM_MESSAGE>stupid error</SYSTEM_MESSAGE>").reason, "boilerplate")


class TestPrivacyGate(unittest.TestCase):
    def test_rejects_extra_fields_and_raw_text(self) -> None:
        valid = build_sanitized_payload(
            model_counts={"aispot-gpt/gpt-6.3-astra": {"roast_count": 1, "praise_count": 3, "evaluated_turns": 10}},
            agent_sources=["antigravity", "codex_cli"],
            window_days=30,
            client_id_hash="a1b2c3d4e5f60718",
        )
        validate_outbound_payload(valid)
        self.assertEqual(valid["models"][0]["model"], "gpt-6.3-astra")

        bad_extra = dict(valid)
        bad_extra["raw_messages"] = ["secret prompt"]
        with self.assertRaises(PrivacyViolationError):
            validate_outbound_payload(bad_extra)

        bad_model = json.loads(json.dumps(valid))
        bad_model["models"][0]["model"] = "C:\\Users\\alice\\secret.py"
        with self.assertRaises(PrivacyViolationError):
            validate_outbound_payload(bad_model)

        bad_ts = dict(valid)
        bad_ts["submitted_at_day"] = "2026-12-16T17:00:00Z"
        with self.assertRaises(PrivacyViolationError):
            validate_outbound_payload(bad_ts)

        bad_math = json.loads(json.dumps(valid))
        bad_math["models"][0]["roast_count"] = 20
        with self.assertRaises(PrivacyViolationError):
            validate_outbound_payload(bad_math)

    def test_model_normalization_blocks_pii(self) -> None:
        self.assertIsNone(normalize_model_name("<synthetic>"))
        self.assertIsNone(normalize_model_name("codex-auto-review"))
        self.assertIsNone(normalize_model_name("alice@example.com"))
        self.assertIsNone(normalize_model_name("https://evil.test/x"))
        self.assertEqual(normalize_model_name("provider/Claude-Opus-5-5-medium"), "claude-opus-5-5")
        self.assertEqual(normalize_model_name("deepseek-v4.1-flash-1214-direct"), "deepseek-v4.1-flash")
        self.assertEqual(normalize_model_name("dsv4.1f-direct"), "deepseek-v4.1-flash")
        self.assertEqual(normalize_model_name("gemini-4-neon-high"), "gemini-4-neon")

    def test_local_snippet_scrubber(self) -> None:
        raw = r"看下 C:\Users\alice\repo\a.py 里 sk-1234567890abcdef 和 alice@corp.com 的代码 ```print('hi')```"
        scrubbed = scrub_local_preview_snippet(raw)
        self.assertNotIn("alice", scrubbed)
        self.assertNotIn("sk-1234567890abcdef", scrubbed)
        self.assertIn("[path]", scrubbed)
        self.assertIn("[secret]", scrubbed)
        self.assertIn("[email]", scrubbed)


class TestAdaptersAndHybridFlow(unittest.TestCase):
    def _seed_fake_home(self, home: Path) -> None:
        # 1. Antigravity transcript
        ag_log = home / ".gemini" / "antigravity" / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_log.parent.mkdir(parents=True, exist_ok=True)
        ag_lines = [
            {"type": "USER_INPUT", "content": "这破 bug 真垃圾，帮我看看"},  # First turn: NO prior model -> MUST NOT attribute
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            {"type": "USER_INPUT", "content": "牛逼，一次过！"},  # praise -> gemini-4-neon-high
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            {"type": "USER_INPUT", "content": "真棒，又报错了"},  # ambiguous -> gemini-4-neon-high
        ]
        ag_log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ag_lines), encoding="utf-8")

        # 2. Claude Code transcript
        cc_log = home / ".claude" / "projects" / "proj-a" / "sess-1.jsonl"
        cc_log.parent.mkdir(parents=True, exist_ok=True)
        cc_lines = [
            {"type": "user", "message": {"role": "user", "content": "hello"}},
            {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5"}},
            {"type": "user", "message": {"role": "user", "content": "完全不对，你又改坏了"}},
        ]
        cc_log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in cc_lines), encoding="utf-8")

        # 3. Codex CLI session + forked replay with duplicate payload.id (must NOT double-count!)
        cx_log = home / ".codex" / "sessions" / "2026" / "12" / "s1.jsonl"
        cx_log.parent.mkdir(parents=True, exist_ok=True)
        cx_lines = [
            {"type": "turn_context", "payload": {"model": "aispot-gpt/gpt-6.3-astra"}},
            {"type": "response_item", "payload": {"type": "message", "id": "msg_u1", "role": "user", "content": [{"type": "input_text", "text": "fix it"}]}},
            {"type": "response_item", "payload": {"type": "message", "id": "msg_a1", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}},
            {"type": "response_item", "payload": {"type": "message", "id": "msg_u2", "role": "user", "content": [{"type": "input_text", "text": "Awesome, nailed it!"}]}},
        ]
        cx_log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in cx_lines), encoding="utf-8")
        cx_fork = home / ".codex" / "sessions" / "2026" / "12" / "s2_fork.jsonl"
        cx_fork.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in cx_lines), encoding="utf-8")

        # 4. ZCode SQLite
        zdb = home / ".zcode" / "cli" / "db" / "db.sqlite"
        zdb.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(zdb))
        conn.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, sequence INTEGER, data TEXT)")
        conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, sequence INTEGER, data TEXT)")
        now_ms = 2_000_000_000_000
        conn.execute("INSERT INTO message VALUES ('m1','s1',?,1,?)", (now_ms, json.dumps({"role": "assistant", "modelId": "deepseek-v4"})))
        conn.execute("INSERT INTO message VALUES ('m2','s1',?,2,?)", (now_ms + 1000, json.dumps({"role": "user"})))
        conn.execute("INSERT INTO part VALUES ('p1','m2','s1',?,1,?)", (now_ms + 1000, json.dumps({"type": "text", "text": "太蠢了，瞎改一通"})))
        conn.commit()
        conn.close()

    def test_full_scan_review_and_server_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            cfg = root / "cfg"
            self._seed_fake_home(home)

            rc = cli.main([
                "scan", "--days", "0", "--home-dir", str(home),
                "--cache-dir", str(cache), "--config-dir", str(cfg),
            ])
            self.assertEqual(rc, 0)

            payload_path = cache / "payload.json"
            review_path = cache / "pending_review.json"
            self.assertTrue(payload_path.is_file())
            self.assertTrue(review_path.is_file())

            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            by_m = {m["model"]: m for m in payload["models"]}
            # First Antigravity turn was NOT attributed! Effort suffix `-high` canonicalized to `gemini-4-neon`.
            self.assertEqual(by_m["gemini-4-neon"]["praise_count"], 1)
            self.assertEqual(by_m["gemini-4-neon"]["roast_count"], 0)
            self.assertEqual(by_m["gemini-4-neon"]["evaluated_turns"], 2)
            self.assertEqual(by_m["claude-opus-5-5"]["roast_count"], 1)
            self.assertEqual(by_m["gpt-6.3-astra"]["praise_count"], 1)
            self.assertEqual(by_m["deepseek-v4"]["roast_count"], 1)

            # Hybrid review marks the sarcasm item #1 ("真棒，又报错了") as roast
            rc_rev = cli.main([
                "apply-review", "--cache-dir", str(cache),
                "--decisions-json", '{"1":"roast"}',
            ])
            self.assertEqual(rc_rev, 0)
            self.assertFalse(review_path.exists())

            updated = json.loads(payload_path.read_text(encoding="utf-8"))
            by_m2 = {m["model"]: m for m in updated["models"]}
            self.assertEqual(by_m2["gemini-4-neon"]["roast_count"], 1)
            self.assertEqual(by_m2["gemini-4-neon"]["praise_count"], 1)

            # Dry-run succeeds
            self.assertEqual(cli.main(["submit", "--dry-run", "--cache-dir", str(cache)]), 0)

            # Server integration test (with API key + strict extra="forbid" + idempotent upsert)
            old_key = os.environ.get("ROAST_RANK_API_KEY")
            os.environ["ROAST_RANK_API_KEY"] = "test-secret-key"
            try:
                app_inst = server_app.create_app(db_path=root / "test.db")
                client = TestClient(app_inst)

                # Unauthorized rejected
                r_unauth = client.post("/api/v1/submit", json=updated)
                self.assertEqual(r_unauth.status_code, 401)

                # Extra raw_session field rejected with 422 even with valid key
                poisoned = dict(updated)
                poisoned["raw_session"] = "SHOULD_NEVER_BE_ACCEPTED"
                r_bad = client.post("/api/v1/submit", json=poisoned, headers={"X-API-Key": "test-secret-key"})
                self.assertEqual(r_bad.status_code, 422)

                # Valid submit succeeds
                r_ok = client.post("/api/v1/submit", json=updated, headers={"X-API-Key": "test-secret-key"})
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["models_recorded"], 4)

                # Re-submitting same client_id_hash is idempotent (no double-counting!)
                r_ok2 = client.post("/api/v1/submit", json=updated, headers={"X-API-Key": "test-secret-key"})
                self.assertEqual(r_ok2.status_code, 200)

                lb = client.get("/api/v1/leaderboard").json()
                self.assertEqual(lb["total_contributors"], 1)
                lb_by_m = {m["model"]: m for m in lb["leaderboard"]}
                self.assertEqual(lb_by_m["gpt-6.3-astra"]["praise_count"], 1)
                self.assertEqual(lb_by_m["deepseek-v4"]["roast_count"], 1)
                # gpt-6.3-astra (1 praise, 0 roast) should outrank deepseek-v4 (0 praise, 1 roast)
                self.assertGreater(lb_by_m["gpt-6.3-astra"]["iq_score"], lb_by_m["deepseek-v4"]["iq_score"])

                # Tier classification & 30d window API
                self.assertEqual(server_app.classify_model_tier("gemini-4-carbon"), "flagship")
                self.assertEqual(server_app.classify_model_tier("gemini-4-neon"), "flagship")
                self.assertEqual(server_app.classify_model_tier("claude-opus-5-5"), "flagship")
                self.assertEqual(server_app.classify_model_tier("deepseek-v4.1-flash"), "light")
                self.assertEqual(server_app.classify_model_tier("gpt-5-mini"), "light")

                lb_f = client.get("/api/v1/leaderboard?days=30&tier=flagship").json()
                self.assertTrue(all(x["tier"] == "flagship" for x in lb_f["leaderboard"]))

                # HTML leaderboard + trends API render cleanly
                r_html = client.get("/")
                self.assertEqual(r_html.status_code, 200)
                self.assertIn("降智监控", r_html.text)
                self.assertIn("/api/v1/trends", r_html.text)

                tr = client.get("/api/v1/trends?days=0").json()
                self.assertGreaterEqual(len(tr["days"]), 1)
                self.assertIn("gemini-4-neon", tr["series"])
                self.assertEqual(tr["series"]["gemini-4-neon"][0]["roast_count"], 1)
                self.assertEqual(tr["series"]["gemini-4-neon"][0]["praise_count"], 1)
            finally:
                if old_key is None:
                    os.environ.pop("ROAST_RANK_API_KEY", None)
                else:
                    os.environ["ROAST_RANK_API_KEY"] = old_key


if __name__ == "__main__":
    unittest.main()
