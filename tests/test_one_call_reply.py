"""One model call decides the task changes and writes the chat reply (#390).

There is no separate small-talk check: the deciding call returns "reply" for "chat" turns and the code
uses it without a second call. Task changes are still checked and answered with a template."""
import json
from unittest.mock import patch

import brain
import db
import llm
from support import Sandbox


def turn(intent="chat", actions=(), reply=""):
    return json.dumps({"intent": intent, "focus": "", "actions": list(actions), "reply": reply}, ensure_ascii=False)


def scripted(*outs):
    calls = []
    queue = list(outs)

    def fake(cfg, messages, schema=None, on_text=None, **k):
        calls.append({"schema": schema, "messages": messages})
        out = queue.pop(0)
        if on_text:
            on_text(out)
        return out
    return calls, patch.object(llm, "chat", side_effect=fake)


def test_small_talk_is_one_call_and_uses_the_drafted_reply():
    with Sandbox(copy_real=False) as sb:
        calls, fake = scripted(turn(reply="眠いよね。少し休もうか。"))
        with fake:
            out = sb.chat("今日ちょっと眠いなあ")
        assert len(calls) == 1 and calls[0]["schema"] is brain.TURN_SCHEMA
        assert "眠いよね" in out["reply"] and out["intent"] == "chat"
        prompt = calls[0]["messages"][0]["content"]
        assert "How to reply now" in prompt and '"reply"' in prompt  # one prompt holds both jobs


def test_a_task_question_that_turns_out_to_be_talk_is_still_one_call():
    """No word list sends 「タスク」 or 「締切」 to a second call any more."""
    with Sandbox(copy_real=False) as sb:
        calls, fake = scripted(turn(reply="締切って聞くだけで焦るよね。"))
        with fake:
            out = sb.chat("締切って言葉、なんか苦手なんだよね")
        assert len(calls) == 1 and "焦るよね" in out["reply"]


def test_an_add_is_applied_by_the_code_and_the_model_reply_is_not_used():
    with Sandbox(copy_real=False) as sb:
        add = {"type": "add_task", "task_id": 0, "title": "牛乳を買う", "project": "", "due": "", "notes": ""}
        calls, fake = scripted(turn("add", [add], reply="追加したよ！"), "牛乳を買う、入れておいたよ。")
        with fake:
            out = sb.chat("牛乳を買うをタスクに追加して。未分類で")
        assert any(t["title"] == "牛乳を買う" for t in db.list_tasks())
        assert calls[0]["schema"] is brain.TURN_SCHEMA
        assert "追加したよ！" not in out["reply"]


def test_a_reply_written_for_an_action_is_not_reused_when_the_code_turns_it_into_chat():
    with Sandbox(copy_real=False) as sb:
        calls, fake = scripted(turn("add", [], reply="追加しておくね"), "うん、そうなんだね。")
        with fake:
            out = sb.chat("週末は海に行きたいな")
        assert len(calls) == 2 and calls[1]["schema"] is None
        assert "追加しておくね" not in out["reply"]


def test_old_style_answers_without_reply_still_get_a_reply_call():
    with Sandbox(copy_real=False) as sb:
        route = json.dumps({"intent": "chat", "focus": "", "actions": []})
        with patch.object(llm, "chat", side_effect=lambda cfg, m, schema=None, **k: route if schema else "いいね。"):
            assert sb.chat("カレー作った")["reply"].startswith("いいね")


def test_progress_question_needs_no_model_call():
    with Sandbox(copy_real=False) as sb:
        with patch.object(llm, "chat", side_effect=AssertionError("no model")):
            out = sb.chat("進捗どう？")
        assert out["reply"]


def test_the_reply_field_streams_only_for_plain_chat():
    with Sandbox(copy_real=False):
        _streams_only_for_plain_chat()


def _streams_only_for_plain_chat():
    shown = []
    stream = brain._draft_streamer(shown.append, "眠い")
    raw = '{"intent": "chat", "focus": "", "actions": [], "reply": "眠いよね\\n少し'
    for end in range(1, len(raw) + 1):
        stream(raw[:end])
    assert shown[-1] == "眠いよね\n少し" and all(s.strip() for s in shown)
    shown.clear()
    stream('{"intent": "add", "focus": "", "actions": [{"type": "add_task"}], "reply": "追加')
    stream('{"intent": "chat", "focus": "", "actions": [{"type": "add_task"}], "reply": "追加')
    assert shown == []
    assert brain._draft_streamer(shown.append, "牛乳をタスクに入れて") is None


def test_partial_json_string_decodes_escapes_and_stops_safely():
    assert brain.partial_json_string('"a\\"b\\u3042c" tail', 1) == 'a"bあc'
    assert brain.partial_json_string('"abc\\', 1) == "abc"
    assert brain.partial_json_string('"ab\\u30', 1) == "ab"
