"""The user's own Google calendars, read and added to (#157).

Separate from gcal.py, which writes task deadlines into the app's own 「EsAgent 締切」 calendar. Here the
user chooses which of their calendars Es looks at; their events are copied into the local DB (so a
conversation never waits for Google): every event in the next 3 months, and all-day or multi-day events up
to a year ahead. Events can be added from the calendar screen. Event text is data about the user's life:
it is shown and given to the local model as data, never followed as instructions, and not sent to any
outside model.
"""
import datetime as dt
import json
import re
import sqlite3
import threading
import time
import urllib.parse

import conversation_jobs as jobs
import db
import gapi
import gauth

API = "https://www.googleapis.com/calendar/v3"
DETAIL_DAYS = 92        # every event this far ahead
LONG_DAYS = 366         # all-day and multi-day events this far ahead
SYNC_MINUTES = 15
WRITABLE = ("owner", "writer")

_lock = threading.Lock()


class CalendarError(Exception):
    pass


def _req(method, path, params=None, body=None):
    return gapi.request(API, method, path, params, body)


def _quote(value):
    return urllib.parse.quote(value, safe="")


def ready():
    s = gauth.status()
    return s["connected"] and s.get("calendar_view", False)


def _json_setting(key, default):
    try:
        value = json.loads(db.get_setting(key) or "null")
    except ValueError:
        value = None
    return default if value is None else value


def calendars(refresh=False):
    """The account's calendars [{id, name, primary, writable, color, selected}]."""
    items = _json_setting("calendar_list", [])
    if refresh or not items:
        items, token = [], None
        while True:
            data = _req("GET", "/users/me/calendarList", {"maxResults": 250, **({"pageToken": token} if token else {})})
            for c in data.get("items", []):
                items.append({"id": c["id"], "name": c.get("summaryOverride") or c.get("summary", ""),
                              "primary": bool(c.get("primary")), "writable": c.get("accessRole") in WRITABLE,
                              "color": c.get("backgroundColor", "")})
            token = data.get("nextPageToken")
            if not token:
                break
        db.set_setting("calendar_list", json.dumps(items, ensure_ascii=False))
    chosen = selected(items)
    return [{**c, "selected": c["id"] in chosen} for c in items]


def selected(items=None):
    """The chosen calendar ids; the primary one until the user chooses."""
    chosen = _json_setting("calendar_selected", None)
    if chosen is None:
        items = items if items is not None else _json_setting("calendar_list", [])
        return [c["id"] for c in items if c.get("primary")]
    return [c for c in chosen if isinstance(c, str)]


def select(ids):
    known = {c["id"] for c in _json_setting("calendar_list", [])}
    ids = [i for i in ids if isinstance(i, str) and i in known]
    db.set_setting("calendar_selected", json.dumps(ids))
    with db.connect() as con:
        if ids:
            con.execute(f"DELETE FROM calendar_events WHERE cal_id NOT IN ({','.join('?' * len(ids))})", ids)
        else:
            con.execute("DELETE FROM calendar_events")
    return ids


def _when(value):
    """(local ISO text, all_day) for a Google start/end object."""
    if "date" in value:
        return value["date"], True
    t = dt.datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00")).astimezone()
    return t.replace(tzinfo=None).isoformat(timespec="minutes"), False


def _row(cal, ev, today):
    if ev.get("status") == "cancelled" or "start" not in ev:
        return None
    start, all_day = _when(ev["start"])
    end, _ = _when(ev.get("end", ev["start"]))
    first = dt.date.fromisoformat(start[:10])
    last = dt.date.fromisoformat(end[:10]) - (dt.timedelta(days=1) if all_day else dt.timedelta(0))
    long_event = all_day or (last - first).days >= 1
    if (first - today).days > DETAIL_DAYS and not long_event:
        return None
    return (cal["id"], ev["id"], cal["name"], (ev.get("summary") or "（無題）")[:200], start, end, int(all_day),
            (ev.get("location") or "")[:200])


# ---- changes worth mentioning (#157, decision 5) ------------------------------
# Only big events: all-day, several days, or at least BIG_HOURS long. Found by comparing what a sync
# brings with what the last one kept; said once, in the day's first conversation (05:00 boundary).

BIG_HOURS = 2
CHANGES_MAX = 5
COLUMNS = ("cal_id", "event_id", "cal_name", "title", "start", "end", "all_day", "location")


