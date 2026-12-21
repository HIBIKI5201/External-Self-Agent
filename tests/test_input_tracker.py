"""Unit tests for count-only keyboard/mouse tracker and level XP bonus integration."""
import datetime as dt

import activity
import conversation_jobs
import input_tracker
import server
from support import Sandbox


def test_bonus_seconds_formula_and_daily_cap():
    assert input_tracker.bonus_seconds(0, 0) == 0
    assert input_tracker.bonus_seconds(1000, 0) == 300   # 5 min
    assert input_tracker.bonus_seconds(0, 500) == 120    # 2 min
    # Daily cap prevents games/spam from inflating level
    assert input_tracker.bonus_seconds(100000, 50000) == input_tracker.MAX_DAILY_BONUS_SEC


def test_input_daily_is_scratch_table_and_accumulates():
    assert "input_daily" in conversation_jobs.SCRATCH_TABLES
    with Sandbox(copy_real=False):
        day = dt.date(2026, 12, 22)
        input_tracker.add_delta(day.isoformat(), keys=1000, clicks=500, mouse_px=3780, active_sec=60)
        input_tracker.add_delta(day.isoformat(), keys=1000, clicks=0, mouse_px=3780, active_sec=30)

        st = input_tracker.stats(days=7, today=day)
        assert st["today"]["keys"] == 2000
        assert st["today"]["clicks"] == 500
        assert st["today"]["mouse_px"] == 7560
        assert st["today"]["mouse_m"] == 2.0
        assert st["today"]["active_sec"] == 90
        assert st["today"]["bonus_seconds"] == 720  # 600 + 120
        assert len(st["days"]) == 7

        # Integrates cleanly into activity.stats()
        act = activity.stats(today=day)
        assert act["focus_seconds"] == 0
        assert act["input_bonus_seconds"] == 720
        assert act["seconds"] == 720
        assert act["today"] == 720
        assert act["level"] == 1


def test_server_input_stats_route_registered():
    assert "/api/input/stats" in server.GET[0]
