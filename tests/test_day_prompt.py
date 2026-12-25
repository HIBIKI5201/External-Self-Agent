"""Es offers /morning and /review by herself, once a day each (#308)."""
import datetime as dt
import json
from unittest.mock import patch

import brain
import choices
import conversation_state
import day_prompt
import db
import events
import pomodoro
import profile
from support import Sandbox

MORNING = dt.datetime(2026, 12, 25, 8, 30)


def said(message_id, intent):
    with db.connect() as con:
        con.execute("UPDATE messages SET intent = ? WHERE id = ?", (intent, message_id))


def _last_assistant():
    return [m for m in db.recent_messages(20) if m["role"] == "assistant"][-1]["content"]


def _press(sb, offer, value):
    option = next(o for o in offer["options"] if o["value"] == value)
    return brain.chat(option["label"], sb.cfg, selection={"offer_id": offer["id"], "value": value})


def test_morning_is_offered_once_a_day_with_buttons_and_on_the_cat():
    with Sandbox(copy_real=False) as sb:
        last = events.last_id()
        offer = day_prompt.tick(sb.cfg, now=MORNING, idle=5)
        assert offer and [o["label"] for o in offer["options"]] == ["決める", "あとで"]
        assert _last_assistant() == day_prompt.KINDS["morning"]["text"]
        assert choices.public()["id"] == offer["id"]
        [ev] = [e for e in events.since(last) if e["kind"] == "day_prompt"]
        assert ev["offer_id"] == offer["id"] and ev["options"] == offer["options"]
        choices.invalidate()
        assert day_prompt.tick(sb.cfg, now=MORNING + dt.timedelta(hours=1), idle=5) is None  # once a day
        assert day_prompt.due(sb.cfg, now=MORNING + dt.timedelta(days=1), idle=5) == "morning"  # next day again


def test_nothing_is_offered_when_away_focused_talking_busy_or_asked_or_out_of_hours():
    with Sandbox(copy_real=False) as sb:
        assert day_prompt.due(sb.cfg, now=MORNING, idle=day_prompt.AWAY_SECONDS) is None
        assert day_prompt.due(sb.cfg, now=MORNING.replace(hour=15), idle=5) is None
        assert day_prompt.due(sb.cfg, now=MORNING.replace(hour=4), idle=5) is None
        said(db.add_message("assistant", "いいね、猫かわいいよね。"), "chat")  # small talk just now (#391)
        assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None
        assert day_prompt._chatting(dt.datetime.now() + dt.timedelta(seconds=day_prompt.CHAT_QUIET_SECONDS + 1)) is False
        said(db.add_message("assistant", "追加したよ。"), "add")
        assert day_prompt._chatting() is False
        with patch.object(pomodoro, "state", lambda cfg: {"mode": "focus"}):
            assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None
        with conversation_state.lock:
            assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None
        db.add_message("assistant", "集中を始める？")
        choices.publish("focus", {"task_id": 1, "title": "x"})
        assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None
        choices.invalidate()
        sb.cfg["day_prompt_morning"] = False
        assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None
        assert day_prompt.due(sb.cfg, now=MORNING, idle=5) is None


def test_evening_follows_the_usual_end_or_falls_back_to_18_to_21():
    assert day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 18, 5))
    assert not day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 21, 5))
    late = (0, 30)  # usually stops at 00:30
    assert day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 23, 45), late)
    assert day_prompt.in_window("evening", dt.datetime(2026, 12, 26, 0, 10), late)
    assert not day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 22, 0), late)
    assert day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 22, 30), (23, 0))
    assert not day_prompt.in_window("evening", dt.datetime(2026, 12, 25, 23, 0), (23, 0))
    with Sandbox(copy_real=False) as sb, patch.object(profile, "usual_bedtime", lambda now=None: (23, 0)):
        assert day_prompt.due(sb.cfg, now=dt.datetime(2026, 12, 25, 22, 30), idle=5) == "evening"
        assert day_prompt.due(sb.cfg, now=dt.datetime(2026, 12, 25, 19, 0), idle=5) is None


def test_accept_queues_the_skill_and_later_lets_it_go_for_the_day():
    with Sandbox(copy_real=False) as sb:
        offer = day_prompt.tick(sb.cfg, now=MORNING, idle=5)
        r = _press(sb, offer, "accept")
        assert "一緒に決めよう" in r["reply"], r
        assert [m["content"] for m in db.pending_messages()] == ["/morning"]  # run by the waiting-message loop
        with patch.object(day_prompt, "day_key", lambda now: "2026-12-26"):
            offer = day_prompt.tick(sb.cfg, now=MORNING, idle=5)
        r = brain.chat("あとで", sb.cfg)  # typed or spoken 「あとで」 answers the offer
        assert r["reply"] == "わかった、今日はもう声をかけないね。", r
        assert [m["content"] for m in db.pending_messages()] == ["/morning"]
        assert choices.current() is None


def test_three_laters_in_a_row_turn_it_off_and_ask_once():
    with Sandbox(copy_real=False) as sb, patch.object(day_prompt.db, "save_config", lambda cfg: None):
        for i in range(3):
            with patch.object(day_prompt, "day_key", lambda now, i=i: f"2026-12-{10 + i}"):
                offer = day_prompt.tick(sb.cfg, now=MORNING, idle=5)
            r = _press(sb, offer, "cancel")
        assert "3 回続けて" in r["reply"] and sb.cfg["day_prompt_morning"] is False, r
        resume = choices.public()
        assert [o["label"] for o in resume["options"]] == ["また声をかけて", "止めたままでいい"]
        assert day_prompt.due(sb.cfg, now=MORNING + dt.timedelta(days=5), idle=5) is None  # off
        r = _press(sb, resume, "accept")
        assert sb.cfg["day_prompt_morning"] is True and "また朝の作戦会議" in r["reply"], r
        assert json.loads(db.get_setting("day_prompt:morning"))["later"] == 0
