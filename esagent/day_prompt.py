"""Es offers the morning plan and the evening review by herself, once a day each (#308).

Only the offer is new: [決める] runs the existing /morning (the evening: /review), [あとで] lets it go
for the day. When to speak is decided by code, at the breaks of the day (Iqbal & Bailey, CHI 2008):

- morning: the first input of the day between 05:00 and 14:00;
- evening: in the hour before the usual end of chatting (#141, profile.usual_bedtime), or, while that
  is not known, the first input between 18:00 and 21:00.

Nothing is offered while the user is away (no input for AWAY_SECONDS, #284), while the focus timer
runs, right after small talk (CHAT_QUIET_SECONDS, #391), while Es is answering, or while another offer waits for its button. The day
(05:00 boundary) and kind are stored, so a restart does not offer again. Three 「あとで」 in a row
turn that kind off (as the admin setting does) and ask once whether to speak again.
"""
import datetime as dt
import json
import logging

import care
import choices
import conversation_state
import db
import events
import pomodoro
import profile

log = logging.getLogger("esagent.day_prompt")

DAY_START_HOUR = 5
AWAY_SECONDS = 120
CHAT_QUIET_SECONDS = 600  # small talk in the last 10 minutes: Es does not break in with an offer (#391)
LATER_LIMIT = 3
MORNING_HOURS = (5, 14)
EVENING_FALLBACK_HOURS = (18, 21)
KINDS = {
    "morning": {"text": "おはよう。今日の 3 つ、一緒に決める？", "accept": "決める", "skill": "/morning",
                "label": "朝の作戦会議"},
    "evening": {"text": "そろそろ今日の振り返り、する？", "accept": "する", "skill": "/review",
                "label": "夜の振り返り"},
}
RESUME_TEXT = "{label}の声かけ、3 回続けて「あとで」だったから止めておいたよ。また声をかけてほしい？"


def day_key(now):
    return (now - dt.timedelta(hours=DAY_START_HOUR)).date().isoformat()


def enabled(cfg, kind):
    return cfg.get(f"day_prompt_{kind}", True) is not False


def in_window(kind, now, bedtime=None):
    """Is `now` inside the hours this kind may be offered? bedtime: (hour, minute) or None."""
    if kind == "morning":
        return MORNING_HOURS[0] <= now.hour < MORNING_HOURS[1]
    if bedtime is None:
        return EVENING_FALLBACK_HOURS[0] <= now.hour < EVENING_FALLBACK_HOURS[1]
    end = now.replace(hour=bedtime[0], minute=bedtime[1], second=0, microsecond=0)
    if bedtime[0] < DAY_START_HOUR and now.hour >= DAY_START_HOUR:
        end += dt.timedelta(days=1)  # a usual end after midnight belongs to this evening
    elif bedtime[0] >= DAY_START_HOUR and now.hour < DAY_START_HOUR:
        end -= dt.timedelta(days=1)
    return end - dt.timedelta(hours=1) <= now < end


def _state(kind):
    try:
        st = json.loads(db.get_setting(f"day_prompt:{kind}") or "{}")
    except ValueError:
        st = {}
    return st if isinstance(st, dict) else {}


def _save(kind, **changes):
    st = {**_state(kind), **changes}
    db.set_setting(f"day_prompt:{kind}", json.dumps(st, ensure_ascii=False))
    return st


def _chatting(now=None):
    """The latest reply was small talk, a little while ago. Replaces the old 雑談モード switch (#391)."""
    last = db.recent_messages(1, roles=("assistant",))
    if not last or last[-1].get("intent") != "chat":
        return False
    try:
        at = dt.datetime.fromisoformat(last[-1]["created_at"])
    except (TypeError, ValueError):
        return False
    return ((now or dt.datetime.now()) - at).total_seconds() < CHAT_QUIET_SECONDS


def quiet_reason(cfg, idle, now=None):
    """Why nothing may be offered now, or None."""
    if idle >= AWAY_SECONDS:
        return "away"
    if pomodoro.state(cfg)["mode"] == "focus":
        return "focus"
    if _chatting(now):
        return "talk"
    if conversation_state.lock.locked():
        return "busy"
    if choices.current():
        return "offer"
    return None


def due(cfg, now=None, idle=None):
    """The kind to offer now, or None."""
    now = now or dt.datetime.now()
    today = day_key(now)
    kinds = [k for k in KINDS if enabled(cfg, k) and _state(k).get("day") != today]
    if not kinds:
        return None
    bedtime = profile.usual_bedtime(now) if "evening" in kinds else None
    kinds = [k for k in kinds if in_window(k, now, bedtime)]
    if not kinds:
        return None
    if quiet_reason(cfg, care.idle_seconds() if idle is None else idle, now):
        return None
    return kinds[0]


def offer(kind, now=None):
    """Say the offer in the chat (a reply the buttons belong to) and on the cat. Returns the offer."""
    k = KINDS[kind]
    with choices.lock:
        if choices.current():
            return None
        _save(kind, day=day_key(now or dt.datetime.now()))
        db.add_message("assistant", k["text"])
        public = choices.publish("day_prompt", {"kind": kind})
    events.push("day_prompt", text=k["text"], offer_id=public["id"], options=public["options"])
    log.info("day prompt offered: %s", kind)
    return public


def tick(cfg, now=None, idle=None):
    kind = due(cfg, now, idle)
    return offer(kind, now) if kind else None


def answer(kind, value, cfg):
    """The reply to a button or a spoken 「うん」/「あとで」. Returns (reply, ask_resume)."""
    k = KINDS[kind]
    if value == "accept":
        _save(kind, later=0)
        mid = db.add_message("user", k["skill"])
        db.set_message_status(mid, "pending")  # answered by the waiting-message loop, like any queued /skill
        return ("じゃあ一緒に決めよう。ちょっと待ってね。" if kind == "morning" else "うん、一緒に振り返ろう。ちょっと待ってね。"), False
    later = int(_state(kind).get("later") or 0) + 1
    _save(kind, later=later)
    if later < LATER_LIMIT:
        return "わかった、今日はもう声をかけないね。", False
    _set_enabled(cfg, kind, False)
    _save(kind, later=0)
    return RESUME_TEXT.format(label=k["label"]), True


def resume(kind, cfg):
    _set_enabled(cfg, kind, True)
    return f"わかった、また{KINDS[kind]['label']}の声をかけるね。"


def _set_enabled(cfg, kind, on):
    key = f"day_prompt_{kind}"
    cfg[key] = bool(on)
    try:
        saved = db.load_config()
        saved[key] = bool(on)
        db.save_config(saved)
    except (OSError, ValueError) as e:  # the running setting still changed
        log.warning("day prompt: could not save %s: %s", key, e)