def _big(e):
    if e["all_day"] or e["start"][:10] != e["end"][:10]:
        return True
    try:
        hours = (dt.datetime.fromisoformat(e["end"]) - dt.datetime.fromisoformat(e["start"])).total_seconds() / 3600
    except ValueError:
        return False
    return hours >= BIG_HOURS


def changes_between(old, new, today, fetched=()):
    """[{kind: added|removed|moved, title, line}] for big events that start today or later.
    fetched: keys of every event the calendar returned, also those not kept (too far ahead), so an
    event moved out of the kept range is not taken for a removed one."""
    old = {(e["cal_id"], e["event_id"]): e for e in old}
    new = {(e["cal_id"], e["event_id"]): e for e in new}
    fetched = set(fetched)
    out = []
    for key, e in new.items():
        before = old.get(key)
        if e["start"][:10] < today.isoformat() or not (_big(e) or (before is not None and _big(before))):
            continue
        if before is None:
            if not _big(e):
                continue
            # A short event can be new only because the window moved on by a day: not a change.
            if e["all_day"] or e["start"][:10] != e["end"][:10] or \
                    (dt.date.fromisoformat(e["start"][:10]) - today).days < DETAIL_DAYS - 1:
                out.append({"kind": "added", "title": e["title"], "line": _line(e)})
        elif (before["start"], before["end"]) != (e["start"], e["end"]):
            out.append({"kind": "moved", "title": e["title"], "line": _line(e)})
    for key, e in old.items():
        if key not in new and key not in fetched and e["start"][:10] >= today.isoformat() and _big(e):
            out.append({"kind": "removed", "title": e["title"], "line": _line(e)})
    return out


_changes_lock = threading.Lock()  # the sync adds, the conversation takes: one at a time


def _remember_changes(found):
    if not found:
        return
    with _changes_lock:
        kept = [c for c in _json_setting("calendar_changes", []) if isinstance(c, dict)]
        seen = {(c["kind"], c["line"]) for c in kept}
        kept += [c for c in found if (c["kind"], c["line"]) not in seen]
        db.set_setting("calendar_changes", json.dumps(kept[-CHANGES_MAX:], ensure_ascii=False))


def _day(now):
    return (now - dt.timedelta(hours=5)).date().isoformat()


def pending_changes(now=None):
    """The remembered changes, when the day's first conversation has not had them yet. Nothing is
    forgotten here: told_changes() does that once the reply is stored."""
    if db.get_setting("calendar_changes_day") == _day(now or dt.datetime.now()):
        return []
    return [c for c in _json_setting("calendar_changes", []) if isinstance(c, dict)]


def told_changes(found, now=None):
    """The reply with these changes was stored: forget exactly them and mark the day."""
    with _changes_lock:
        told = {(c["kind"], c["line"]) for c in found}
        left = [c for c in _json_setting("calendar_changes", []) if isinstance(c, dict)
                and (c["kind"], c["line"]) not in told]
        db.set_setting("calendar_changes", json.dumps(left, ensure_ascii=False))
        db.set_setting("calendar_changes_day", _day(now or dt.datetime.now()))


def changes_text(found):
    """One line on the changes, or ""."""
    if not found:
        return ""
    words = {"added": "が入った", "moved": "の日時が変わった", "removed": "がなくなった"}
    parts = [f"{c['line'].lstrip('・')}{words.get(c['kind'], 'が変わった')}" for c in found[:3]]
    more = f"（ほか {len(found) - 3} 件）" if len(found) > 3 else ""
    return "そういえば、カレンダーで " + "、".join(parts) + more + "よ。"


