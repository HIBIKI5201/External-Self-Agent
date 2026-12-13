"""External Self MCP server tests (tasks, memory, calendar, notify_es, #324; hub_sync and worker mode in test_agent_hub, #355)."""
import datetime as dt
import json
from unittest.mock import patch

import db
import mcp_server
from support import Sandbox


def test_mcp_lists_all_external_self_tools():
    res = mcp_server.handle({"method": "tools/list"})
    names = {t["name"] for t in res["tools"]}
    expected = {
        "list_tasks", "get_task", "add_task", "update_task", "complete_handoff",
        "get_memories", "add_memory", "get_project_context", "get_recent_chat",
        "get_calendar_events", "notify_es",
    }
    assert expected.issubset(names), names


def test_mcp_memory_context_chat_calendar_and_notify():
    with Sandbox(copy_real=False):
        added = mcp_server.call_tool("add_memory", {"text": "夜は23時に寝る"})
        assert added["content"] == "夜は23時に寝る"
        mems = mcp_server.call_tool("get_memories", {"limit": 5})
        assert any(m["content"] == "夜は23時に寝る" for m in mems)

        db.add_message("user", "テスト発言")
        chat = mcp_server.call_tool("get_recent_chat", {"limit": 5})
        assert any(c["content"] == "テスト発言" for c in chat)

        projs = mcp_server.call_tool("get_project_context", {})
        assert isinstance(projs, list)

        today = dt.date.today().isoformat()
        with db.connect() as con:
            con.execute(
                "INSERT INTO calendar_events(cal_id, event_id, cal_name, title, start, end, all_day, location) "
                "VALUES('primary', 'e1', 'メイン', '面談', ?, ?, 0, '')",
                (today + "T15:00:00", today + "T16:00:00"),
            )
        evs = mcp_server.call_tool("get_calendar_events", {"days": 7})
        assert len(evs) == 1 and evs[0]["title"] == "面談"

        # Server offline fallback writes directly to utterance log
        with patch.object(mcp_server, "_post_local", return_value=False):
            n = mcp_server.call_tool("notify_es", {"message": "テスト完了したよ", "source_ai": "codex"})
        assert n["ok"] and not n["delivered_live"] and "[codex] テスト完了したよ" == n["message"]
        es_lines = [m["content"] for m in db.recent_messages(10) if m["role"] == "es"]
        assert "[codex] テスト完了したよ" in es_lines

        # JSON-RPC tools/call wrapper
        rpc = mcp_server.handle({
            "method": "tools/call",
            "params": {"name": "get_memories", "arguments": {"limit": 3}},
        })
        assert not rpc["isError"] and "夜は23時に寝る" in rpc["content"][0]["text"]


def test_mcp_add_task_auto_notifies_es():
    with Sandbox(copy_real=False):
        sent = []
        with patch.object(mcp_server, "_post_local", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            t = mcp_server.call_tool("add_task", {"title": "テスト通知タスク", "source_ai": "codex"})
        assert t["title"] == "テスト通知タスク"
        notify_calls = [p for path, p in sent if path == "/api/es/notify"]
        assert len(notify_calls) == 1
        assert notify_calls[0]["event"] == "task_added"
        assert notify_calls[0]["source_ai"] == "codex"
        assert "[codex] タスク「テスト通知タスク」を登録したよ" == notify_calls[0]["message"]
        assert notify_calls[0]["speak"] is True

        # Offline fallback: task still succeeds and notice goes to utterance log
        with patch.object(mcp_server, "_post_local", return_value=False):
            t2 = mcp_server.call_tool("add_task", {"title": "オフライン通知タスク"})
        assert t2["title"] == "オフライン通知タスク"
        es_lines = [m["content"] for m in db.recent_messages(10) if m["role"] == "es"]
        assert "[MCP] タスク「オフライン通知タスク」を登録したよ" in es_lines

        # Unknown project returns error without firing notification
        sent.clear()
        with patch.object(mcp_server, "_post_local", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            err = mcp_server.call_tool("add_task", {"title": "失敗タスク", "project": "存在しないプロジェクト"})
        assert "error" in err
        assert not [p for path, p in sent if path == "/api/es/notify"]


def test_mcp_notify_es_passes_event_and_speak():
    with Sandbox(copy_real=False):
        sent = []
        with patch.object(mcp_server, "_post_local", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            res = mcp_server.call_tool("notify_es", {
                "message": "調査メモを更新したよ",
                "source_ai": "gemini",
                "event": "info",
                "speak": False,
            })
        assert res["ok"] and res["delivered_live"] and res["event"] == "info" and res["speak"] is False
        assert sent == [("/api/es/notify", {
            "message": "[gemini] 調査メモを更新したよ",
            "source_ai": "gemini",
            "event": "info",
            "speak": False,
        })]
