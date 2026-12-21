"""Tests for SPD-1: sentence-level streaming TTS (StreamSpeaker) and no double playback."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import voice


def test_stream_speaker_splits_sentences_and_holds_code_block():
    queued = []
    orig_say = voice.say
    voice.say = lambda cfg, text, key=None, force=False, wake=True: (queued.append((key, text)), True)[1]
    try:
        sp = voice.StreamSpeaker({"voice_max_chars": 200, "voice_stream_sentences": True}, "job:1:1", enabled=True)
        sp.feed("おはよう")
        assert queued == []
        sp.feed("おはよう。今日もいい天気だね！")
        assert len(queued) == 2
        assert queued[0][0] == "job:1:1:s1" and "おはよう" in queued[0][1]
        assert queued[1][0] == "job:1:1:s2" and "今日もいい天気だね" in queued[1][1]
        # Inside open code block: do not split on punctuation
        acc = "おはよう。今日もいい天気だね！```python\nprint('hi!')\n"
        sp.feed(acc)
        assert len(queued) == 2
        acc += "```\nこれで終わり"
        sp.feed(acc)
        sp.flush(acc)
        assert sp.spoken is True
        assert any("これで終わり" in t for _, t in queued)
    finally:
        voice.say = orig_say


def test_stream_speaker_respects_max_chars_and_prevents_double_reply():
    queued = []
    orig_say = voice.say
    voice.say = lambda cfg, text, key=None, force=False, wake=True: (queued.append((key, text)), True)[1]
    try:
        sp = voice.StreamSpeaker({"voice_max_chars": 15, "voice_stream_sentences": True}, "job:2:1", enabled=True)
        sp.feed("あいうえおかきくけこ。さしすせそたちつてと。")
        sp.feed("あいうえおかきくけこ。さしすせそたちつてと。なにぬねの。")
        sp.flush("あいうえおかきくけこ。さしすせそたちつてと。なにぬねの。")
        assert sp.spoken is True
        limit_msgs = [t for _, t in queued if "続きは画面で見てね。" in t]
        assert len(limit_msgs) == 1
        # voice.reply skips when result["spoken"] is True
        before = len(queued)
        assert voice.reply({}, {"reply": "あいうえお。", "spoken": True}, key="job:2:1") is False
        assert len(queued) == before
    finally:
        voice.say = orig_say


if __name__ == "__main__":
    test_stream_speaker_splits_sentences_and_holds_code_block()
    test_stream_speaker_respects_max_chars_and_prevents_double_reply()
    print("test_voice_stream ok")
