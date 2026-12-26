"""「MCP に登録された進行中のタスクは？」 is answered from the DB, by where a task came from (#400).

The model was shown the task list without its source: it answered another project's count, and on
the second ask said it could not read the list. MCP-registered and hand-made tasks are mixed here;
the model must not be asked at all, so it is made to fail."""
import re
from unittest.mock import patch

import db
import llm
from support import Sandbox


def _no_model(*a, **k):
    raise AssertionError("the model was asked")


def _mixed():
    mine = db.add_task("手で入れた買い物")
    doing = db.add_task("MCP で入った実装作業", status="doing", source="mcp", source_ai="claude-code")
    todo = db.add_task("MCP で入った調査", source="mcp", source_ai="claude-code")
    done = db.add_task("MCP で入った完了済みの作業", status="done", source="mcp")
    return mine, doing, todo, done


def test_in_progress_mcp_tasks_are_listed_by_source_and_state():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        _mixed()
        r = sb.chat("Es の MCP に登録された進行中のタスクを教えて")
        assert r.get("fixed") == "mcp_tasks", r
        assert "MCP で入った実装作業" in r["reply"] and "1 件" in r["reply"], r["reply"]
        for other in ("手で入れた買い物", "MCP で入った調査", "完了済み"):
            assert other not in r["reply"], r["reply"]
        assert "見られない" not in r["reply"] and "参照できない" not in r["reply"], r["reply"]
        r = sb.chat("MCP のタスクは？")  # no state: everything not finished
        assert "MCP で入った実装作業" in r["reply"] and "MCP で入った調査" in r["reply"], r["reply"]
        assert "手で入れた買い物" not in r["reply"] and "完了済み" not in r["reply"], r["reply"]
        r = sb.chat("じゃあ完了したのは？")  # the MCP condition carries over
        assert r.get("fixed") == "mcp_tasks" and "MCP で入った完了済みの作業" in r["reply"], r


def test_none_in_progress_shows_the_unfinished_ones_instead_of_a_bare_zero():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        db.add_task("MCP で入った調査", source="mcp")
        r = sb.chat("MCP に登録された進行中のタスクは？")
        assert "進行中（着手済み）のものはない" in r["reply"] and "MCP で入った調査" in r["reply"], r["reply"]


def test_a_project_named_mcp_is_asked_first_and_the_answer_keeps_the_condition():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        db.create_project("MCP連携")
        db.add_task("連携の設計", project="MCP連携")
        _mixed()
        r = sb.chat("MCP の進行中のタスクは？")
        assert "MCP連携" in r["reply"] and "？" in r["reply"], r["reply"]
        assert not re.search(r"\d+ ?件", r["reply"]), r["reply"]  # no count before the target is clear
        r = sb.chat("Es の MCP に登録された方")
        assert "MCP で入った実装作業" in r["reply"] and "連携の設計" not in r["reply"], r["reply"]
        assert "MCP で入った調査" not in r["reply"], r["reply"]  # 進行中 kept from the first question
        sb.chat("MCP のタスクある？")
        r = sb.chat("プロジェクトの方")
        assert "連携の設計" in r["reply"] and "MCP で入った実装作業" not in r["reply"], r["reply"]


def test_a_read_failure_is_said_as_one():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model), \
            patch.object(db, "list_mcp_tasks", side_effect=RuntimeError("disk I/O error")):
        r = sb.chat("MCP に登録されたタスクは？")
        assert "読み出せなかった" in r["reply"] and "disk I/O error" in r["reply"], r["reply"]


def test_requests_about_mcp_are_not_this_question():
    import mcp_tasks_chat
    with Sandbox(copy_real=False):
        for text in ("MCP サーバーを直して", "MCP にタスクを追加して", "MCP って便利だね"):
            assert mcp_tasks_chat.answer(text, []) is None, text
