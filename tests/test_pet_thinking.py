"""SPD-2: the cat shows the thinking narration without recording or speaking it."""
import support

support.require_windows()  # pet.py needs tkinter and ctypes.windll

import pet  # noqa: E402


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
