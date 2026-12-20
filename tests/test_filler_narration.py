"""Tests for SPD-2: immediate filler timer & thinking-stage narration without DB pollution."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import brain
import conversation_state
import db
import events
import filler
import pet
from support import Sandbox


def test_filler_fires_after_delay_and_does_not_pollute_messages():
    with Sandbox(copy_real=False):
        with db.connect() as con:
            before_msgs = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        last_ev = events.last_id()
        spoken = []
        fired_evt = threading.Event()

        def fake_voice(text, cfg, wake=True):
            spoken.append((text, wake))

        conversation_state.stage("判断中")
        try:
            ft = filler.FillerTimer(
                {"filler_enabled": True, "filler_delay_ms": 40, "filler_voice_enabled": True},
                speak_voice=True,
                on_fire=lambda line, st: fired_evt.set(),
                voice_fn=fake_voice,
            )
            ft.start("判断中")
            assert fired_evt.wait(timeout=1.0), "filler should fire after delay"
            snap = conversation_state.snapshot()
            assert snap["narration"], "narration should be set in conversation_state"
            assert len(snap["steps"]) >= 1
            assert len(spoken) == 1 and spoken[0][1] is False, "filler voice must pass wake=False"

            # Stage update emits a new narration without speaking again
            ft.update_stage("タスクを更新中")
            snap2 = conversation_state.snapshot()
            assert len(snap2["steps"]) >= 2
            assert len(spoken) == 1

            ev_list = [e for e in events.since(last_ev) if e.get("kind") == "thinking_narration"]
            assert len(ev_list) >= 2
            ft.cancel()
        finally:
            conversation_state.stage(None)

        # Stage reset clears ephemeral narration/steps
        snap_done = conversation_state.snapshot()
        assert snap_done["narration"] == ""
        assert snap_done["steps"] == []

        with db.connect() as con:
            after_msgs = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert after_msgs == before_msgs, "filler narration must never write to messages table"


def test_first_partial_chunk_cancels_pending_filler():
    fired = []
    conversation_state.stage("判断中")
    ft = filler.FillerTimer(
        {"filler_enabled": True, "filler_delay_ms": 150},
        on_fire=lambda line, st: fired.append(line),
    )
    tok = brain._ACTIVE_FILLER.set(ft)
    try:
        ft.start("判断中")
        brain._partial("最初のチャンク")
        time.sleep(0.22)
        assert fired == [], "filler must not fire after first streamed chunk"
        assert ft.fired is False
    finally:
        ft.cancel()
        brain._ACTIVE_FILLER.reset(tok)
        conversation_state.stage(None)


def test_pet_reacts_to_thinking_narration_ephemerally():
    p = pet.Pet.__new__(pet.Pet)
    p.asking = False
    calls = []
    p.say = lambda text, **kw: calls.append((text, kw))
    p._on_event({"kind": "thinking_narration", "text": "うーん、ちょっと考えてるね…", "stage": "判断中"})
    assert len(calls) == 1
    assert calls[0][0] == "うーん、ちょっと考えてるね…"
    assert calls[0][1].get("record") is False and calls[0][1].get("voice") is False

    # Must not cover an active button question
    p.asking = True
    p._on_event({"kind": "thinking_narration", "text": "上書きしない", "stage": "判断中"})
    assert len(calls) == 1


if __name__ == "__main__":
    test_filler_fires_after_delay_and_does_not_pollute_messages()
    test_first_partial_chunk_cancels_pending_filler()
    test_pet_reacts_to_thinking_narration_ephemerally()
    print("test_filler_narration ok")
