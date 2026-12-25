"""Daily OS morning briefing and evening review tests (#325)."""
import datetime as dt

import daily_os
import db
from support import Sandbox


def test_morning_brief_aggregates_events_deadlines_stale_and_handoffs():
    with Sandbox(copy_real=False) as sb:
        today = dt.date(2026, 11, 26)
        db.add_task("期限切れタスク", due="2026-11-24")
        t_soon = db.add_task("明日の締切タスク", due="2026-11-27")
        t_stale = db.add_task("放置タスク")
        with db.connect() as con:
            con.execute("UPDATE tasks SET created_at = '2026-10-01T00:00:00', updated_at = '2026-10-01T00:00:00' "
                        "WHERE id = ?", (t_stale["id"],))
            con.execute(
                "INSERT INTO calendar_events(cal_id, event_id, cal_name, title, start, end, all_day, location) "
                "VALUES('primary', 'ev1', 'メイン', '朝会', '2026-11-26T09:30:00', '2026-11-26T10:00:00', 0, '')"
            )
        db.create_handoff(t_soon["id"], sb.cfg["default_folder"])

        brief = daily_os.morning_brief(today=today)
        assert len(brief["events"]) == 1
        assert len(brief["overdue"]) == 1
        assert len(brief["due_soon"]) == 1
        assert len(brief["stale_tasks"]) == 1
        assert len(brief["handoffs"]) == 1
        assert "朝会" in brief["text"] and "期限切れタスク" in brief["text"] and "放置タスク" in brief["text"]


def test_evening_review_and_brief_skill():
    with Sandbox(copy_real=False) as sb:
        today = dt.date.today()
        t = db.add_task("今日終わらせるタスク")
        db.update_task(t["id"], status="done")
        with db.connect() as con:
            con.execute(
                "INSERT INTO focus_log(started_at, ended_at, seconds, task_id, how) VALUES(?, ?, 1800, ?, 'done')",
                (today.isoformat() + "T10:00:00", today.isoformat() + "T10:30:00", t["id"]),
            )
        rev = daily_os.evening_review(today=today)
        assert len(rev["done_today"]) == 1 and rev["focus_minutes"] == 30
        assert "今日終わらせるタスク" in rev["text"] and "30分" in rev["text"]

        s1 = sb.skill("/brief")
        assert "朝のブリーフィング" in s1["reply"]
        s2 = sb.skill("/brief night")
        assert "夜の振り返り" in s2["reply"]


def _age(task_id, created, updated=None):
    with db.connect() as con:
        con.execute("UPDATE tasks SET created_at = ?, updated_at = ? WHERE id = ?",
                    (created + "T09:00:00", (updated or created) + "T09:00:00", task_id))


def test_stale_tasks_are_picked_by_code_with_days_longest_first():
    """#307: only unfinished tasks without a due date, not repeating or read only, idle 14+ days."""
    with Sandbox(copy_real=False):
        today = dt.date(2026, 12, 25)
        old = db.add_task("ずっと前のタスク")
        _age(old["id"], "2026-11-01")
        mid = db.add_task("二週間のタスク")
        _age(mid["id"], "2026-12-11")
        fresh = db.add_task("最近触ったタスク")
        _age(fresh["id"], "2026-10-01", "2026-12-20")  # changed recently
        focused = db.add_task("集中したタスク")
        _age(focused["id"], "2026-10-01")
        due = db.add_task("締切のあるタスク", due="2027-01-10")
        _age(due["id"], "2026-10-01")
        rep = db.add_task("繰り返しのタスク")
        _age(rep["id"], "2026-10-01")
        done = db.add_task("終わったタスク")
        db.update_task(done["id"], status="done")
        _age(done["id"], "2026-10-01")
        extra = db.add_task("もう一つ古いタスク")
        _age(extra["id"], "2026-11-20")
        with db.connect() as con:
            con.execute("UPDATE tasks SET repeat = 'daily 05:00' WHERE id = ?", (rep["id"],))
            con.execute("INSERT INTO focus_log(started_at, ended_at, seconds, task_id, how) "
                        "VALUES('2026-12-22T10:00:00', '2026-12-22T10:25:00', 1500, ?, 'done')", (focused["id"],))
        stale = daily_os.stale_tasks(today)
        assert [(t["title"], t["idle_days"]) for t in stale] == [
            ("ずっと前のタスク", 54), ("もう一つ古いタスク", 35), ("二週間のタスク", 14)], stale
        assert "ずっと前のタスク（54 日そのまま）" in daily_os.morning_brief(today)["text"]
        review = daily_os.evening_review(today)
        assert review["stale_tasks"] == stale and "54 日そのまま" in review["text"]


def test_stale_tasks_tool_for_morning_and_review():
    import skills
    with Sandbox(copy_real=False):
        for name in ("morning", "review"):
            assert "stale_tasks" in skills.allowed_tools(skills.load()[name]), name
        assert "stale_tasks" in skills.READ_TOOLS


def test_a_sync_without_changes_does_not_make_a_task_look_recent():
    """#307: Google sync must not move updated_at when nothing changed, or no task would ever be stale."""
    import gsync
    from support import FakeTasks
    with Sandbox(copy_real=False):
        FakeTasks().install()
        t = db.add_task("同期だけのタスク")
        gsync.sync_once()
        _age(t["id"], "2026-11-01")
        gsync.sync_once()
        gsync.sync_once(full=True)
        assert db.get_task(t["id"])["updated_at"].startswith("2026-11-01"), db.get_task(t["id"])
        assert [x["title"] for x in daily_os.stale_tasks(dt.date(2026, 12, 25))] == ["同期だけのタスク"]
