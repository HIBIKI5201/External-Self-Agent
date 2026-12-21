"""Tests for SPD-3: bounded read-only ReAct loop and /deep skill."""
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import agent_loop  # noqa: E402
import llm  # noqa: E402
import skills  # noqa: E402
from support import Sandbox  # noqa: E402


def test_eight_readonly_tools_and_write_block():
    assert len(agent_loop.TOOL_SPECS) == 8
    assert len(agent_loop.READ_ONLY_TOOLS) == 8
    blocked = agent_loop.run_readonly_tool("delete_task", {"id": 1})
    assert blocked["ok"] is False and "not allowed" in blocked["error"]


def test_react_loop_two_step_completion():
    calls = iter([
        {
            "content": "",
            "tool_calls": [{"function": {"name": "list_tasks", "arguments": "{}"}}],
        },
        {
            "content": "未完了タスクは1件（ES提出）です。",
            "tool_calls": [],
        },
    ])
    seen = []

    def fake_runner(name, args):
        seen.append(name)
        return {"ok": True, "tasks": [{"id": 1, "title": "ES提出"}]}

    with patch.object(llm, "chat_tools", side_effect=lambda *a, **kw: next(calls)):
        res = agent_loop.run({}, "今日のタスクは？", tool_runner=fake_runner)
    assert res["truncated"] is False
    assert res["reason"] == "completed"
    assert seen == ["list_tasks"]
    assert "ES提出" in res["reply"]


def test_react_loop_max_steps_cap():
    loop_msg = {"content": "", "tool_calls": [{"function": {"name": "daily_brief", "arguments": "{}"}}]}
    with patch.object(llm, "chat_tools", return_value=loop_msg):
        res = agent_loop.run({}, "ずっと調べて", max_steps=3, tool_runner=lambda n, a: {"ok": True})
    assert res["truncated"] is True
    assert res["reason"] == "max_steps"
    assert len(res["steps"]) == 3


def test_react_loop_timeout_cap():
    def slow_call(*a, **kw):
        time.sleep(0.08)
        return {"content": "", "tool_calls": [{"function": {"name": "daily_brief", "arguments": "{}"}}]}

    with patch.object(llm, "chat_tools", side_effect=slow_call):
        res = agent_loop.run({}, "時間制限テスト", max_steps=5, total_timeout=0.06, tool_runner=lambda n, a: {"ok": True})
    assert res["truncated"] is True
    assert res["reason"] == "timeout"


def test_deep_skill_registered_and_dispatches():
    with Sandbox(copy_real=False) as sb:
        loaded = skills.load()
        assert "deep" in loaded and loaded["deep"]["action"] == "deep"
        assert any(c["name"] == "/deep" for c in skills.catalog())
        with patch.object(agent_loop, "run", return_value={"reply": "調査完了: OK", "steps": [], "truncated": False, "reason": "completed", "elapsed_ms": 5}):
            out = skills.run("/deep 明日の予定とタスク", sb.cfg)
        assert out["reply"] == "調査完了: OK"


if __name__ == "__main__":
    test_eight_readonly_tools_and_write_block()
    test_react_loop_two_step_completion()
    test_react_loop_max_steps_cap()
    test_react_loop_timeout_cap()
    test_deep_skill_registered_and_dispatches()
    print("test_agent_loop ok")