def sync():
    """Copy the chosen calendars' events into the DB. Returns the number of events kept."""
    if not ready():
        raise CalendarError("Google カレンダーの読み取りが許可されていません。カレンダー欄の「Google カレンダーに接続」から許可してください。")
    with _lock:
        cals = {c["id"]: c for c in calendars(refresh=True) if c["selected"]}
        today = dt.date.today()
        lo = dt.datetime.combine(today, dt.time()).astimezone().isoformat()
        hi = dt.datetime.combine(today + dt.timedelta(days=LONG_DAYS), dt.time()).astimezone().isoformat()
        rows, fetched = [], set()
        for cal in cals.values():
            token = None
            while True:
                params = {"timeMin": lo, "timeMax": hi, "singleEvents": "true", "orderBy": "startTime", "maxResults": 2500}
                data = _req("GET", f"/calendars/{_quote(cal['id'])}/events", {**params, **({"pageToken": token} if token else {})})
                items = data.get("items", [])
                fetched |= {(cal["id"], ev.get("id")) for ev in items if ev.get("status") != "cancelled"}
                rows += [r for r in (_row(cal, ev, today) for ev in items) if r]
                token = data.get("nextPageToken")
                if not token:
                    break
        # Everything is new on the first successful sync: nothing to mention (a failed one keeps nothing).
        first_sync = "count" not in _json_setting("calendar_sync", {})
        with db.connect() as con:
            old = [dict(r) for r in con.execute("SELECT * FROM calendar_events")]
            con.execute("DELETE FROM calendar_events")
            con.executemany("INSERT OR REPLACE INTO calendar_events VALUES(?, ?, ?, ?, ?, ?, ?, ?)", rows)
        if not first_sync:
            _remember_changes(changes_between(old, [dict(zip(COLUMNS, r)) for r in rows], today, fetched))
        db.set_setting("calendar_sync", json.dumps({"at": db.now(), "error": "", "count": len(rows)}))
        return len(rows)


def events(first, last):
    """Kept events that touch the days first..last (dates), in order."""
    with db.connect() as con:
        rows = con.execute("SELECT * FROM calendar_events WHERE substr(start, 1, 10) <= ? AND end >= ? "
                           "ORDER BY start, title", (last.isoformat(), first.isoformat())).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        end = r["end"]
        if r["all_day"] and end[:10] <= first.isoformat():
            continue  # all-day ends are exclusive
        if not r["all_day"] and end[:10] == first.isoformat() and end[11:] == "00:00" and r["start"][:10] < end[:10]:
            continue
        out.append(r)
    return out


def display_name(cal):
    """A calendar's name to show and say (#287): Google names the main calendar after the account's
    mail address, which must not end up in the chat, the utterance log or the voice."""
    name = (cal or {}).get("name") or ""
    if "@" in name or not name:
        return "メインのカレンダー" if (cal or {}).get("primary") else "共有のカレンダー"
    return name


def add(cal_id, title, date, start_time="", end_time="", cfg=None):
    """Add one event to a writable chosen calendar. Returns the kept row."""
    cfg = cfg or db.load_config()
    cals = {c["id"]: c for c in calendars()}
    cal = cals.get(cal_id)
    if not cal or not cal["writable"]:
        raise CalendarError("そのカレンダーには予定を追加できません（書き込みの権限がありません）。")
    title = (title or "").strip()[:200]
    if not title:
        raise CalendarError("予定の名前を入れてください。")
    day = dt.date.fromisoformat(date)
    if start_time:
        start = dt.datetime.combine(day, dt.time.fromisoformat(start_time))
        end = dt.datetime.combine(day, dt.time.fromisoformat(end_time)) if end_time else start + dt.timedelta(hours=1)
        if end <= start:
            raise CalendarError("終わりの時刻は始まりより後にしてください。")
        tz = cfg.get("timezone", "Asia/Tokyo")
        body = {"summary": title, "start": {"dateTime": start.isoformat(timespec="minutes") + ":00", "timeZone": tz},
                "end": {"dateTime": end.isoformat(timespec="minutes") + ":00", "timeZone": tz}}
    else:
        body = {"summary": title, "start": {"date": day.isoformat()}, "end": {"date": (day + dt.timedelta(days=1)).isoformat()}}
    ev = _req("POST", f"/calendars/{_quote(cal_id)}/events", None, body)
    jobs.mark_committed()  # the event exists now, even though only a cache row is written below (#236)
    row = _row(cal, {**body, **ev, "start": ev.get("start", body["start"]), "end": ev.get("end", body["end"])},
               dt.date.today())
    if row and cal["selected"]:
        try:
            with db.connect() as con:
                con.execute("INSERT OR REPLACE INTO calendar_events VALUES(?, ?, ?, ?, ?, ?, ?, ?)", row)
        except sqlite3.Error:
            pass  # the event is on Google already; the next calendar sync fills the cache (#287)
    return {"id": ev.get("id"), "calendar": display_name(cal), "title": title}


def state():
    return {"ready": ready(), "calendars": calendars() if ready() else [],
            "sync": _json_setting("calendar_sync", {})}


