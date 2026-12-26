"""「MCP に登録された進行中のタスクは？」 is answered from the DB, by where a task came from (#400).

The model was shown the task list without its source: it answered another project's count, and on
the second ask said it could not read the list. MCP-registered and hand-made tasks are mixed here;
the model must not be asked at all, so it is made to fail."""
import re
from unittest.mock import patch

import db
import llm
import mcp_tasks_chat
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


def test_the_chosen_target_carries_to_the_next_question_and_other_talk_ends_the_question():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        db.create_project("MCP連携")
        db.add_task("連携の設計", project="MCP連携")
        db.add_task("連携の完了した作業", project="MCP連携", status="done")
        _mixed()
        sb.chat("MCP のタスクは？")
        r = sb.chat("MCP連携の方")
        assert "連携の設計" in r["reply"], r["reply"]
        r = sb.chat("じゃあ完了したのは？")  # still the project, though the answer said MCP
        assert "連携の完了した作業" in r["reply"] and "MCP で入った完了済みの作業" not in r["reply"], r["reply"]
        # A new request while the question waits is not an answer to it.
        sb.chat("MCP の進行中のタスクは？")
        assert mcp_tasks_chat.answer("MCP サーバーを直して", []) is None
        assert not db.get_setting(mcp_tasks_chat.PENDING)
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("Claude の残りは？", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("ユーザー登録の方法は？", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("登録されたユーザーは何人？", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("MCP連携のユーザーは何人？", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("MCP連携の説明をして", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("プロジェクトの方針を説明して", []) is None
        sb.chat("MCP のタスクは？")
        assert mcp_tasks_chat.answer("MCP連携の完了したの", [])  # a pick with a state is still a pick
        # /clear drops a question left waiting.
        sb.chat("MCP の進行中のタスクは？")
        db.clear_messages()
        assert not db.get_setting(mcp_tasks_chat.PENDING)


def test_a_project_named_just_mcp_is_still_asked_about():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        db.create_project("MCP")
        _mixed()
        r = sb.chat("MCP の進行中のタスクは？")
        assert "「MCP」プロジェクト" in r["reply"] and "？" in r["reply"], r["reply"]
        r = sb.chat("Es の MCP に登録された方")
        assert "MCP で入った実装作業" in r["reply"], r["reply"]


def test_state_is_filtered_before_the_limit():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        old = db.add_task("いちばん古い進行中", status="doing", source="mcp")
        for i in range(105):
            db.add_task(f"未着手 {i}", source="mcp")
        db.add_task("完了した 1 件", status="done", source="mcp")
        assert old
        r = sb.chat("MCP に登録された完了したタスクは？")
        assert "完了した 1 件" in r["reply"] and "1 件:" in r["reply"], r["reply"]
        r = sb.chat("MCP に登録された進行中のタスクを全部見せて")  # 全部 keeps 進行中
        assert "いちばん古い進行中" in r["reply"] and "未着手 0" not in r["reply"], r["reply"]
        r = sb.chat("MCP に登録された未完了のタスクは？")
        assert "106 件" in r["reply"] and "ほかに 86 件" in r["reply"], r["reply"]


def test_answers_name_the_right_project_and_polite_picks_count():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        db.create_project("MCP連携")
        db.create_project("MCP連携テスト")
        db.create_project("MCP登録テスト")
        db.add_task("短い方のタスク", project="MCP連携")
        db.add_task("長い方のタスク", project="MCP連携テスト")
        db.add_task("登録テストのタスク", project="MCP登録テスト")
        _mixed()
        sb.chat("MCP のタスクは？")
        r = sb.chat("MCP連携テストの方")
        assert "長い方のタスク" in r["reply"] and "短い方のタスク" not in r["reply"], r["reply"]
        sb.chat("MCP のタスクは？")
        r = sb.chat("MCP登録テストの方")  # 登録 in a project name is not the source
        assert "登録テストのタスク" in r["reply"] and "MCP で入った" not in r["reply"], r["reply"]
        sb.chat("MCP のタスクは？")
        r = sb.chat("前者でお願いします")
        assert "MCP で入った実装作業" in r["reply"], r["reply"]


def test_a_timer_question_after_a_listing_is_not_a_task_question():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        _mixed()
        sb.chat("MCP に登録されたタスクは？")
        hist = db.recent_messages(10, roles=("user", "assistant"))
        assert mcp_tasks_chat.answer("残り何分？", hist) is None
        assert mcp_tasks_chat.answer("残り時間は？", hist) is None
        assert mcp_tasks_chat.answer("じゃあ完了したのは？", hist)


def test_a_project_called_lowercase_mcp_keeps_its_listing():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model):
        hist = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "「mcp」プロジェクトの未完了のタスクは 1 件:"}]
        db.create_project("mcp")
        db.add_task("小文字のプロジェクトの完了", project="mcp", status="done")
        _mixed()
        r = mcp_tasks_chat.answer("じゃあ完了したのは？", hist)
        assert "小文字のプロジェクトの完了" in r and "MCP で入った" not in r, r


def test_a_read_failure_is_said_as_one():
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model), \
            patch.object(db, "mcp_tasks_page", side_effect=RuntimeError("disk I/O error")):
        r = sb.chat("MCP に登録されたタスクは？")
        assert "読み出せなかった" in r["reply"] and "disk I/O error" in r["reply"], r["reply"]
    with Sandbox(copy_real=False) as sb, patch.object(llm, "chat", _no_model), \
            patch.object(db, "list_projects", side_effect=RuntimeError("database is locked")):
        r = sb.chat("MCP のタスクは？")
        assert "読み出せなかった" in r["reply"] and "database is locked" in r["reply"], r["reply"]


def test_requests_about_mcp_are_not_this_question():
    with Sandbox(copy_real=False):
        for text in ("MCP サーバーを直して", "MCP にタスクを追加して", "MCP って便利だね",
                     "MCP に登録された「調査」のタスクを未完了に戻して"):
            assert mcp_tasks_chat.answer(text, []) is None, text
