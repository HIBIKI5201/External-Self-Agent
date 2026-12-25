"""Tests for SPD-1: 1-call small-talk fast path and lightweight prompt."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import brain
import db
import llm


def test_fast_path_skips_router_and_uses_single_fast_call():
    orig_list_tasks = db.list_tasks
    orig_list_memories = db.list_memories
    orig_get_setting = db.get_setting
    db.list_tasks = lambda include_done=False: [{"id": 1, "title": "レポート提出", "project": "学校", "due": "2026-12-25", "notes": ""}]
    db.list_memories = lambda: [{"content": "コーヒーが好き"}]
    db.get_setting = lambda key, default=None: "talk" if key == "chat_mode" else default
    try:
        assert brain._should_fast_path("今日ちょっと眠いなあ", []) is True
        assert brain._should_fast_path("レポート提出を完了にして", []) is False
        assert brain._should_fast_path("明日の予定ある？", []) is False
        assert brain._should_fast_path("新しいタスクを追加して", []) is False
        assert brain._should_fast_path("案としてタイトルを変える話をしただけ。実行しないで", []) is False  # #67 hold
        assert brain._should_fast_path("うん", [{"role": "assistant", "content": "- 牛乳を買う"}]) is False

        prompt = brain._fast_responder_prompt(dt.date(2026, 12, 20), "今日ちょっと眠いなあ")
        assert "コーヒーが好き" in prompt
        assert "レポート提出" not in prompt
    finally:
        db.list_tasks = orig_list_tasks
        db.list_memories = orig_list_memories
        db.get_setting = orig_get_setting


import conversation_context


def test_respond_fast_calls_llm_once_with_fast_tier():
    calls = []
    orig_chat = llm.chat
    orig_list_memories = db.list_memories
    orig_get_setting = db.get_setting
    orig_augment = conversation_context.augment
    db.list_memories = lambda: []
    db.get_setting = lambda key, default=None: "talk" if key == "chat_mode" else default
    conversation_context.augment = lambda *args, **kwargs: []

    def fake_chat(cfg, messages, schema=None, options=None, think=False, on_text=None, timeout=None, tier=None):
        calls.append({"schema": schema, "tier": tier, "stream": on_text is not None})
        if on_text:
            on_text("眠いよね。少し休もうか。")
        return "眠いよね。少し休もうか。"

    llm.chat = fake_chat
    try:
        reply = brain._respond_fast({"history_tokens": 4000}, "今日ちょっと眠いなあ", dt.date(2026, 12, 20), [])
        assert "眠いよね" in reply
        assert len(calls) == 1
        assert calls[0] == {"schema": None, "tier": "fast", "stream": True}
    finally:
        llm.chat = orig_chat
        db.list_memories = orig_list_memories
        db.get_setting = orig_get_setting
        conversation_context.augment = orig_augment


if __name__ == "__main__":
    test_fast_path_skips_router_and_uses_single_fast_call()
    test_respond_fast_calls_llm_once_with_fast_tier()
    print("test_fast_path ok")
