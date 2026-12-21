"""Tests for surfacing MCP-created tasks in the 連携 (agents) tab."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "esagent"))

import db
import mcp_server
import server


def _with_temp_db(fn):
    with tempfile.TemporaryDirectory() as tmp:
        old_data = db.DATA_DIR
        old_path = db.DB_PATH
        try:
            db.DATA_DIR = tmp
            db.DB_PATH = os.path.join(tmp, "esagent.db")
            db.init()
            fn()
        finally:
            db.DATA_DIR = old_data
            db.DB_PATH = old_path


def test_mcp_add_task_records_source_and_filters_correctly():
    def run():
        # Normal task (not via MCP)
        t_local = db.add_task("ローカル登録タスク")
        assert t_local.get("source") is None

        # Task via MCP
        old_post = mcp_server._post_local
        try:
            mcp_server._post_local = lambda path, payload: {"ok": True}
            t_mcp = mcp_server.call_tool("add_task", {"title": "MCPからのタスク", "source_ai": "claude"})
        finally:
            mcp_server._post_local = old_post

        assert t_mcp.get("source") == "mcp"
        assert t_mcp.get("source_ai") == "claude"

        listed = db.list_mcp_tasks(include_done=False)
        assert [t["id"] for t in listed] == [t_mcp["id"]]

        # Mark done -> hidden by default, shown when include_done=True
        db.update_task(t_mcp["id"], status="done")
        assert db.list_mcp_tasks(include_done=False) == []
        done_listed = db.list_mcp_tasks(include_done=True)
        assert [t["id"] for t in done_listed] == [t_mcp["id"]]

        # Server route registered and returns the same shape
        assert "/api/mcp/tasks" in server.GET[0]
        res = server.GET[0]["/api/mcp/tasks"].handler({"include_done": "1"})
        assert [t["id"] for t in res["tasks"]] == [t_mcp["id"]]

    _with_temp_db(run)


def test_agents_panel_has_mcp_tasks_section():
    root = os.path.dirname(os.path.dirname(__file__))
    with open(os.path.join(root, "esagent", "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    with open(os.path.join(root, "esagent", "static", "agents.js"), encoding="utf-8") as f:
        js = f.read()
    assert 'id="mcp-tasks"' in html
    assert "function renderMcpTasks" in js
    assert "/api/mcp/tasks" in js
