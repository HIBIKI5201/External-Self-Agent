"""Tests for USG-1: provider-agnostic 7-day LLM token & rate-limit cache."""
import datetime as dt
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import conversation_jobs as jobs
import db
import gemini
import llm
import llm_usage
from support import Sandbox


def test_record_multi_provider_and_total_token_completion():
    with Sandbox(copy_real=False):
        t0 = dt.datetime(2026, 12, 20, 1, 0, 0, tzinfo=dt.timezone.utc)
        row_id1 = llm_usage.record(
            provider="gemini_cli",
            model="gemini-2.5-flash",
            stage="chat_fast",
            kind="text",
            usage={"prompt_tokens": 120, "output_tokens": 45, "thought_tokens": 35, "cached_tokens": 20},
            elapsed_ms=640,
            request_id="req_test_0001_abcd",
            now_utc=t0,
        )
        row_id2 = llm_usage.record(
            provider="openai_compat",
            model="gpt-4o-mini",
            stage="router",
            kind="json",
            usage={"promptTokenCount": 300, "candidatesTokenCount": 50, "totalTokenCount": 350},
            elapsed_ms=410,
            request_id="req_test_0001_abcd",
            reset_tz="UTC",
            now_utc=t0,
        )
        assert row_id1 > 0 and row_id2 > 0
        with db.connect() as con:
            rows = con.execute("SELECT * FROM llm_usage_events ORDER BY id").fetchall()
        assert len(rows) == 2
        assert rows[0]["provider"] == "gemini_cli"
        assert rows[0]["prompt_tokens"] == 120
        assert rows[0]["output_tokens"] == 45
        assert rows[0]["thought_tokens"] == 35
        assert rows[0]["cached_tokens"] == 20
        assert rows[0]["total_tokens"] == 200  # 120 + 45 + 35 auto-summed
        assert rows[0]["pt_date"] == "2026-12-19"  # 01:00 UTC in PST (UTC-8) is prev day 17:00
        assert rows[0]["jst_date"] == "2026-12-20"  # 10:00 JST
        assert rows[1]["provider"] == "openai_compat"
        assert rows[1]["pt_date"] == "2026-12-20"  # UTC reset_tz
        assert rows[1]["total_tokens"] == 350


def test_pt_reset_boundary_standard_and_dst():
    # Winter (PST = UTC-8): 07:59 UTC == 23:59 PT (prev day), 08:00 UTC == 00:00 PT (next day)
    before_winter = dt.datetime(2026, 12, 20, 7, 59, 59, tzinfo=dt.timezone.utc)
    at_winter = dt.datetime(2026, 12, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    assert llm_usage.reset_date_for(before_winter, "America/Los_Angeles") == "2026-12-19"
    assert llm_usage.reset_date_for(at_winter, "America/Los_Angeles") == "2026-12-20"
    assert llm_usage.next_reset_seconds(before_winter, "America/Los_Angeles") == 1

    # Summer (PDT = UTC-7): 06:59 UTC == 23:59 PT (prev day), 07:00 UTC == 00:00 PT (next day)
    before_summer = dt.datetime(2026, 7, 15, 6, 59, 59, tzinfo=dt.timezone.utc)
    at_summer = dt.datetime(2026, 7, 15, 7, 0, 0, tzinfo=dt.timezone.utc)
    assert llm_usage.reset_date_for(before_summer, "America/Los_Angeles") == "2026-07-14"
    assert llm_usage.reset_date_for(at_summer, "America/Los_Angeles") == "2026-07-15"
    assert llm_usage.next_reset_seconds(before_summer, "America/Los_Angeles") == 1


def test_purge_old_deletes_rows_older_than_cache_days():
    with Sandbox(copy_real=False):
        now = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=dt.timezone.utc)
        old = now - dt.timedelta(days=8)
        recent = now - dt.timedelta(days=3)
        llm_usage.record("gemini_cli", "gemini-2.5-flash", now_utc=old)
        llm_usage.record("gemini_cli", "gemini-2.5-flash", now_utc=recent)
        deleted = llm_usage.purge_old({"usage_cache_days": 7}, now_utc=now)
        assert deleted == 1
        with db.connect() as con:
            left = con.execute("SELECT COUNT(*) FROM llm_usage_events").fetchone()[0]
        assert left == 1


def test_llm_call_records_ok_and_429_and_is_scratch_table():
    assert "llm_usage_events" in jobs.SCRATCH_TABLES
    assert jobs.durable("INSERT INTO llm_usage_events(created_at, pt_date, jst_date, provider, model) VALUES('a','b','c','d','e')") is False

    with Sandbox(copy_real=False) as sb:
        fake_ok = {
            "message": {"role": "assistant", "content": "こんにちは"},
            "done_reason": "stop",
            "prompt_eval_count": 50,
            "eval_count": 20,
            "thought_tokens": 10,
            "cached_tokens": 5,
            "total_tokens": 80,
            "total_duration": 100_000_000,
        }
        with llm.stage("chat_fast"), patch.object(gemini, "request", return_value=fake_ok):
            out = llm.chat(sb.cfg, [{"role": "user", "content": "やあ"}])
            assert out == "こんにちは"

        with patch.object(gemini, "request", side_effect=gemini.RateLimited("429 RESOURCE_EXHAUSTED")):
            try:
                llm.chat(sb.cfg, [{"role": "user", "content": "テスト"}])
                assert False, "expected LLMRateLimitError"
            except llm.LLMRateLimitError:
                pass

        with db.connect() as con:
            rows = con.execute("SELECT stage, status, total_tokens, error_detail FROM llm_usage_events ORDER BY id").fetchall()
        assert len(rows) == 2
        assert rows[0]["stage"] == "chat_fast" and rows[0]["status"] == "ok" and rows[0]["total_tokens"] == 80
        assert rows[1]["status"] == "rate_limited" and "429" in rows[1]["error_detail"]


if __name__ == "__main__":
    test_record_multi_provider_and_total_token_completion()
    test_pt_reset_boundary_standard_and_dst()
    test_purge_old_deletes_rows_older_than_cache_days()
    test_llm_call_records_ok_and_429_and_is_scratch_table()
    print("test_llm_usage ok")
