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


def test_summary_analytics_export_and_limits():
    import json
    with Sandbox(copy_real=False) as sb:
        t0 = dt.datetime(2026, 12, 20, 10, 0, 0, tzinfo=dt.timezone.utc)
        llm_usage.record(
            "gemini_cli", "gemini-2.5-flash", stage="chat_fast",
            usage={"prompt_tokens": 100, "output_tokens": 50, "thought_tokens": 20, "cached_tokens": 10},
            elapsed_ms=320, now_utc=t0,
        )
        llm_usage.record(
            "gemini_cli", "gemini-2.5-flash", stage="router",
            status="rate_limited", error_detail="429 RESOURCE_EXHAUSTED",
            elapsed_ms=110, now_utc=t0 - dt.timedelta(seconds=20),
        )
        llm_usage.record(
            "openai_compat", "gpt-4o-mini", stage="deep",
            usage={"prompt_tokens": 400, "output_tokens": 100},
            elapsed_ms=900, now_utc=t0 - dt.timedelta(days=2),
        )

        s_all = llm_usage.summary(sb.cfg, now_utc=t0)
        assert s_all["totals"]["requests"] == 2
        assert s_all["totals"]["rate_limited"] == 1
        assert s_all["totals"]["rpm"] == 2
        assert s_all["totals"]["total_tokens"] == 170
        assert "gemini_cli" in s_all["providers"] and "openai_compat" in s_all["providers"]

        a_7 = llm_usage.analytics(sb.cfg, days=7, now_utc=t0)
        assert len(a_7["daily"]) == 7
        assert sum(d["requests"] for d in a_7["daily"]) == 3
        assert any(r["stage"] == "chat_fast" for r in a_7["by_stage"])
        assert len(a_7["recent"]) == 3

        a_prov = llm_usage.analytics(sb.cfg, days=7, provider="openai_compat", now_utc=t0)
        assert sum(d["requests"] for d in a_prov["daily"]) == 1

        csv_bytes, csv_ct, csv_name = llm_usage.export_rows(days=7, fmt="csv", now_utc=t0)
        assert "text/csv" in csv_ct and csv_name.endswith(".csv")
        assert b"prompt_tokens" in csv_bytes and b"gemini-2.5-flash" in csv_bytes

        json_bytes, json_ct, json_name = llm_usage.export_rows(days=7, fmt="json", provider="gemini_cli", now_utc=t0)
        assert "application/json" in json_ct and json_name.endswith(".json")
        parsed = json.loads(json_bytes.decode("utf-8"))
        assert len(parsed) == 2

        saved = llm_usage.save_limits(sb.cfg, {
            "provider": "gemini_cli", "model": "gemini-2.5-flash",
            "rpd": 500, "rpm": 30, "tpm": 120000, "warn_pct": 75, "usage_cache_days": 14,
        })
        assert saved["limit"]["rpd"] == 500 and saved["usage_cache_days"] == 14
        assert llm_usage.get_rate_limits(sb.cfg)["gemini_cli"]["gemini-2.5-flash"]["rpd"] == 500

        desc = llm_usage.describe(sb.cfg, provider="gemini_cli", now_utc=t0)
        assert "gemini_cli" in desc and "429: 1回" in desc


def test_server_usage_routes():
    import server
    get_exact = server.GET[0]
    post_exact = server.POST[0]
    for path in ("/usage", "/api/usage/llm", "/api/usage/gemini", "/api/usage/llm/export"):
        assert path in get_exact, f"missing GET route {path}"
    assert "/api/usage/llm/limits" in post_exact
    usage_html = os.path.join(os.path.dirname(__file__), "..", "esagent", "static", "usage.html")
    assert os.path.isfile(usage_html)


def test_usage_chat_command():
    import skills
    with Sandbox(copy_real=False) as sb:
        assert "usage" in skills.load()
        assert any(c["name"] == "/usage" for c in skills.catalog())
        llm_usage.record("gemini_cli", "gemini-2.5-flash", stage="chat_fast", usage={"prompt_tokens": 80, "output_tokens": 20})
        res_all = skills.run("/usage", sb.cfg)
        assert "LLM使用量" in res_all["reply"] and "100 tokens" in res_all["reply"]
        res_prov = skills.run("/usage gemini_cli", sb.cfg)
        assert "gemini_cli" in res_prov["reply"]


if __name__ == "__main__":
    test_record_multi_provider_and_total_token_completion()
    test_pt_reset_boundary_standard_and_dst()
    test_purge_old_deletes_rows_older_than_cache_days()
    test_llm_call_records_ok_and_429_and_is_scratch_table()
    test_summary_analytics_export_and_limits()
    test_server_usage_routes()
    test_usage_chat_command()
    print("test_llm_usage ok")
