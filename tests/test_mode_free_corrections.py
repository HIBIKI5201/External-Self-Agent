"""With 雑談モード gone (#391), the work-only corrections look at what the message is about (#396):
「ゲームやってるよ」 is not a start of work, 「今日の授業をまとめて」 is not the task overview, and a report
is not a hand-off. The router is scripted."""
import datetime as dt
import json
from unittest.mock import patch

import brain
import day_prompt
import db
import llm
from support import Sandbox


def _routed(text, intent, actions=()):
    out = json.dumps({"intent": intent, "focus": "", "actions": list(actions), "reply": "うん。"}, ensure_ascii=False)
    with patch.object(llm, "chat", side_effect=lambda cfg, m, schema=None, **k: out if schema else "うん。"):
        return brain._route({}, text, dt.date.today(), [])[0]


def test_only_work_is_a_start_of_work():
    with Sandbox(copy_real=False) as sb:
        db.add_task("企画書を書く")
        for text in ("もう始めてるよ", "資料やってる", "レポート始めた", "今もうやってるよ", "企画書を書くやってるよ"):
            assert brain._work_started(text), text
        for text in ("ゲームやってるよ", "Warframeやってる", "アニメ見始めた", "今ご飯食べ始めた", "友達と遊んでるよ"):
            assert not brain._work_started(text), text
        with patch.object(llm, "chat", side_effect=lambda cfg, m, schema=None, **k:
                          json.dumps({"intent": "chat", "focus": "", "actions": [], "reply": "いいね、何のゲーム？"},
                                     ensure_ascii=False) if schema else "いいね、何のゲーム？"):
            r = sb.chat("ゲームやってるよ")
        assert "集中するね" not in r["reply"] and r.get("fixed") != "ack", r


def test_a_summary_of_the_talk_is_not_the_task_overview():
    with Sandbox(copy_real=False):
        assert _routed("今日の授業をまとめて", "chat") == "chat"
        assert _routed("昨日見た映画の話を整理したい", "chat") == "chat"
        assert _routed("残りのタスクを整理して全体を把握したい", "chat") == "summary"


def test_a_report_is_not_a_hand_off():
    with Sandbox(copy_real=False):
        act = {"type": "delegate", "task_id": 0, "title": "不具合を直す", "project": "", "due": "", "notes": ""}
        assert _routed("昨日の不具合、自分で解決したよ", "delegate", [act]) == "chat"
    for text in ("二段ジャンプが出ないバグを直して", "この調査はClaudeに任せたい", "ログイン画面を実装したい"):
        assert brain._HAND_OFF_RE.search(text), text
    for text in ("昨日の不具合、自分で解決したよ", "バグってたけど直った", "コード書くの楽しい"):
        assert not brain._HAND_OFF_RE.search(text), text


def test_day_prompt_quiet_uses_the_given_time():
    with Sandbox(copy_real=False):
        db.add_message("assistant", "いいね。")
        with db.connect() as con:
            con.execute("UPDATE messages SET intent = 'chat' WHERE role = 'assistant'")
        now = dt.datetime.now()
        assert day_prompt._chatting(now)
        later = now + dt.timedelta(seconds=day_prompt.CHAT_QUIET_SECONDS + 60)
        assert not day_prompt._chatting(later)
        with patch.object(day_prompt, "_chatting", wraps=day_prompt._chatting) as seen:
            day_prompt.quiet_reason({}, 0, now=later)
        assert seen.call_args.args == (later,)