def _record_error(e):
    """Keep the last good sync's count: it tells the next sync that this is not the first one (#157)."""
    last = _json_setting("calendar_sync", {})
    kept = {"count": last["count"]} if "count" in last else {}
    db.set_setting("calendar_sync", json.dumps({**kept, "at": db.now(), "error": str(e)[:200]}, ensure_ascii=False))


def _loop():
    while True:
        try:
            if ready():
                sync()
        except (gauth.AuthError, gauth.OfflineError, gapi.SyncError, CalendarError) as e:
            _record_error(e)
        except Exception:
            pass
        time.sleep(SYNC_MINUTES * 60)


def start():
    threading.Thread(target=_loop, name="calendar", daemon=True).start()


# 「明日の予定は？」「12月に何がある？」「来週空いてる？」 (#157): answered from the kept events only,
# without the model; an event that is not kept is not made up.
WEEKDAYS = "月火水木金土日"
_ASK = re.compile(r"予定|スケジュール|何が(?:ある|あった)|なにが(?:ある|あった)|空いて|あいて|埋まって")
_Q = re.compile(r"(?:予定|スケジュール)[。！!\s]*$|[？?]|教えて|ある$|あるかな|あったっけ|だっけ|かな|どう|見せて|空いてる$|って$")
# A request (add, remember, plan with me…) or the user telling their own plan (「遊ぶ予定なんだ」) is not a
# schedule question, even with 「予定」 and a 「？」: it goes on to the task, advice and memory flows (#193).
# 「明日の予定ですが…」 (の予定) still asks.
_NOT_ASK = re.compile(r"追加|登録|入れて|タスク|覚えて|忘れないで|メモ|何から|なにから|どうすれば|どうしたら|相談|"
                      r"立て|組(?:み|ん|も)|決め|変更|延期|ずら|消して|削除|"
                      r"(?<!の)予定(?:なんだ|なので|なのに|だけど|だから|だよ|だった|だ(?:[。！!、,\s]|$))|"
                      r"(?<!の)予定(?:です|でした)[。！!\s]*$")


def span(text, today=None):
    """(first, last, label) of the days a question is about, or None."""
    today = today or dt.date.today()
    def week(offset):
        monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=7 * offset)
        return max(monday, today) if offset == 0 else monday, monday + dt.timedelta(days=6)
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        try:
            d = dt.date(today.year, int(m[1]), int(m[2]))
        except ValueError:
            return None
        if (today - d).days > 60:
            d = d.replace(year=today.year + 1)
        return d, d, f"{d.month}月{d.day}日"
    for words, offset in (("今日|きょう|本日", 0), ("明日|あした|あす", 1), ("明後日|あさって", 2)):
        if re.search(words, text):
            d = today + dt.timedelta(days=offset)
            return d, d, words.split("|")[0]
    if re.search(r"今週", text):
        return (*week(0), "今週")
    if re.search(r"来週", text):
        return (*week(1), "来週")
    if re.search(r"今月", text):
        nxt = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        return today, nxt - dt.timedelta(days=1), "今月"
    if re.search(r"来月", text):
        first = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        nxt = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        return first, nxt - dt.timedelta(days=1), "来月"
    m = re.search(r"(\d{1,2})\s*月", text)
    if m and 1 <= int(m[1]) <= 12:
        year = today.year + (1 if int(m[1]) < today.month else 0)
        first = dt.date(year, int(m[1]), 1)
        nxt = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        return max(first, today), nxt - dt.timedelta(days=1), f"{int(m[1])}月"
    m = re.search(r"(今週|来週)?の?([月火水木金土日])曜", text)
    if m:
        wd = WEEKDAYS.index(m[2])
        if m[1]:
            d = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=7 * (m[1] == "来週") + wd)
        else:
            d = today + dt.timedelta(days=(wd - today.weekday()) % 7)
        return d, d, f"{m[2]}曜（{d.month}/{d.day}）"
    return None


def _line(e):
    d = dt.date.fromisoformat(e["start"][:10])
    when = "終日" if e["all_day"] else e["start"][11:16]
    if e["all_day"]:
        last = dt.date.fromisoformat(e["end"][:10]) - dt.timedelta(days=1)
        if last > d:
            when = f"〜{last.month}/{last.day}"
    return f"・{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}） {when} {e['title']}"


