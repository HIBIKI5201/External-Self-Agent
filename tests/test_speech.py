"""Offline tests for esagent/speech.py (#341)."""
import ctypes
import http.server
import io
import json
import os
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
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
        speech._stop_evt.clear()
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

    def test_winmm_read_frames_fifo_wraparound(self):
        cap = speech.WinMMCapture.__new__(speech.WinMMCapture)
        cap.num_buffers = 6
        cap._closed = False
        cap._hwi = ctypes.c_void_p(1)
        cap._event = 2
        cap._next_idx = 4
        cap._k32 = types.SimpleNamespace(WaitForSingleObject=lambda ev, ms: 0)
        readded = []
        cap._winmm = types.SimpleNamespace(
            waveInAddBuffer=lambda hwi, hdr_ref, sz: readded.append(1) or 0
        )
        cap._buffers = []
        cap._headers = []
        done_indices = {4, 5, 0, 1}
        for i in range(6):
            payload = f"buf{i}".encode("ascii")
            buf = ctypes.create_string_buffer(payload, len(payload))
            hdr = speech._WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
            hdr.dwBufferLength = len(payload)
            hdr.dwBytesRecorded = len(payload) if i in done_indices else 0
            hdr.dwFlags = speech.WinMMCapture._WHDR_DONE if i in done_indices else 0
            cap._buffers.append(buf)
            cap._headers.append(hdr)

        chunks = cap.read_frames(timeout_ms=10)
        self.assertEqual(chunks, [b"buf4", b"buf5", b"buf0", b"buf1"])
        self.assertEqual(cap._next_idx, 2)
        self.assertEqual(len(readded), 4)
        for i in done_indices:
            self.assertEqual(cap._headers[i].dwFlags, 0)
            self.assertEqual(cap._headers[i].dwBytesRecorded, 0)

    def test_capture_loop_not_blocked_by_slow_transcription(self):
        db.set_setting("speech", json.dumps({"backend": "local", "mode": "active", "use_gpu": False}))
        loud = _make_frame(6000)
        quiet = _make_frame(5)
        batch = [quiet, quiet] + [loud] * 6 + [quiet] * 25
        read_after_utterance = threading.Event()
        transcribe_started = threading.Event()
        allow_finish = threading.Event()
        dispatched = threading.Event()
        got = []

        class _FakeCap:
            def __init__(self):
                self.calls = 0

            def open(self):
                pass

            def read_frames(self, timeout_ms=200):
                self.calls += 1
                if self.calls == 1:
                    return batch
                if self.calls >= 3:
                    read_after_utterance.set()
                time.sleep(0.02)
                return [quiet]

            def close(self):
                pass

        def slow_transcribe(wav_bytes, cfg, timeout=30):
            transcribe_started.set()
            allow_finish.wait(timeout=3.0)
            return "非同期認識テスト"

        def on_text(text):
            got.append(text)
            dispatched.set()

        cfg = {"listen_silence_ms": 300}
        speech.configure(cfg, on_transcript=on_text)
        with unittest.mock.patch.object(speech, "_capture_factory", _FakeCap), \
                unittest.mock.patch.object(speech, "transcribe_wav", slow_transcribe), \
                unittest.mock.patch.object(speech, "ensure_engine", lambda c, gen=None: "http://127.0.0.1:8178"):
            speech.start_worker(cfg)
            try:
                self.assertTrue(transcribe_started.wait(timeout=2.0))
                # Capture thread must keep reading frames while transcription is still blocked
                self.assertTrue(read_after_utterance.wait(timeout=2.0))
                allow_finish.set()
                self.assertTrue(dispatched.wait(timeout=2.0))
                self.assertEqual(got, ["非同期認識テスト"])
            finally:
                allow_finish.set()
                speech.stop_worker()

    def test_update_local_triggers_prewarm_and_status_line(self):
        srv_bin = os.path.join(self.tmp.name, "whisper-server.exe")
        mdl_bin = os.path.join(self.tmp.name, "model.bin")
        with open(srv_bin, "wb") as f:
            f.write(b"x")
        with open(mdl_bin, "wb") as f:
            f.write(b"x")

        class _QuietCap:
            def open(self):
                pass

            def read_frames(self, timeout_ms=200):
                time.sleep(0.02)
                return []

            def close(self):
                pass

        seen_statuses = []
        ready_gate = threading.Event()
        starting_seen = threading.Event()
        ready_seen = threading.Event()

        def on_ev(kind, payload):
            if kind == "speech":
                line = payload.get("status_line", "")
                seen_statuses.append(line)
                if "起動中" in line:
                    starting_seen.set()
                if "準備完了" in line:
                    ready_seen.set()

        class _DummyProc:
            _handle = 0

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_alive(url):
            return ready_gate.is_set()

        cfg = {"whisper_server_path": srv_bin, "whisper_model_path": mdl_bin}
        speech.configure(cfg, on_event=on_ev)
        with unittest.mock.patch.object(speech, "_capture_factory", _QuietCap), \
                unittest.mock.patch.object(speech, "_alive", fake_alive), \
                unittest.mock.patch.object(speech, "_bind_to_us", lambda p: None), \
                unittest.mock.patch.object(speech.subprocess, "Popen", lambda *a, **kw: _DummyProc()):
            try:
                speech.update(cfg, backend="local", mode="active", use_gpu=False)
                self.assertTrue(starting_seen.wait(timeout=2.0), seen_statuses)
                self.assertEqual(speech._state["engine"], "starting")
                ready_gate.set()
                self.assertTrue(ready_seen.wait(timeout=2.0), seen_statuses)
                self.assertEqual(speech._state["engine"], "ready")
            finally:
                ready_gate.set()
                speech.stop_worker()
                speech.stop_engine()

    def test_ensure_engine_stderr_log_and_gpu_timeout_fallback_to_cpu(self):
        srv_bin = os.path.join(self.tmp.name, "whisper-server.exe")
        mdl_bin = os.path.join(self.tmp.name, "model.bin")
        with open(srv_bin, "wb") as f:
            f.write(b"x")
        with open(mdl_bin, "wb") as f:
            f.write(b"x")
        db.set_setting("speech", json.dumps({"backend": "local", "mode": "active", "use_gpu": True}))

        launched_cmds = []

        class _DummyProc:
            _handle = 0

            def __init__(self, stderr_stream):
                self._stderr = stderr_stream

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_popen(cmd, **kw):
            launched_cmds.append(list(cmd))
            stderr_stream = kw.get("stderr")
            if "--no-gpu" not in cmd and stderr_stream and hasattr(stderr_stream, "write"):
                stderr_stream.write(b"CUDA initialization failed: out of memory\n")
                stderr_stream.flush()
            return _DummyProc(stderr_stream)

        def fake_alive(url):
            # Only becomes alive after CPU fallback (--no-gpu) has been launched
            return any("--no-gpu" in c for c in launched_cmds)

        cfg = {"whisper_server_path": srv_bin, "whisper_model_path": mdl_bin, "whisper_threads": 3}
        with unittest.mock.patch.object(speech, "START_WAIT", 0.12), \
                unittest.mock.patch.object(speech, "_alive", fake_alive), \
                unittest.mock.patch.object(speech, "_bind_to_us", lambda p: None), \
                unittest.mock.patch.object(speech.subprocess, "Popen", fake_popen):
            try:
                url = speech.ensure_engine(cfg)
                self.assertEqual(url, speech.DEFAULT_URL)
                self.assertEqual(speech._state["engine"], "ready")
                self.assertEqual(speech._state["device"], "cpu")
                self.assertEqual(len(launched_cmds), 2)
                self.assertNotIn("--no-gpu", launched_cmds[0])
                self.assertIn("--no-gpu", launched_cmds[1])
                self.assertIn("-t", launched_cmds[1])
                self.assertIn("3", launched_cmds[1])
                log_path = speech._stderr_log_path()
                self.assertTrue(os.path.isfile(log_path))
                with open(log_path, encoding="utf-8") as f:
                    self.assertIn("CUDA initialization failed", f.read())
            finally:
                speech.stop_engine()

    def test_ensure_engine_clears_stale_error_on_ready(self):
        speech._state.update(engine="off", error="whisper-server の起動がタイムアウトしました。")
        with unittest.mock.patch.object(speech, "_alive", lambda url: True):
            url = speech.ensure_engine({})
        self.assertEqual(url, speech.DEFAULT_URL)
        self.assertEqual(speech._state["engine"], "ready")
        self.assertEqual(speech._state["error"], "")

    def test_stale_prewarm_generation_does_not_overwrite_error(self):
        old_gen = speech._worker_gen
        speech._worker_gen = old_gen + 1
        speech._state.update(error="current error", status_line="current line")
        with unittest.mock.patch.object(speech, "ensure_engine", side_effect=speech.SpeechError("old failure")):
            speech._prewarm_engine({}, gen=old_gen)
        self.assertEqual(speech._state["error"], "current error")
        self.assertEqual(speech._state["status_line"], "current line")

    def test_alive_returns_fast_on_closed_port(self):
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        t0 = time.monotonic()
        alive = speech._alive(f"http://127.0.0.1:{port}")
        elapsed = time.monotonic() - t0
        self.assertFalse(alive)
        self.assertLess(elapsed, 1.0)

    def test_launch_engine_uses_normal_priority_on_windows(self):
        srv_bin = os.path.join(self.tmp.name, "whisper-server.exe")
        mdl_bin = os.path.join(self.tmp.name, "model.bin")
        with open(srv_bin, "wb") as f:
            f.write(b"x")
        with open(mdl_bin, "wb") as f:
            f.write(b"x")
        captured = {}

        class _DummyProc:
            _handle = 0

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_popen(cmd, **kw):
            captured["creationflags"] = kw.get("creationflags")
            return _DummyProc()

        cfg = {"whisper_server_path": srv_bin, "whisper_model_path": mdl_bin}
        with unittest.mock.patch.object(speech, "_bind_to_us", lambda p: None), \
                unittest.mock.patch.object(speech, "promote_process_priority", lambda h=None: None), \
                unittest.mock.patch.object(speech.subprocess, "Popen", fake_popen):
            try:
                speech._launch_engine(cfg, True)
            finally:
                speech.stop_engine()
        expected = (speech.NO_WINDOW | speech.NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0
        self.assertEqual(captured["creationflags"], expected)

    def test_vad_short_word_rescue_and_ambient_noise(self):
        vad = speech.EnergyVad(silence_ms=300, min_speech_ms=250, max_speech_ms=5000, pre_roll_ms=300)
        vad.floor = -40.0  # established -40 dBFS ambient room noise floor
        ambient = _make_frame(328)  # ~-40 dBFS
        short_es = _make_frame(3200)  # ~-20 dBFS
        for _ in range(10):
            vad.feed(ambient)
        self.assertLessEqual(vad.floor, -32.0)
        started = False
        for _ in range(5):
            ev, _ = vad.feed(short_es)
            if ev == "start":
                started = True
        self.assertTrue(started)
        ended_pcm = None
        for _ in range(10):
            ev, pcm = vad.feed(ambient)
            if ev == "end":
                ended_pcm = pcm
                break
        self.assertIsNotNone(ended_pcm)

    def test_normalize_pcm_amplifies_quiet_without_clipping_and_keeps_silence(self):
        silence = _make_frame(0)
        self.assertEqual(speech.normalize_pcm(silence), silence)
        quiet = _make_frame(600)
        normed = speech.normalize_pcm(quiet)
        samples = struct.unpack(f"<{speech.FRAME_SAMPLES}h", normed)
        peak = max(abs(s) for s in samples)
        self.assertGreater(peak, 3000)
        self.assertLessEqual(peak, 32767)
        loud = _make_frame(16000)
        self.assertEqual(speech.normalize_pcm(loud), loud)

    def test_two_stage_wake_and_oneshot_and_wake_wav_cue(self):
        for ok in ("イーエス", "えっす", "エース", "ねえです", "おいイエス", "ねえ明日"):
            self.assertTrue(speech.is_wake_call(ok), ok)
        for ng in ("です", "明日", "イエス", "ESの提出", "エスプレッソ"):
            self.assertFalse(speech.is_wake_call(ng), ng)
        self.assertEqual(speech.split_wake_oneshot("Es、今日の予定は？"), "今日の予定は？")
        self.assertEqual(speech.split_wake_oneshot("ねえです、タスク教えて"), "タスク教えて")
        self.assertEqual(speech.split_wake_oneshot("エスプレッソ飲みたい"), "")
        played = []
        with unittest.mock.patch.object(speech, "_wav_player", lambda p: played.append(p)):
            path, phrase = speech.play_wake_cue({"listen_wake_mask_ms": 400})
        self.assertEqual(len(played), 1)
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(speech.is_echo(phrase, speech._recent_wake_echoes()))
        self.assertGreater(speech._input_mask_until, time.time())

    def test_downsample_48k_to_16k_and_status_diagnostics(self):
        # 6 samples at 48kHz -> 2 samples at 16kHz (box average of each 3-sample group)
        pcm_48k = struct.pack("<6h", 300, 600, 900, -300, -600, -900)
        pcm_16k = speech.downsample_48k_to_16k(pcm_48k)
        self.assertEqual(struct.unpack("<2h", pcm_16k), (600, -600))
        st = speech.status({})
        for key in ("input_db", "floor_db", "vad_active", "last_event"):
            self.assertIn(key, st)

    def test_silence_reopen_triggers_after_threshold(self):
        db.set_setting("speech", json.dumps({"backend": "local", "mode": "active", "use_gpu": False}))
        opens = {"count": 0}
        reopened = threading.Event()

        class _SilentCap:
            def open(self):
                opens["count"] += 1
                if opens["count"] >= 2:
                    reopened.set()

            def read_frames(self, timeout_ms=200):
                time.sleep(0.01)
                return [_make_frame(0)]

            def close(self):
                pass

        cfg = {"speech_silence_reopen_frames": 3, "speech_debug_log": True}
        with unittest.mock.patch.object(speech, "_capture_factory", _SilentCap), \
                unittest.mock.patch.object(speech, "start_prewarm", lambda c=None: None):
            try:
                speech.start_worker(cfg)
                self.assertTrue(reopened.wait(timeout=2.0), f"opens={opens['count']}")
                self.assertEqual(speech._state["last_event"], "silence_reopen")
            finally:
                speech.stop_worker()

    def test_winmm_add_buffer_failure_stops_the_stream_once(self):
        """#353: err=6 was logged for every buffer and the loop kept reading a dead stream."""
        cap = speech.WinMMCapture.__new__(speech.WinMMCapture)
        cap._closed = False
        cap.failed = None
        cap._hwi = ctypes.c_void_p(1)
        cap._event = 2
        cap._next_idx = 0
        cap._k32 = types.SimpleNamespace(WaitForSingleObject=lambda ev, ms: 0)
        cap._winmm = types.SimpleNamespace(waveInAddBuffer=lambda hwi, hdr_ref, sz: 6)
        cap._buffers, cap._headers = [], []
        for i in range(3):
            buf = ctypes.create_string_buffer(b"ab", 2)
            hdr = speech._WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
            hdr.dwBufferLength = 2
            hdr.dwBytesRecorded = 2
            hdr.dwFlags = speech.WinMMCapture._WHDR_DONE
            cap._buffers.append(buf)
            cap._headers.append(hdr)
        with self.assertLogs("esagent", level="WARNING") as logs:
            self.assertEqual(cap.read_frames(timeout_ms=10), [b"ab"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("winmm error 6", cap.failed)
        self.assertIn("ドライバー", cap.failed)

    def test_lost_mic_is_shown_and_reopened_with_backoff(self):
        db.set_setting("speech", json.dumps({"backend": "local", "mode": "active", "use_gpu": False}))
        opens = {"count": 0}
        lines = []
        back = threading.Event()

        class _LostCap:
            def __init__(self):
                self.failed = None

            def open(self):
                opens["count"] += 1
                if opens["count"] == 2:
                    raise speech.SpeechError("マイクを開けません")
                if opens["count"] >= 3:
                    back.set()

            def read_frames(self, timeout_ms=200):
                time.sleep(0.01)
                if opens["count"] == 1:
                    self.failed = speech.mic_error_text(6)
                    return []
                return [_make_frame(3000)]

            def close(self):
                pass

        real_set_line = speech._set_line
        with unittest.mock.patch.object(speech, "_capture_factory", _LostCap), \
                unittest.mock.patch.object(speech, "start_prewarm", lambda c=None: None), \
                unittest.mock.patch.object(speech, "_set_line", lambda t: (lines.append(t), real_set_line(t))):
            try:
                speech.start_worker({})
                self.assertTrue(back.wait(timeout=4.0), f"opens={opens['count']}")
                time.sleep(0.05)
                self.assertEqual(speech._state["error"], "")
                self.assertTrue(speech._state["listening"])
            finally:
                speech.stop_worker()
        self.assertTrue(any("つなぎ直しています" in l for l in lines), lines)
        self.assertTrue(any("マイクにつなげません" in l for l in lines), lines)
        i = max(n for n, l in enumerate(lines) if "マイクにつなげません" in l)
        self.assertIn("聞いています…", lines[i + 1:])  # back to listening after the retry

    def test_dispatch_failure_is_shown_without_the_heard_text(self):
        def broken(text):
            raise RuntimeError("busy")
        with unittest.mock.patch.dict(speech._hooks, {"on_transcript": broken}), \
                unittest.mock.patch.object(speech.voice, "stop", lambda: None):
            speech._dispatch_active_text("ひみつの予定", {})
        self.assertEqual(speech._state["last_event"], "dispatch_failed")
        self.assertIn("送れなかった", speech._state["status_line"])
        self.assertNotIn("ひみつ", speech._state["status_line"] + speech._state["error"])


def _run_case(method_name):
    case = SpeechTest(method_name)
    case.setUp()
    try:
        getattr(case, method_name)()
    finally:
        case.tearDown()


def test_wake_and_hallucination_filters():
    _run_case("test_wake_and_hallucination_filters")


def test_echo_and_corrections():
    _run_case("test_echo_and_corrections")


def test_list_and_resolve_mics():
    _run_case("test_list_and_resolve_mics")


def test_vad_detects_utterance_and_builds_wav():
    _run_case("test_vad_detects_utterance_and_builds_wav")


def test_transcribe_and_handle_utterance_with_mock_server():
    _run_case("test_transcribe_and_handle_utterance_with_mock_server")


def test_winmm_read_frames_fifo_wraparound():
    _run_case("test_winmm_read_frames_fifo_wraparound")


def test_capture_loop_not_blocked_by_slow_transcription():
    _run_case("test_capture_loop_not_blocked_by_slow_transcription")


def test_update_local_triggers_prewarm_and_status_line():
    _run_case("test_update_local_triggers_prewarm_and_status_line")


def test_ensure_engine_stderr_log_and_gpu_timeout_fallback_to_cpu():
    _run_case("test_ensure_engine_stderr_log_and_gpu_timeout_fallback_to_cpu")


def test_ensure_engine_clears_stale_error_on_ready():
    _run_case("test_ensure_engine_clears_stale_error_on_ready")


def test_stale_prewarm_generation_does_not_overwrite_error():
    _run_case("test_stale_prewarm_generation_does_not_overwrite_error")


def test_alive_returns_fast_on_closed_port():
    _run_case("test_alive_returns_fast_on_closed_port")


def test_launch_engine_uses_normal_priority_on_windows():
    _run_case("test_launch_engine_uses_normal_priority_on_windows")


def test_vad_short_word_rescue_and_ambient_noise():
    _run_case("test_vad_short_word_rescue_and_ambient_noise")


def test_normalize_pcm_amplifies_quiet_without_clipping_and_keeps_silence():
    _run_case("test_normalize_pcm_amplifies_quiet_without_clipping_and_keeps_silence")


def test_two_stage_wake_and_oneshot_and_wake_wav_cue():
    _run_case("test_two_stage_wake_and_oneshot_and_wake_wav_cue")


if __name__ == "__main__":
    unittest.main()


def test_winmm_add_buffer_failure_stops_the_stream_once():
    _run_case("test_winmm_add_buffer_failure_stops_the_stream_once")


def test_lost_mic_is_shown_and_reopened_with_backoff():
    _run_case("test_lost_mic_is_shown_and_reopened_with_backoff")


def test_dispatch_failure_is_shown_without_the_heard_text():
    _run_case("test_dispatch_failure_is_shown_without_the_heard_text")
