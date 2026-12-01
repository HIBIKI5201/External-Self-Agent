"""Offline tests for esagent/speech.py (#341)."""
import http.server
import io
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "esagent"))

import db  # noqa: E402
import speech  # noqa: E402
import voice  # noqa: E402


def _make_frame(amplitude=0, samples=speech.FRAME_SAMPLES):
    return struct.pack(f"<{samples}h", *([amplitude] * samples))


class _FakeWhisperHandler(http.server.BaseHTTPRequestHandler):
    reply_text = "テスト発話"
    received_bytes = 0

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        _FakeWhisperHandler.received_bytes = len(body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"text": _FakeWhisperHandler.reply_text}).encode("utf-8"))

    def log_message(self, fmt, *args):
        pass


class SpeechTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init()
        speech.stop_worker()
        speech.stop_engine()
        speech._state.update(engine="off", device="", mic="", error="", status_line="",
                             last_text="", last_speech=0.0, pending_wake=False, listening=False)

    def tearDown(self):
        speech.stop_worker()
        speech.stop_engine()
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_wake_and_hallucination_filters(self):
        for ok in ("Es", "エス", "えす", "ねえEs", "おいエス", "Esさん", "S"):
            self.assertTrue(speech.is_wake_call(ok), ok)
        for ng in ("ESの提出", "エスプレッソ", "Sサイズ", "ですね", "Es、今日どう？", ""):
            self.assertFalse(speech.is_wake_call(ng), ng)

        self.assertTrue(speech.is_hallucination("ご視聴ありがとうございました。"))
        self.assertTrue(speech.is_hallucination("[音楽]"))
        self.assertFalse(speech.is_hallucination("今日の予定教えて"))

    def test_echo_and_corrections(self):
        self.assertTrue(speech.is_echo("今日の予定は3件だよ", ["今日の予定は3件だよ！"]))
        self.assertFalse(speech.is_echo("ありがとう", ["今日の予定は3件だよ！"]))
        self.assertEqual(
            speech.fix_heard("おいS、四フレームやろう", {"Warframe": ["四フレーム"]}),
            "おいEs、Warframeやろう",
        )

    def test_list_and_resolve_mics(self):
        mics = speech.list_mics()
        self.assertGreaterEqual(len(mics), 1)
        self.assertEqual(mics[0]["id"], -1)
        dev_id, dev_name = speech.resolve_mic("")
        self.assertEqual(dev_id, -1)
        self.assertTrue(bool(dev_name))

    def test_vad_detects_utterance_and_builds_wav(self):
        vad = speech.EnergyVad(silence_ms=300, min_speech_ms=150, max_speech_ms=5000, pre_roll_ms=100)
        quiet = _make_frame(5)
        loud = _make_frame(6000)

        for _ in range(5):
            ev, pcm = vad.feed(quiet)
            self.assertIsNone(ev)

        started = False
        for _ in range(8):
            ev, pcm = vad.feed(loud)
            if ev == "start":
                started = True
        self.assertTrue(started)

        ended_pcm = None
        for _ in range(10):
            ev, pcm = vad.feed(quiet)
            if ev == "end":
                ended_pcm = pcm
                break
        self.assertIsNotNone(ended_pcm)

        wav = speech.pcm_to_wav(ended_pcm)
        with wave.open(io.BytesIO(wav), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 16000)
            self.assertGreater(wf.getnframes(), 0)

    def test_transcribe_and_handle_utterance_with_mock_server(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeWhisperHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cfg = {"whisper_url": f"http://127.0.0.1:{port}", "listen_corrections": {"Warframe": ["四フレーム"]}}
            pcm = _make_frame(4000) * 6

            # 1. Wake mode: "Es" schedules wake delay
            db.set_setting("speech", json.dumps({"backend": "local", "mode": "wake", "use_gpu": True}))
            _FakeWhisperHandler.reply_text = "Es"
            scheduled = []
            speech._handle_utterance(pcm, cfg, 1.5, scheduled.append)
            self.assertEqual(len(scheduled), 1)
            self.assertTrue(speech._state["pending_wake"])
            self.assertGreater(_FakeWhisperHandler.received_bytes, 44)

            # 2. Active mode: dispatches corrected transcript to callback
            db.set_setting("speech", json.dumps({"backend": "local", "mode": "active", "use_gpu": True}))
            got = []
            speech.configure(cfg, on_transcript=got.append)
            _FakeWhisperHandler.reply_text = "四フレームやろう"
            speech._handle_utterance(pcm, cfg, 1.5, lambda u: None)
            self.assertEqual(got, ["Warframeやろう"])

            # 3. Echo of Es's own recent voice is dropped
            voice._recent.append(["四フレームやろう", float("inf")])
            try:
                got.clear()
                speech._handle_utterance(pcm, cfg, 1.5, lambda u: None)
                self.assertEqual(got, [])
            finally:
                voice._recent.clear()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