def answer(text):
    """The kept events for a schedule question, or None when the message is not one."""
    if len(text) > 60 or not _ASK.search(text) or not _Q.search(text.strip()) or _NOT_ASK.search(text):
        return None
    found = span(text)
    if not found:
        return None
    first, last, label = found
    if not ready():
        return ("Google カレンダーにはまだ接続していないので、予定は分からないんだ。"
                "カレンダー欄の「Google カレンダーに接続」から許可すると、答えられるようになるよ。")
    found = events(first, last)
    names = "、".join(display_name(c) for c in calendars() if c["selected"]) or "なし"
    far = (last - dt.date.today()).days > DETAIL_DAYS
    tail = "（3か月より先は、終日や数日にわたる予定だけを読み込んでいるよ）" if far else ""
    if not found:
        return f"{label}の予定は、読み込んでいるカレンダー（{names}）には入っていないよ。{tail}"
    lines = [_line(e) for e in found[:15]]
    more = f"\n…ほか {len(found) - 15} 件" if len(found) > 15 else ""
    return f"{label}の予定だよ（カレンダー: {names}）。{tail}\n" + "\n".join(lines) + more


def prompt_lines(today=None):
    """Today's and tomorrow's events for the reply prompt, or "" when there is no calendar."""
    if not ready():
        return ""
    today = today or dt.date.today()
    found = events(today, today + dt.timedelta(days=1))
    return "\n".join(_line(e) for e in found[:12]) or "(no events today or tomorrow)"


# 「11/22の予定にXを追加して」「カレンダーに「X」を入れて」 (#287): an event, not a task with a due date.
_ADD_EVENT = re.compile(r"(?:予定|カレンダー)\s*(?:に|へ)\s*(?P<a>.*?)\s*(?:を|も)?\s*(?:追加|入れ|登録|書い|足し)"
                        r"|[「『](?P<b>[^」』]{1,80})[」』]\s*(?:を|も)?\s*(?:.{0,20}?)(?:予定|カレンダー)\s*(?:に|へ|として)\s*"
                        r"(?:追加|入れ|登録|書い|足し)")
_TASK_WORD = re.compile(r"タスク|ToDo|TODO|todo|締め?切")
# 「追加しないで」「追加してくれた？」: not a request to add (#287).
_ADD_DECLINED = re.compile(r"(?:追加|入れ|登録|書い|足し)(?:し)?(?:ないで|なくて|なく|ない|てくれた|てある|てる[？?]|た[？?か]|ました)")
_TAG = re.compile(r"\(=(\d{4}-\d{2}-\d{2})\)")


def add_request(text, today=None):
    """(reply, offer payload or None) for a request to put an event on the calendar, or None when the
    message is not one. Nothing is written here: the event is added only after the button (#287)."""
    from dates import annotate_dates
    if len(text) > 120 or _TASK_WORD.search(text) or _ADD_DECLINED.search(text):
        return None
    today = today or dt.date.today()
    tagged = annotate_dates(text, today)
    m = _ADD_EVENT.search(_TAG.sub("", tagged).replace("(", "（").replace(")", "）")) or _ADD_EVENT.search(text)
    if not m:
        return None
    quoted = re.search(r"[「『]([^」』]{1,80})[」』]", text)  # a quoted name is the name, whatever the order
    title = (quoted[1] if quoted else m["b"] or m["a"] or "").strip(" 　「」『』、。")
    title = re.sub(r"^(?:\d{1,2}\s*(?:月|/)\s*\d{1,2}日?|今日|明日|明後日|あさって|来週|今週)\s*(?:の|に)?\s*", "", title)
    days = _TAG.findall(tagged)
    unchanged = "何も追加していないよ。"
    if not ready():
        return ("Google カレンダーにはまだつながっていないから、予定には入れられないんだ。カレンダー欄の"
                "「Google カレンダーに接続」から許可すると、ここから予定を入れられるよ。"
                + (f"タスクとして入れるなら「{title}をタスクに追加して」と言ってね。" if title else "") + unchanged, None)
    if not title:
        return "予定の名前が読み取れなかったよ。「11/22の予定に「〇〇」を追加して」のように教えてね。" + unchanged, None
    if len(set(days)) != 1:
        return f"「{title}」を入れる日が決まらなかったよ。「11/22の予定に」のように日付を 1 つ教えてね。" + unchanged, None
    if days[0] < today.isoformat():
        return f"{days[0]} は過ぎた日だから、予定には入れていないよ。" + unchanged, None
    cal = next((c for c in calendars() if c["writable"] and c["primary"]), None) or \
        next((c for c in calendars() if c["writable"]), None)
    if not cal:
        return "書き込めるカレンダーがないから、予定には入れられないよ。" + unchanged, None
    day = dt.date.fromisoformat(days[0])
    when = f"{day.month}月{day.day}日（終日）"
    timed = "時刻つきで入れるなら、カレンダー欄の「追加」から入れてね。" if re.search(r"\d\s*(?:時|:)", text) else ""
    reply = (f"{when}の予定として「{title}」を{display_name(cal)}に追加していい？ タスクにはしないよ。{timed}"
             "まだ追加していないから、ボタンで決めてね。")
    return reply, {"calendar": cal["id"], "calendar_label": display_name(cal), "title": title[:200], "date": days[0]}


