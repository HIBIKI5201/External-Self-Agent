"""A short answer first, one fuller note afterwards, for advice that asked for depth (#90)."""
from unittest.mock import patch

import brain
import db
import followup
import llm
from support import Sandbox

Q = "レポートの進め方、詳しく教えて"


def test_depth_words_or_long_questions_only_and_never_small_talk():
    assert followup.wanted("何からやる？詳しく", "advise")
    assert followup.wanted("あ" * 80, "advise")
    assert not followup.wanted("何からやる？", "advise")
    assert not followup.wanted("詳しく教えて", "chat")


def test_note_is_added_once_from_the_saved_values_and_spoken_first_sentence():
    with Sandbox(copy_real=False) as sb:
        t = db.add_task("レポートを書く", due="2099-01-10", notes="参考文献は図書館の3冊")
        spoken, prompts = [], []

        def fake_chat(cfg, messages, **kw):
            prompts.append(messages[0]["content"])
            if "follow-up" in messages[0]["content"]:
                return "メモにある図書館の3冊から、使う章を先に決めておくと楽だよ。締切は2099-01-10だね。"
            return "最初の20分で、メモの3点を箇条書きにしよう。"
        threads = []
        real_start = followup.start
        with patch.object(brain, "_route", return_value=("advise", "", [])), patch.object(llm, "chat", fake_chat), \
                patch.object(followup, "start", lambda *a: threads.append(real_start(*a))), \
                patch("voice.say", lambda cfg, text, key=None, **kw: spoken.append(text)):
            r = sb.chat(Q)
            for th in threads:
                th.join(5)
        assert r.get("followup") and len(threads) == 1, r
        last = db.recent_messages(5)[-1]
        assert last["role"] == "assistant" and last["content"].startswith("（さっきの「" + Q[:24]), last
        assert "図書館の3冊" in last["content"]
        assert spoken == ["メモにある図書館の3冊から、使う章を先に決めておくと楽だよ。"], spoken
        note_prompt = next(p for p in prompts if "follow-up" in p)
        assert "参考文献は図書館の3冊" in note_prompt and "2099-01-10" in note_prompt
        assert db.get_task(t["id"])["status"] == "todo"


def test_no_note_without_depth_and_dropped_when_unchecked_or_stale():
    with Sandbox(copy_real=False) as sb:
        db.add_task("レポートを書く", notes="参考文献は図書館の3冊")
        db.add_task("歯医者を予約")
        notes = iter(["「企画書を提出」を追加しました。", "「歯医者を予約」も先に進めよう。", "Notion で整理しよう。", "なし",
                      "メモの3冊を先に読もう。"])
        threads = []
        real_start = followup.start

        def fake_chat(cfg, messages, **kw):
            if "follow-up" in messages[0]["content"]:
                return next(notes)
            return "最初の20分で、メモの3点を箇条書きにしよう。"
        with patch.object(brain, "_route", return_value=("advise", "", [])), patch.object(llm, "chat", fake_chat), \
                patch.object(followup, "start", lambda *a: threads.append(real_start(*a))), \
                patch("voice.say", lambda *a, **k: None):
            r = sb.chat("何からやる？")
            assert not r.get("followup") and not threads
            for _ in range(4):  # an operation claim, a task it was not given, an unknown tool, nothing to add
                before = len(db.recent_messages(50))
                sb.chat(Q)
                threads[-1].join(5)
                assert len(db.recent_messages(50)) == before + 2  # only the question and the first answer
            # A new message came while the note was being written (stored by any path, no lock): dropped.
            notes = iter(["メモの3冊を先に読もう。"] * 3)
            real_chat = fake_chat

            def chat_then_new_message(cfg, messages, **kw):
                out = real_chat(cfg, messages, **kw)
                if "follow-up" in messages[0]["content"]:
                    db.add_message("user", "待って、別の話")
                return out
            with patch.object(llm, "chat", chat_then_new_message):
                before = len(db.recent_messages(50))
                sb.chat(Q)
                threads[-1].join(5)
                assert len(db.recent_messages(50)) == before + 3  # question, first answer, the new message
            # The note took longer than the whole limit: dropped.
            with patch.object(followup, "TIMEOUT", -1):
                before = len(db.recent_messages(50))
                sb.chat(Q)
                threads[-1].join(5)
                assert len(db.recent_messages(50)) == before + 2
            # Not stored (e.g. the deadline passed while waiting for the database): not spoken either.
            notes = iter(["メモの3冊を先に読もう。"])
            said = []
            with patch.object(db, "add_message_after", return_value=None), \
                    patch("voice.say", lambda *a, **k: said.append(a)):
                sb.chat(Q)
                threads[-1].join(5)
            assert said == []
            # The conditional write itself: refused after a newer user message or a clear.
            last = db.add_message("user", "x")
            import time
            assert db.add_message_after(last, "assistant", "too late", time.monotonic() - 1) is None  # checked under the lock
            # The deadline passes while another writer holds the database: still not stored.
            import sqlite3, threading
            holder = sqlite3.connect(db.DB_PATH, isolation_level=None, check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")
            threading.Timer(0.6, holder.rollback).start()
            started = time.monotonic()
            assert db.add_message_after(last, "assistant", "waited", started + 0.2) is None
            assert time.monotonic() - started >= 0.5  # it did wait for the lock
            holder.close()
            assert db.add_message_after(last, "assistant", "ok", time.monotonic() + 60)
            db.add_message("user", "y")
            assert db.add_message_after(last, "assistant", "late") is None
            db.clear_messages()
            assert db.add_message_after(last, "assistant", "cleared") is None
