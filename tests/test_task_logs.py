"""The dated progress log of a task, apart from its memo."""
import ai_hub
import datetime as dt

import brain
import conversation_jobs
import db
import mcp_server
import server
import task_apply
from support import Sandbox


def test_progress_goes_to_the_log_and_leaves_the_memo_alone():
    assert "task_logs" in conversation_jobs.DURABLE_TABLES
    with Sandbox(copy_real=False):
        t = db.add_task("卒論", notes="テーマ: 猫の睡眠\n提出先: 教務課")
        db.add_task_log(t["id"], "2章まで書いた")
        after = db.update_task(t["id"], notes_append="構成は3章に決めた")
        assert after["notes"] == t["notes"]  # the details stay as they were
        assert after["rev"] == t["rev"]  # nothing new for Google ToDo
        assert after["updated_at"] == t["updated_at"]  # Google sync compares it: a log must not win a conflict
        assert after["last_log"] == "構成は3章に決めた" and after["last_log_at"]
        logs = db.list_task_logs(t["id"])
        assert [l["body"] for l in logs] == ["2章まで書いた", "構成は3章に決めた"]
        assert logs[0]["created_at"][:10] == db.now()[:10]
        assert [l["body"] for l in db.list_task_logs(t["id"], limit=1)] == ["構成は3章に決めた"]


def test_log_entries_can_be_edited_and_deleted():
    with Sandbox(copy_real=False):
        t = db.add_task("卒論")
        entry = db.add_task_log(t["id"], "2章まで")
        assert db.update_task_log(entry["id"], "3章まで")["body"] == "3章まで"
        assert db.delete_task_log(entry["id"]) and not db.list_task_logs(t["id"])
        assert db.get_task(t["id"])["last_log"] is None
        assert db.add_task_log(9999, "なし") is None
        try:
            db.add_task_log(t["id"], "  ")
            raise AssertionError("an empty entry was saved")
        except ValueError:
            pass


def test_server_routes_for_the_log():
    with Sandbox(copy_real=False):
        t = db.add_task("卒論")
        route, args = server.find(server.POST, f"/api/tasks/{t['id']}/logs")
        entry = route.handler({"body": "資料を集めた"}, *args)
        route, args = server.find(server.GET, f"/api/tasks/{t['id']}/logs")
        assert [l["body"] for l in route.handler({}, *args)["logs"]] == ["資料を集めた"]
        route, args = server.find(server.POST, f"/api/task-logs/{entry['id']}/delete")
        assert route.handler({}, *args) == {"ok": True}
        assert db.list_task_logs(t["id"]) == []


def test_note_command_and_handoffs_write_to_the_log():
    with Sandbox(copy_real=False) as sb:
        t = db.add_task("卒論", notes="詳細")
        assert "経過メモ" in sb.skill(f"/note {t['id']} 先生に相談した")["reply"]
        task = db.get_task(t["id"])
        assert task["notes"] == "詳細" and task["last_log"] == "先生に相談した"
        assert "先生に相談した" in brain._task_line(task, notes=True)
        packet = ai_hub.render_packet(1, task, [])
        assert "## 経過メモ" in packet and "先生に相談した" in packet
        got = mcp_server.call_tool("get_task", {"task_id": t["id"]})
        assert got["logs"][-1]["body"] == "先生に相談した"


def test_the_same_progress_is_not_logged_twice_from_chat():
    with Sandbox(copy_real=False):
        t = db.add_task("卒論")
        db.add_task_log(t["id"], "構成は3章")
        task = db.get_task(t["id"])
        said = "卒論のメモに構成は3章と書いて"
        assert "notes_append" not in task_apply._intended_update(task, None, None, None, "構成は3章", said)
        assert task_apply._intended_update(task, None, None, None, "4章も足す", "卒論のメモに4章も足すと書いて") \
            == {"notes_append": "4章も足す"}


def test_a_deleted_entry_id_is_not_reused_and_the_router_sees_the_latest():
    with Sandbox(copy_real=False):
        t = db.add_task("卒論")
        first = db.add_task_log(t["id"], "下書き")
        db.delete_task_log(first["id"])
        second = db.add_task_log(t["id"], "清書")
        assert second["id"] != first["id"] and second["body"] == "清書"
        assert "清書" in brain._task_line(db.get_task(t["id"]))  # the router's list (notes=False) too
        assert "清書" in brain._router_prompt(dt.date(2026, 12, 25))


def test_progress_that_matches_the_end_of_the_memo_is_still_logged():
    with Sandbox(copy_real=False):
        t = db.add_task("卒論", notes="構成は3章")
        db.add_task_log(t["id"], "構成は4章に変更")
        said = "卒論の経過に構成は3章と書いて"
        assert task_apply._intended_update(db.get_task(t["id"]), None, None, None, "構成は3章", said) \
            == {"notes_append": "構成は3章"}