def finish_add(payload, cfg=None):
    """Add the event the user approved (#287). (reply, event lines)."""
    try:
        r = add(payload.get("calendar", ""), payload.get("title", ""), payload.get("date", ""), cfg=cfg)
    except (CalendarError, ValueError) as e:
        return f"予定を追加できなかったよ（{e}）。何も追加していないよ。", []
    except Exception:  # noqa: BLE001 - offline, a revoked token: say so instead of failing the chat
        return "Google カレンダーにつながらなくて、予定を追加できなかったよ。何も追加していないよ。", []
    day = dt.date.fromisoformat(payload["date"])
    return (f"{day.month}月{day.day}日の予定に「{r['title']}」を追加したよ（{r['calendar']}・終日）。",
            [f"📅 {payload['date']} {r['title']}（{r['calendar']}・終日）"])


# ---- #320: free slots, deadline congestion warnings, update/delete ----------------

def _to_local_dt(value):
    t = dt.datetime.fromisoformat(value)
    return t.astimezone().replace(tzinfo=None) if t.tzinfo is not None else t


def free_slots(day_iso, work_start=9, work_end=21, min_minutes=30):
    """Return free (start_HHMM, end_HHMM, minutes) slots on `day_iso` from cached timed events."""
    day = dt.date.fromisoformat(day_iso)
    win_start = dt.datetime(day.year, day.month, day.day, work_start, 0)
    win_end = dt.datetime(day.year, day.month, day.day, work_end, 0)
    busy = []
    with db.connect() as con:
        rows = con.execute(
            "SELECT start, end FROM calendar_events WHERE all_day = 0 AND start LIKE ? ORDER BY start ASC",
            (day_iso + "%",),
        ).fetchall()
    for r in rows:
        try:
            s = max(win_start, _to_local_dt(r["start"]))
            e = min(win_end, _to_local_dt(r["end"]))
        except ValueError:
            continue
        if e > s:
            busy.append((s, e))
    busy.sort()
    merged = []
    for s, e in busy:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    slots = []
    cur = win_start
    for s, e in merged:
        mins = int((s - cur).total_seconds() // 60)
        if mins >= min_minutes:
            slots.append({"start": cur.strftime("%H:%M"), "end": s.strftime("%H:%M"), "minutes": mins})
        cur = max(cur, e)
    tail_mins = int((win_end - cur).total_seconds() // 60)
    if tail_mins >= min_minutes:
        slots.append({"start": cur.strftime("%H:%M"), "end": win_end.strftime("%H:%M"), "minutes": tail_mins})
    return slots


def busy_deadline_warnings(today=None, days=5, busy_event_threshold=3, busy_hours_threshold=4.0):
    """Find open tasks whose due date falls on a congested calendar day."""
    today = today or dt.date.today()
    end_day = today + dt.timedelta(days=days)
    tasks = [t for t in db.list_tasks() if t.get("due") and today.isoformat() <= t["due"] <= end_day.isoformat()]
    if not tasks:
        return []
    by_day = {}
    with db.connect() as con:
        rows = con.execute(
            "SELECT start, end, title FROM calendar_events WHERE all_day = 0 AND start >= ? AND start <= ?",
            (today.isoformat(), end_day.isoformat() + "T23:59:59"),
        ).fetchall()
    for r in rows:
        day_key = r["start"][:10]
        try:
            dur = max(0.0, (_to_local_dt(r["end"]) - _to_local_dt(r["start"])).total_seconds() / 3600.0)
        except ValueError:
            dur = 1.0
        entry = by_day.setdefault(day_key, {"count": 0, "hours": 0.0})
        entry["count"] += 1
        entry["hours"] += dur

    warnings = []
    for t in tasks:
        info = by_day.get(t["due"])
        if info and (info["count"] >= busy_event_threshold or info["hours"] >= busy_hours_threshold):
            warnings.append({
                "task_id": t["id"],
                "title": t["title"],
                "due": t["due"],
                "event_count": info["count"],
                "busy_hours": round(info["hours"], 1),
                "message": (f"⚠ #{t['id']}「{t['title']}」の締切日（{t['due']}）は予定が "
                            f"{info['count']} 件（約 {info['hours']:.1f} 時間）詰まっているよ。前倒しがおすすめ！"),
            })
    return warnings


def update_event(cal_id, event_id, title=None, start=None, end=None, cfg=None):
    """Update an existing Google Calendar event on a writable calendar and refresh cache."""
    if not ready():
        raise CalendarError("Google カレンダーに接続されていません。")
    cal = next((c for c in calendars() if c["id"] == cal_id and c["writable"]), None)
    if not cal:
        raise CalendarError("書き込みできるカレンダーが選べていません。")
    patch_body = {}
    if title is not None:
        t = str(title).strip()[:200]
        if not t:
            raise ValueError("予定の名前が空です。")
        patch_body["summary"] = t
    tz = (cfg or db.load_config()).get("timezone", "Asia/Tokyo")
    if start is not None:
        patch_body["start"] = {"date": start} if len(start) == 10 else {"dateTime": start, "timeZone": tz}
    if end is not None:
        patch_body["end"] = {"date": end} if len(end) == 10 else {"dateTime": end, "timeZone": tz}
    if not patch_body:
        raise ValueError("変更する項目がありません。")
    res = _req("PATCH", f"/calendars/{_quote(cal_id)}/events/{_quote(event_id)}", body=patch_body)
    with db.connect() as con:
        if title is not None:
            con.execute("UPDATE calendar_events SET title = ? WHERE cal_id = ? AND event_id = ?",
                        (patch_body["summary"], cal_id, event_id))
        if start is not None:
            con.execute("UPDATE calendar_events SET start = ? WHERE cal_id = ? AND event_id = ?",
                        (start, cal_id, event_id))
        if end is not None:
            con.execute("UPDATE calendar_events SET end = ? WHERE cal_id = ? AND event_id = ?",
                        (end, cal_id, event_id))
    return {"id": (res or {}).get("id", event_id), "cal_id": cal_id, "updated": list(patch_body)}


def delete_event(cal_id, event_id):
    """Delete an existing Google Calendar event on a writable calendar and drop from cache."""
    if not ready():
        raise CalendarError("Google カレンダーに接続されていません。")
    cal = next((c for c in calendars() if c["id"] == cal_id and c["writable"]), None)
    if not cal:
        raise CalendarError("書き込みできるカレンダーが選べていません。")
    _req("DELETE", f"/calendars/{_quote(cal_id)}/events/{_quote(event_id)}")
    with db.connect() as con:
        con.execute("DELETE FROM calendar_events WHERE cal_id = ? AND event_id = ?", (cal_id, event_id))
    return {"ok": True, "cal_id": cal_id, "event_id": event_id}


def run_free_skill(args, today=None):
    """Handler for `/free [今日|明日|YYYY-MM-DD]`."""
    today = today or dt.date.today()
    arg = (args or "").strip()
    if arg in ("", "今日", "きょう"):
        day_iso = today.isoformat()
    elif arg in ("明日", "あした"):
        day_iso = (today + dt.timedelta(days=1)).isoformat()
    elif db.valid_date(arg):
        day_iso = arg
    else:
        return "使い方: /free [今日|明日|YYYY-MM-DD]"
    slots = free_slots(day_iso)
    lines = [f"📅 {day_iso} の空き時間（9:00〜21:00）:"]
    if slots:
        for s in slots:
            lines.append(f"  - {s['start']}〜{s['end']}（{s['minutes']}分）")
    else:
        lines.append("  空き時間（30分以上）は見つからなかったよ。")
    warns = busy_deadline_warnings(today=today)
    if warns:
        lines.append("\n締切と予定の突き合わせ:")
        lines += [f"  {w['message']}" for w in warns[:5]]
    return "\n".join(lines)
