"""Regression tests for /api/usage/llm list query params and instant bare wake-word reply."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "esagent"))

import brain  # noqa: E402
import server  # noqa: E402
from providers.base import resolve_tier  # noqa: E402


class TestVoiceWakeAndUsageAPI(unittest.TestCase):
    def test_usage_llm_handles_parse_qs_lists(self):
        fake_summary = {"total_requests": 1}
        fake_analytics = {"days": 7}
        with (
            mock.patch.object(server.llm_usage, "summary", return_value=fake_summary) as m_sum,
            mock.patch.object(server.llm_usage, "analytics", return_value=fake_analytics) as m_ana,
        ):
            res = server._usage_llm({"days": ["7"], "provider": ["gemini_cli"]})
        self.assertEqual(res, {"summary": fake_summary, "analytics": fake_analytics})
        m_sum.assert_called_once_with(server.CFG, provider="gemini_cli")
        m_ana.assert_called_once_with(server.CFG, days=7, provider="gemini_cli")

    def test_usage_llm_export_handles_parse_qs_lists(self):
        with mock.patch.object(
            server.llm_usage,
            "export_rows",
            return_value=(b"ok", "text/csv; charset=utf-8", "usage.csv"),
        ) as m_exp:
            raw = server._usage_llm_export(
                {"days": ["14"], "provider": ["gemini_cli"], "format": ["csv"]}
            )
        self.assertEqual(raw.code, 200)
        self.assertEqual(raw.body, b"ok")
        m_exp.assert_called_once_with(days=14, fmt="csv", provider="gemini_cli")

    def test_fixed_wake_matches_bare_wake_words(self):
        self.assertIn("wake", [name for name, _ in brain.FIXED_REPLIES])
        for utterance in ("えす。", "Es", "ねえエス", "おいえす！", "イーエス", "えす"):
            turn = brain.Turn(utterance, {}, 1, [], utterance, "voice")
            hit = brain._fixed_wake(turn)
            self.assertIsNotNone(hit, f"expected wake hit for {utterance!r}")
            self.assertEqual(hit.intent, "chat")
            self.assertTrue(hit.reply)

    def test_fixed_wake_skips_actual_requests(self):
        for utterance in ("えす、今日の予定は？", "えす タスク追加して", "エス、雑談しよう"):
            turn = brain.Turn(utterance, {}, 1, [], utterance, "voice")
            hit = brain._fixed_wake(turn)
            self.assertIsNone(hit, f"should not match bare wake for {utterance!r}")

    def test_resolve_tier_fast_model_and_timeout(self):
        cfg = {
            "llm": {
                "provider": "gemini_cli",
                "tiers": {
                    "fast": {"model": "gemini-2.5-flash", "timeout_seconds": 30},
                    "deep": {"model": "gemini-2.5-pro", "timeout_seconds": 90},
                },
                "providers": {
                    "gemini_cli": {"command": "gemini", "model": "auto", "timeout_seconds": 90}
                },
            }
        }
        self.assertEqual(resolve_tier(cfg, "fast"), ("gemini_cli", "gemini-2.5-flash", 30))
        self.assertEqual(resolve_tier(cfg, "deep"), ("gemini_cli", "gemini-2.5-pro", 90))


if __name__ == "__main__":
    unittest.main()
