"""Edge-independent resident local speech recognition (#341, AS-20).

Captures 16 kHz / 16-bit mono PCM directly from the Windows default microphone via winmm.dll
(ctypes, stdlib only), runs lightweight energy VAD, and transcribes utterances with a local
whisper.cpp HTTP server (whisper-server.exe). Works even when Edge / the chat window is closed.

Engine lifecycle mirrors esagent/voice.py: Es starts whisper-server on demand (GPU with automatic
CPU fallback), stops it after an idle timeout to free VRAM, and binds it to a Windows Job Object
so it never outlives the server. Audio stays in memory and is never written to disk.
"""
import atexit
import collections
import ctypes
import io
import json
import logging
import math
import os
import queue
import random
import re
import socket
import struct
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

import db
import voice

log = logging.getLogger("esagent")

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit signed PCM
FRAME_MS = 50
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 800 samples
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH      # 1600 bytes

DEFAULT_URL = "http://127.0.0.1:8178"
DEFAULT_DIR = os.path.join(db.DATA_DIR, "whisper")
DEFAULT_SERVER = os.path.join(DEFAULT_DIR, "whisper-server.exe")
DEFAULT_MODEL = os.path.join(DEFAULT_DIR, "ggml-large-v3-turbo-q5_0.bin")
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
NORMAL_PRIORITY_CLASS = 0x00000020
START_WAIT = 60         # seconds to wait for whisper-server startup

SETTINGS = {
    "backend": "edge",   # "local" or "edge"
    "mode": "off",       # "off", "wake", "active"
    "use_gpu": True,
    "mic_name": "",      # "" = Windows default (WAVE_MAPPER); else substring/exact winmm device name
}

# Common Whisper hallucinations on quiet/ambient Japanese audio
_HALLUCINATIONS = {
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございます",
    "チャンネル登録よろしくお願いします",
    "おやすみなさい",
    "お疲れ様でした",
    "ありがとうございました",
    "字幕",
    "音楽",
    "拍手",
    "笑",
}
_BRACKET_NOISE = re.compile(r"^\s*[\[\(（【♪♫].*[\]\)）】♪♫]\s*$")

_NORM_DROP = re.compile(r"[\s、。，．,.!！?？・「」『』（）()…ー〜~\"'“”]")
_WAKE_DROP = re.compile(r"[\s、。，．,.!！?？・「」『』（）()…〜~\"'“”]")
_WAKE_PREFIX = r"(?:ねえねえ|ねぇねぇ|ねえ|ねぇ|ねー|おい|ちょっと|あの|もしもし|なあ|なぁ)"
_WAKE_CORE_STRICT = r"(?:es|えす|エス|s|いーえす|イーエス|えっす|エッス|えーす|エース)"
_WAKE_CORE_CALLED = r"(?:es|えす|エス|s|いーえす|イーエス|えっす|エッス|えーす|エース|です|デス|いえす|イエス|いぇす|イェス|あす|明日|あした|やす|ヤス)"
_WAKE_RE = re.compile(rf"^(?:{_WAKE_PREFIX})?{_WAKE_CORE_STRICT}(?:さん|ちゃん)?$")
_WAKE_CALLED_RE = re.compile(rf"^{_WAKE_PREFIX}{_WAKE_CORE_CALLED}(?:さん|ちゃん)?$")
_WAKE_ONESHOT_RE = re.compile(
    rf"^\s*(?:(?:{_WAKE_PREFIX}\s*)?{_WAKE_CORE_STRICT}|{_WAKE_PREFIX}\s*{_WAKE_CORE_CALLED})"
    r"(?:さん|ちゃん)?[\s、,，。．!！?？:：]+(.+?)\s*$",
    re.IGNORECASE,
)
DEFAULT_WHISPER_PROMPT = "Es（エス）への呼びかけ。ねえEs、おいEs、エス。日本語の日常会話・開発作業のメモ。"
AUDIO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "audio")
WAKE_CUES = (
    ("wake_1.wav", "なあに？"),
    ("wake_2.wav", "ん？"),
    ("wake_3.wav", "呼んだ？"),
)
SLEEP_CUE_FILE = "sleep.wav"
_ES_CALLED = re.compile(
    r"(^|[^A-Za-z0-9Ａ-Ｚａ-ｚ０-９])(おい|ねえ|ねぇ|ねー)\s*[SＳ](?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９])"
)
_ES_NAME = re.compile(
    r"(^|[^A-Za-z0-9Ａ-Ｚａ-ｚ０-９])(?<!より)(?<![かとや・])[SＳ]"
    r"(?=\s*(?:が|って|さん|ちゃん|に聞|は(?:どう|なんで|何|今))|、?聞こえ)"
)


# ---- pure text & audio helpers --------------------------------------------------------------

def norm(text):
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _NORM_DROP.sub("", s)


def _grams(s):
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


def is_echo(heard, es_lines):
    """True when `heard` overlaps Es's own recent VOICEVOX speech (same rule as listen.js)."""
    h = norm(heard)
    if not h:
        return True
    for line in es_lines or []:
        l = norm(line)
        if not l:
            continue
        if len(h) < 4:
            if h == l:
                return True
            continue
        if h in l:
            return True
        hg = _grams(h)
        if not hg:
            continue
        lg = _grams(l)
        if sum(1 for g in hg if g in lg) / len(hg) >= 0.5:
            return True
    return False


def _wake_norm(text):
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _WAKE_DROP.sub("", s)


def is_wake_call(text):
    """2-stage standalone wake check: strict alone, tolerant after callout prefix ('ねえです', 'おいイエス')."""
    n = _wake_norm(text)
    return bool(n) and bool(_WAKE_RE.match(n) or _WAKE_CALLED_RE.match(n))


def split_wake_oneshot(text):
    """If text starts with a wake call + separator + body ('Es、今日の予定は？'), return body else ''."""
    s = str(text or "").strip()
    m = _WAKE_ONESHOT_RE.match(s)
    if not m:
        return ""
    return m.group(1).strip()


def is_hallucination(text):
    s = str(text or "").strip()
    if not s or _BRACKET_NOISE.match(s):
        return True
    return norm(s) in _HALLUCINATIONS


def fix_heard(text, table=None):
    out = str(text or "")
    for word, heard_list in (table or {}).items():
        for h in heard_list or []:
            if not h:
                continue
            out = re.sub(re.escape(h) + r"(?![0-9０-９])", word, out)
    out = _ES_CALLED.sub(lambda m: f"{m.group(1)}{m.group(2)}Es", out)
    return _ES_NAME.sub(lambda m: f"{m.group(1)}Es", out)


def pcm_db(frame_bytes):
    """RMS level in dBFS for 16-bit signed little-endian PCM bytes."""
    n = len(frame_bytes) // 2
    if n <= 0:
        return -100.0
    samples = struct.unpack(f"<{n}h", frame_bytes[:n * 2])
    mean_sq = sum(s * s for s in samples) / (n * 32768.0 * 32768.0)
    return 10.0 * math.log10(mean_sq + 1e-12)


def normalize_pcm(pcm_bytes, target_db=-3.0, max_gain_db=18.0, quiet_threshold_db=-20.0):
    """Peak-normalize quiet 16-bit mono PCM toward target_db without clipping; silence stays silent."""
    n = len(pcm_bytes) // 2
    if n <= 0:
        return pcm_bytes
    samples = struct.unpack(f"<{n}h", pcm_bytes[:n * 2])
    peak = max(abs(s) for s in samples)
    if peak == 0:
        return pcm_bytes
    peak_db = 20.0 * math.log10(peak / 32768.0)
    if peak_db >= quiet_threshold_db:
        return pcm_bytes
    gain_db = min(float(max_gain_db), float(target_db) - peak_db)
    if gain_db <= 0.0:
        return pcm_bytes
    gain = 10.0 ** (gain_db / 20.0)
    scaled = [max(-32768, min(32767, int(round(s * gain)))) for s in samples]
    return struct.pack(f"<{n}h", *scaled)


def downsample_48k_to_16k(pcm_bytes):
    """Downsample 48 kHz 16-bit mono PCM to 16 kHz via 3-sample box average (stdlib only, MIC-3)."""
    n = len(pcm_bytes) // 2
    out_n = n // 3
    if out_n <= 0:
        return b""
    samples = struct.unpack(f"<{out_n * 3}h", pcm_bytes[:out_n * 6])
    down = [(samples[i] + samples[i + 1] + samples[i + 2]) // 3 for i in range(0, out_n * 3, 3)]
    return struct.pack(f"<{out_n}h", *down)


def pcm_to_wav(pcm_bytes, sample_rate=SAMPLE_RATE):
    """Wrap raw 16-bit mono PCM in an in-memory WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class EnergyVad:
    """Adaptive-floor energy VAD operating on 50 ms PCM frames (MIC-2 tuned).

    Keeps a short pre-roll ring buffer so the start of 'Es' is never clipped.
    feed(frame_bytes) returns (event, payload):
      - ('start', None)  when speech begins
      - ('end', pcm)     when a complete utterance ends
      - (None, None)     otherwise
    """

    def __init__(
        self,
        silence_ms=900,
        min_speech_ms=250,
        max_speech_ms=15000,
        pre_roll_ms=300,
        margin_db=8.5,
        min_db=-55.0,
        floor_max_db=-32.0,
        onset_frames=2,
        min_loud_frames=3,
    ):
        self.silence_frames = max(4, int(silence_ms // FRAME_MS))
        self.min_frames = max(2, int(min_speech_ms // FRAME_MS))
        self.max_frames = max(20, int(max_speech_ms // FRAME_MS))
        self.pre_roll = collections.deque(maxlen=max(1, int(pre_roll_ms // FRAME_MS)))
        self.margin_db = float(margin_db)
        self.min_db = float(min_db)
        self.floor_max_db = float(floor_max_db)
        self.onset_frames = max(1, int(onset_frames))
        self.min_loud_frames = max(1, int(min_loud_frames))
        self.floor = -60.0
        self.loud = 0
        self.loud_total = 0
        self.still = 0
        self.active = False
        self.chunks = []

    def reset(self):
        self.loud = 0
        self.loud_total = 0
        self.still = 0
        self.active = False
        self.chunks = []
        self.pre_roll.clear()

    def feed(self, frame_bytes):
        db_val = pcm_db(frame_bytes)
        speaking = db_val > self.floor + self.margin_db and db_val > self.min_db
        if not self.active:
            self.floor = min(self.floor_max_db, 0.98 * self.floor + 0.02 * db_val)
            self.pre_roll.append(frame_bytes)
            if speaking:
                self.loud += 1
                if self.loud >= self.onset_frames:
                    self.active = True
                    self.still = 0
                    self.loud_total = self.loud
                    self.chunks = list(self.pre_roll)
                    return "start", None
            else:
                self.loud = 0
            return None, None

        self.chunks.append(frame_bytes)
        if speaking:
            self.still = 0
            self.loud_total += 1
        else:
            self.still += 1

        if len(self.chunks) >= self.max_frames:
            # Too long (likely BGM or continuous noise): adapt floor and drop.
            self.floor = min(self.floor_max_db, db_val - 3.0)
            self.reset()
            return None, None

        if self.still >= self.silence_frames:
            # Trim trailing silence except 2 frames for clean word endings
            keep = max(0, len(self.chunks) - max(0, self.still - 2))
            speech_frames = keep - len(self.pre_roll)
            loud_total = self.loud_total
            pcm = b"".join(self.chunks[:keep])
            self.reset()
            if (loud_total >= self.min_loud_frames or speech_frames >= self.min_frames) and pcm:
                return "end", pcm
        return None, None


# ---- Windows winmm.dll microphone capture ---------------------------------------------------

class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", ctypes.c_uint32),
        ("dwBytesRecorded", ctypes.c_uint32),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint32),
        ("dwLoops", ctypes.c_uint32),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class _WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", ctypes.c_uint16),
        ("wPid", ctypes.c_uint16),
        ("vDriverVersion", ctypes.c_uint32),
        ("szPname", ctypes.c_wchar * 32),
        ("dwFormats", ctypes.c_uint32),
        ("wChannels", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
    ]


def list_mics():
    """Return available Windows waveIn input devices as [{"id": int, "name": str}]."""
    out = [{"id": -1, "name": "Windows 既定のマイク"}]
    if os.name != "nt":
        return out
    try:
        winmm = ctypes.windll.winmm
        count = int(winmm.waveInGetNumDevs())
        for idx in range(count):
            caps = _WAVEINCAPSW()
            if winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                name = caps.szPname.strip()
                if name:
                    out.append({"id": idx, "name": name})
    except Exception:
        pass
    return out


def resolve_mic(mic_name=""):
    """Resolve a saved mic name to (device_id, display_name). Falls back to WAVE_MAPPER (-1)."""
    want = str(mic_name or "").strip()
    mics = list_mics()
    if want:
        for m in mics:
            if m["id"] >= 0 and m["name"] == want:
                return m["id"], m["name"]
        for m in mics:
            if m["id"] >= 0 and want.lower() in m["name"].lower():
                return m["id"], m["name"]
    # Device 0 is Windows default waveIn device when WAVE_MAPPER is used; show its name if available
    for m in mics:
        if m["id"] == 0:
            return -1, f"既定（{m['name']}）"
    return -1, "Windows 既定のマイク"


def default_mic_name():
    """Name of the Windows default audio input device (best-effort)."""
    _, name = resolve_mic("")
    return name


_MM_ERRORS = {2: "マイクが見つかりません", 4: "マイクを別のアプリが使っています", 5: "マイクの接続が切れました",
              6: "マイクのドライバーが応答しません（抜かれた・無効にされた可能性）", 7: "メモリが足りません"}


def mic_error_text(code):
    """A short Japanese reason for a winmm error code, for the screen (#353)."""
    return f"{_MM_ERRORS.get(code, 'マイクからの録音が止まりました')}（winmm error {code}）"


class WinMMCapture:
    """16 kHz / 16-bit mono microphone stream using winmm.dll waveIn* API."""

    _WAVE_MAPPER = 0xFFFFFFFF
    _WAVE_FORMAT_PCM = 1
    _CALLBACK_EVENT = 0x00050000
    _WHDR_DONE = 0x00000001

    def __init__(self, num_buffers=6, device_id=-1):
        self.num_buffers = num_buffers
        self.device_id = self._WAVE_MAPPER if device_id is None or int(device_id) < 0 else int(device_id)
        self._winmm = ctypes.windll.winmm
        self._k32 = ctypes.windll.kernel32
        self._hwi = ctypes.c_void_p()
        self._event = None
        self._buffers = []
        self._headers = []
        self._next_idx = 0
        self._closed = False
        self._capture_rate = SAMPLE_RATE
        self.failed = None  # why the stream stopped (a buffer could not be handed back), or None (#353)

    def open(self):
        self._next_idx = 0
        self._closed = False
        self.failed = None
        self._k32.CreateEventW.restype = ctypes.c_void_p
        self._event = self._k32.CreateEventW(None, False, False, None)
        if not self._event:
            raise SpeechError("マイク待機イベントを作成できませんでした。")
        res = -1
        for rate in (SAMPLE_RATE, 48000):
            fmt = _WAVEFORMATEX(
                wFormatTag=self._WAVE_FORMAT_PCM,
                nChannels=CHANNELS,
                nSamplesPerSec=rate,
                nAvgBytesPerSec=rate * CHANNELS * SAMPLE_WIDTH,
                nBlockAlign=CHANNELS * SAMPLE_WIDTH,
                wBitsPerSample=SAMPLE_WIDTH * 8,
                cbSize=0,
            )
            res = self._winmm.waveInOpen(
                ctypes.byref(self._hwi),
                ctypes.c_uint32(self.device_id),
                ctypes.byref(fmt),
                ctypes.c_void_p(self._event),
                0,
                ctypes.c_uint32(self._CALLBACK_EVENT),
            )
            if res == 0:
                self._capture_rate = rate
                if rate != SAMPLE_RATE:
                    log.info("speech: opened mic at %d Hz (48k->16k downsample fallback)", rate)
                break
        if res != 0:
            self.close()
            raise SpeechError(f"マイクを開けませんでした（winmm error {res}）。Windows の入力デバイスを確認してください。")

        buf_bytes = FRAME_BYTES * (self._capture_rate // SAMPLE_RATE)
        for idx in range(self.num_buffers):
            buf = ctypes.create_string_buffer(buf_bytes)
            hdr = _WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
            hdr.dwBufferLength = buf_bytes
            res = self._winmm.waveInPrepareHeader(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if res != 0:
                self.close()
                raise SpeechError(f"マイクバッファを準備できませんでした（winmm error {res}）。")
            res = self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if res != 0:
                self.close()
                raise SpeechError(f"マイクバッファを登録できませんでした（winmm error {res}）。")
            self._buffers.append(buf)
            self._headers.append(hdr)

        res = self._winmm.waveInStart(self._hwi)
        if res != 0:
            self.close()
            raise SpeechError(f"録音を開始できませんでした（winmm error {res}）。")

    def read_frames(self, timeout_ms=200):
        """Wait for completed buffers and return raw 16 kHz PCM byte chunks in strict FIFO order."""
        if self._closed or not self._event:
            return []
        self._k32.WaitForSingleObject(ctypes.c_void_p(self._event), ctypes.c_uint32(timeout_ms))
        n = len(self._headers)
        if n == 0:
            return []
        out = []
        for _ in range(n):
            idx = self._next_idx
            hdr = self._headers[idx]
            if not (hdr.dwFlags & self._WHDR_DONE):
                break
            buf = self._buffers[idx]
            if hdr.dwBytesRecorded > 0:
                raw = buf.raw[:hdr.dwBytesRecorded]
                if getattr(self, "_capture_rate", SAMPLE_RATE) == 48000:
                    raw = downsample_48k_to_16k(raw)
                if raw:
                    out.append(raw)
            hdr.dwBytesRecorded = 0
            hdr.dwFlags &= ~self._WHDR_DONE
            if not self._closed:
                res = self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                if res != 0:
                    # The device is gone or the handle broke (err=6: no driver, e.g. the mic was unplugged).
                    # Every later buffer fails the same way, so say it once and let the loop reopen (#353).
                    self._next_idx = (idx + 1) % n
                    self.failed = mic_error_text(res)
                    log.warning("speech: waveInAddBuffer failed (err=%s, idx=%s); mic stream stopped", res, idx)
                    return out
            self._next_idx = (idx + 1) % n
        return out

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._hwi.value:
            try:
                self._winmm.waveInStop(self._hwi)
                self._winmm.waveInReset(self._hwi)
                for hdr in self._headers:
                    self._winmm.waveInUnprepareHeader(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self._winmm.waveInClose(self._hwi)
            except Exception:
                pass
            self._hwi = ctypes.c_void_p()
        if self._event:
            try:
                self._k32.CloseHandle(ctypes.c_void_p(self._event))
            except Exception:
                pass
            self._event = None
        self._buffers.clear()
        self._headers.clear()


# ---- whisper-server engine management -------------------------------------------------------

class SpeechError(Exception):
    pass


_lock = threading.RLock()
_engine_lock = threading.Lock()
_pending_lock = threading.Lock()
_proc = None
_stderr_file = None
_job = None
_worker = None
_transcribe_worker = None
_prewarm_worker = None
_utterance_q = None
_stop_evt = threading.Event()
_cfg_ref = None
_hooks = {"on_transcript": None, "on_event": None}
_capture_factory = WinMMCapture
_worker_gen = 0
_pending_wake_until = 0.0
_active_since = 0.0
UTTERANCE_QUEUE_MAX = 4
SILENCE_DB_THRESHOLD = -99.0
SILENCE_REOPEN_FRAMES = 60  # 3.0s at 50ms/frame (MIC-3)
_state = {
    "engine": "off",       # off | starting | ready | missing | error
    "device": "",          # gpu | cpu | ""
    "mic": "",
    "error": "",
    "status_line": "",
    "last_text": "",
    "last_speech": 0.0,
    "pending_wake": False,
    "listening": False,
    "input_db": -100.0,
    "floor_db": -60.0,
    "vad_active": False,
    "last_event": "",
}
_input_mask_until = 0.0
_wake_echo_lines = collections.deque(maxlen=6)  # (timestamp, phrase)
_wav_player = None  # overridable hook for tests


def server_path(cfg):
    p = (cfg or {}).get("whisper_server_path") or ""
    if p:
        return p
    for candidate in (
        DEFAULT_SERVER,
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "whisper.cpp", "whisper-server.exe"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return DEFAULT_SERVER


def model_path(cfg):
    p = (cfg or {}).get("whisper_model_path") or ""
    if p:
        return p
    return DEFAULT_MODEL


def installed(cfg):
    sp = server_path(cfg)
    mp = model_path(cfg)
    return {
        "server": os.path.isfile(sp),
        "model": os.path.isfile(mp),
        "server_path": sp,
        "model_path": mp,
    }


def _whisper_url(cfg):
    return ((cfg or {}).get("whisper_url") or DEFAULT_URL).rstrip("/")


def promote_process_priority(handle=None):
    """Raise CPU, memory, and I/O priority from Scheduled Task defaults (Priority=7 -> Normal)."""
    if os.name != "nt":
        return
    try:
        k32 = ctypes.windll.kernel32
        nt = ctypes.windll.ntdll
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        nt.NtSetInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        target = ctypes.c_void_p(handle) if handle is not None else k32.GetCurrentProcess()
        k32.SetPriorityClass(target, NORMAL_PRIORITY_CLASS)

        class _MEMORY_PRIORITY_INFORMATION(ctypes.Structure):
            _fields_ = [("MemoryPriority", ctypes.c_ulong)]

        mem = _MEMORY_PRIORITY_INFORMATION(5)  # MEMORY_PRIORITY_NORMAL
        k32.SetProcessInformation(target, 0, ctypes.byref(mem), ctypes.sizeof(mem))
        io_prio = ctypes.c_ulong(2)  # IoPriorityNormal
        nt.NtSetInformationProcess(target, 33, ctypes.byref(io_prio), 4)
    except Exception:
        pass


def _alive(url, timeout=0.5):
    u = urllib.parse.urlparse(url)
    host = u.hostname or "127.0.0.1"
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=min(0.3, timeout)):
            pass
    except Exception:
        return False
    for path in ("/health", "/"):
        try:
            req = urllib.request.Request(url + path, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception:
            continue
    return False


def _bind_to_us(proc):
    global _job
    if os.name != "nt":
        return
    try:
        k32 = ctypes.windll.kernel32
        if _job is None:
            class BASIC(ctypes.Structure):
                _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", ctypes.c_uint32),
                            ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", ctypes.c_uint32),
                            ("f", ctypes.c_size_t), ("g", ctypes.c_uint32), ("h", ctypes.c_uint32)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("basic", BASIC), ("io", ctypes.c_uint64 * 6), ("p", ctypes.c_size_t * 4)]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            job = k32.CreateJobObjectW(None, None)
            info = EXTENDED()
            info.basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not job or not k32.SetInformationJobObject(ctypes.c_void_p(job), 9, ctypes.byref(info),
                                                          ctypes.sizeof(info)):
                raise OSError("job object")
            _job = job
        if not k32.AssignProcessToJobObject(ctypes.c_void_p(_job), ctypes.c_void_p(int(proc._handle))):
            raise OSError("assign")
    except Exception:
        log.warning("speech: could not tie whisper-server to job object; stopped on exit instead")


def _stderr_log_path():
    return os.path.join(os.path.dirname(db.DB_PATH), "whisper-server.log")


def _close_stderr():
    global _stderr_file
    if _stderr_file is not None:
        try:
            _stderr_file.close()
        except Exception:
            pass
        _stderr_file = None


def _read_stderr_tail(max_lines=10):
    path = _stderr_log_path()
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [line.rstrip("\r\n") for line in f if line.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _cpu_threads(cfg):
    val = (cfg or {}).get("whisper_threads")
    if val:
        try:
            return max(1, int(val))
        except (TypeError, ValueError):
            pass
    return max(1, min(8, (os.cpu_count() or 4) // 2))


def _launch_engine(cfg, gpu):
    global _proc, _stderr_file
    sp = server_path(cfg)
    mp = model_path(cfg)
    url = _whisper_url(cfg)
    u = urllib.parse.urlparse(url)
    host = u.hostname or "127.0.0.1"
    port = str(u.port or 8178)
    cmd = [
        sp,
        "-m", mp,
        "--host", host,
        "--port", port,
        "-l", "ja",
    ]
    if not gpu:
        cmd.extend(["--no-gpu", "-t", str(_cpu_threads(cfg))])
    log.info("speech: starting whisper-server (%s): %s", "GPU" if gpu else "CPU", sp)
    _close_stderr()
    log_path = _stderr_log_path()
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        mode = "wb" if os.path.isfile(log_path) and os.path.getsize(log_path) > 256 * 1024 else "ab"
        _stderr_file = open(log_path, mode)
        _stderr_file.write(f"--- whisper-server ({'GPU' if gpu else 'CPU'}) ---\n".encode("utf-8"))
        _stderr_file.flush()
    except Exception:
        _close_stderr()
    try:
        _proc = subprocess.Popen(
            cmd,
            cwd=os.path.dirname(sp),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=_stderr_file if _stderr_file is not None else subprocess.DEVNULL,
            creationflags=(NO_WINDOW | NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0,
        )
    except Exception:
        _close_stderr()
        raise
    _bind_to_us(_proc)
    if os.name == "nt" and getattr(_proc, "_handle", None):
        promote_process_priority(int(_proc._handle))
    _state.update(device="gpu" if gpu else "cpu", last_speech=time.time())


def _notify_engine_ready():
    line = _state.get("status_line") or ""
    if not line or line.startswith("音声認識エンジン"):
        mode = settings()["mode"]
        if mode == "wake":
            _set_line("「Es」待機中…（準備完了）")
        elif mode == "active":
            _set_line("聞いています…（準備完了）")


def ensure_engine(cfg, gen=None):
    """Return whisper-server URL, starting the local server if needed."""
    url = _whisper_url(cfg)
    if _state.get("engine") == "ready" and _alive(url):
        _state["error"] = ""
        return url
    with _engine_lock:
        if _stop_evt.is_set() or (gen is not None and gen != _worker_gen):
            raise SpeechError("音声認識が停止されました。")
        if _alive(url):
            _state["engine"] = "ready"
            _state["error"] = ""
            return url
        inst = installed(cfg)
        if not inst["server"]:
            _state["engine"] = "missing"
            raise SpeechError(f"whisper-server.exe が見つかりません（{inst['server_path']}）。tools/setup_whisper.ps1 を実行してください。")
        if not inst["model"]:
            _state["engine"] = "missing"
            raise SpeechError(f"Whisper モデルが見つかりません（{inst['model_path']}）。tools/setup_whisper.ps1 を実行してください。")

        s = settings()
        trying_gpu = bool(s.get("use_gpu", cfg.get("whisper_use_gpu", True)))
        _state["engine"] = "starting"
        _set_line("音声認識エンジンを起動中…（初回は数秒かかります）")
        with _lock:
            if _proc is None or _proc.poll() is not None:
                _launch_engine(cfg, trying_gpu)
        deadline = time.time() + START_WAIT
        while True:
            if _stop_evt.is_set() or (gen is not None and gen != _worker_gen):
                raise SpeechError("音声認識が停止されました。")
            if _alive(url):
                _state["engine"] = "ready"
                _state["error"] = ""
                _notify_engine_ready()
                return url
            with _lock:
                dead = _proc is not None and _proc.poll() is not None
            timed_out = time.time() >= deadline
            if dead or timed_out:
                _close_stderr()
                tail = _read_stderr_tail()
                if trying_gpu:
                    if tail:
                        log.warning("speech: whisper-server GPU stderr:\n%s", tail)
                    log.warning(
                        "speech: whisper-server %s on GPU; falling back to CPU",
                        "timed out" if timed_out else "failed",
                    )
                    if timed_out:
                        stop_engine()
                    trying_gpu = False
                    with _lock:
                        if _proc is None or _proc.poll() is not None:
                            _launch_engine(cfg, False)
                    _state["engine"] = "starting"
                    deadline = time.time() + START_WAIT
                    continue
                if tail:
                    log.warning("speech: whisper-server CPU stderr:\n%s", tail)
                if timed_out:
                    stop_engine()
                _state["engine"] = "error"
                raise SpeechError(
                    "whisper-server の起動がタイムアウトしました。"
                    if timed_out
                    else "whisper-server が起動直後に終了しました。"
                )
            time.sleep(min(0.4, max(0.05, deadline - time.time())))


def stop_engine():
    """Stop the whisper-server process started by Es (frees VRAM)."""
    global _proc
    with _lock:
        proc, _proc = _proc, None
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
    _close_stderr()
    if proc:
        _state.update(engine="off", device="")
        log.info("speech: stopped whisper-server (VRAM released)")


atexit.register(stop_engine)


def transcribe_wav(wav_bytes, cfg, timeout=30):
    """Send in-memory WAV bytes to local whisper-server /inference and return text."""
    url = ensure_engine(cfg)
    boundary = f"----EsAgentSpeech{uuid.uuid4().hex}"
    parts = []

    def add_field(name, value):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("language", "ja")
    add_field("response_format", "json")
    add_field("temperature", "0.0")
    prompt = str((cfg or {}).get("whisper_prompt", DEFAULT_WHISPER_PROMPT) or "").strip()
    if prompt:
        add_field("prompt", prompt)
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
    )
    parts.append(wav_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        url + "/inference",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise SpeechError(f"whisper-server への送信に失敗しました（{type(e).__name__}）。") from e

    _state["last_speech"] = time.time()
    try:
        data = json.loads(raw)
        return str(data.get("text") or "").strip()
    except json.JSONDecodeError:
        return raw.strip()


# ---- settings & status ----------------------------------------------------------------------

def settings():
    try:
        saved = json.loads(db.get_setting("speech") or "{}")
    except Exception:
        saved = {}
    return {**SETTINGS, **{k: saved[k] for k in SETTINGS if k in saved}}


def status(cfg=None):
    cfg = cfg if cfg is not None else (_cfg_ref or {})
    s = settings()
    inst = installed(cfg)
    return {
        **s,
        "engine": _state["engine"],
        "device": _state["device"],
        "mic": _state["mic"],
        "mics": list_mics(),
        "error": _state["error"],
        "status_line": _state["status_line"],
        "last_text": _state["last_text"],
        "pending_wake": _state["pending_wake"],
        "listening": _state["listening"],
        "input_db": round(float(_state["input_db"]), 1),
        "floor_db": round(float(_state["floor_db"]), 1),
        "vad_active": bool(_state["vad_active"]),
        "last_event": _state["last_event"],
        "installed": inst,
        "ready": inst["server"] and inst["model"],
    }


def _emit(kind, **payload):
    cb = _hooks.get("on_event")
    if cb:
        try:
            cb(kind, payload)
        except Exception:
            log.exception("speech: event hook failed")


def _set_line(text):
    _state["status_line"] = text
    _emit("speech", status_line=text, mode=settings()["mode"], pending_wake=_state["pending_wake"])


def configure(cfg, on_transcript=None, on_event=None):
    global _cfg_ref
    _cfg_ref = cfg
    if on_transcript is not None:
        _hooks["on_transcript"] = on_transcript
    if on_event is not None:
        _hooks["on_event"] = on_event


def update(cfg, backend=None, mode=None, use_gpu=None, mic_name=None):
    global _cfg_ref
    _cfg_ref = cfg
    s = settings()
    prev_gpu = s["use_gpu"]
    prev_mic = s["mic_name"]
    if backend in ("local", "edge"):
        s["backend"] = backend
    if mode in ("off", "wake", "active"):
        s["mode"] = mode
    if use_gpu is not None:
        s["use_gpu"] = bool(use_gpu)
    if mic_name is not None:
        s["mic_name"] = str(mic_name).strip()
    db.set_setting("speech", json.dumps(s))

    if use_gpu is not None and s["use_gpu"] != prev_gpu:
        stop_engine()

    if s["backend"] == "local" and s["mode"] in ("wake", "active"):
        if mic_name is not None and s["mic_name"] != prev_mic:
            stop_worker()  # reopen capture stream on the newly selected microphone
        _state["error"] = ""
        _state["pending_wake"] = False
        _set_line("「Es」待機中…" if s["mode"] == "wake" else "聞いています…")
        start_worker(cfg)
    else:
        stop_worker()
        if s["backend"] != "local" or s["mode"] == "off":
            stop_engine()
        _state.update(pending_wake=False, error="", status_line="")
    return status(cfg)


# ---- resident capture + VAD + wake/active state machine -------------------------------------

def _prewarm_engine(cfg, gen=None):
    if _stop_evt.is_set() or (gen is not None and gen != _worker_gen):
        return
    try:
        ensure_engine(cfg, gen=gen)
    except Exception as e:
        if not _stop_evt.is_set() and (gen is None or gen == _worker_gen):
            _state["error"] = str(e)
            _set_line(str(e))
            log.warning("speech: prewarm failed: %s", e)


def start_prewarm(cfg=None):
    global _prewarm_worker, _cfg_ref
    if cfg is not None:
        _cfg_ref = cfg
    with _lock:
        if _state.get("engine") == "ready":
            return
        if _prewarm_worker and _prewarm_worker.is_alive():
            return
        gen = _worker_gen
        _prewarm_worker = threading.Thread(
            target=_prewarm_engine,
            args=(_cfg_ref or {}, gen),
            name="speech-prewarm",
            daemon=True,
        )
        _prewarm_worker.start()


def start_worker(cfg=None):
    global _worker, _transcribe_worker, _utterance_q, _cfg_ref, _worker_gen
    if cfg is not None:
        _cfg_ref = cfg
    with _lock:
        _stop_evt.clear()
        _worker_gen += 1
        if _utterance_q is None:
            _utterance_q = queue.Queue(maxsize=UTTERANCE_QUEUE_MAX)
        if not (_worker and _worker.is_alive()):
            _worker = threading.Thread(target=_loop, args=(_cfg_ref or {},), name="speech-local", daemon=True)
            _worker.start()
        if not (_transcribe_worker and _transcribe_worker.is_alive()):
            _transcribe_worker = threading.Thread(
                target=_transcribe_loop,
                args=(_utterance_q,),
                name="speech-transcribe",
                daemon=True,
            )
            _transcribe_worker.start()
    start_prewarm(_cfg_ref or {})


def stop_worker():
    global _worker, _transcribe_worker, _prewarm_worker, _utterance_q, _worker_gen
    _stop_evt.set()
    with _lock:
        _worker_gen += 1
        w, _worker = _worker, None
        tw, _transcribe_worker = _transcribe_worker, None
        pw, _prewarm_worker = _prewarm_worker, None
        q, _utterance_q = _utterance_q, None
    if q is not None:
        try:
            q.put_nowait(None)
        except queue.Full:
            try:
                q.get_nowait()
                q.put_nowait(None)
            except Exception:
                pass
    cur = threading.current_thread()
    for t in (w, tw, pw):
        if t and t.is_alive() and t is not cur:
            t.join(timeout=2.0)
    _clear_pending()
    _state["listening"] = False


def start(cfg, on_transcript=None, on_event=None):
    """Server startup entry point: resumes local listening if saved in DB."""
    configure(cfg, on_transcript=on_transcript, on_event=on_event)
    s = settings()
    if s["backend"] == "local" and s["mode"] in ("wake", "active"):
        start_worker(cfg)


def _switch_mode(new_mode):
    s = settings()
    if s["mode"] != new_mode:
        s["mode"] = new_mode
        db.set_setting("speech", json.dumps(s))
    return s


def _get_pending():
    with _pending_lock:
        return _pending_wake_until


def _set_pending(until):
    global _pending_wake_until
    with _pending_lock:
        _pending_wake_until = float(until or 0.0)


def _clear_pending():
    global _pending_wake_until
    with _pending_lock:
        _pending_wake_until = 0.0


def _enqueue_utterance(pcm, cfg, wake_delay_s):
    q = _utterance_q
    if q is None:
        return
    item = (pcm, cfg, wake_delay_s)
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        log.warning("speech: utterance queue full; dropped oldest")
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


def _transcribe_loop(q):
    global _active_since
    while not _stop_evt.is_set():
        try:
            item = q.get(timeout=0.2)
        except queue.Empty:
            continue
        if item is None:
            break
        pcm, cfg, wake_delay_s = item
        _handle_utterance(pcm, cfg, wake_delay_s, _set_pending)
        _active_since = time.time()


def _play_wav_async(path):
    if _wav_player is not None:
        _wav_player(path)
        return True
    if not path or not os.path.isfile(path):
        return False
    if os.name == "nt":
        try:
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            return True
        except Exception as e:
            log.debug("speech: winsound playback failed: %s", e)
    return False


def _recent_wake_echoes(max_age=6.0):
    cutoff = time.time() - max_age
    return [phrase for ts, phrase in list(_wake_echo_lines) if ts >= cutoff]


def play_wake_cue(cfg=None):
    """Play a pre-recorded wake WAV immediately without starting VOICEVOX, masking mic echo."""
    global _input_mask_until
    available = [(os.path.join(AUDIO_DIR, fn), phrase) for fn, phrase in WAKE_CUES if os.path.isfile(os.path.join(AUDIO_DIR, fn))]
    if available:
        path, phrase = random.choice(available)
        _play_wav_async(path)
    else:
        path, phrase = "", "なあに？"
    mask_ms = int((cfg or {}).get("listen_wake_mask_ms", 400))
    mask_s = max(0.0, min(2.0, mask_ms / 1000.0))
    _input_mask_until = time.time() + mask_s
    _wake_echo_lines.append((time.time(), phrase))
    return path, phrase


def play_sleep_cue(cfg=None):
    """Optionally play a short cue when returning from active to wake standby."""
    if not (cfg or {}).get("listen_sleep_cue", True):
        return False
    path = os.path.join(AUDIO_DIR, SLEEP_CUE_FILE)
    return _play_wav_async(path)


MIC_RETRY_MAX_S = 30.0


def _open_capture(dev_id):
    cap = _capture_factory(device_id=dev_id) if _capture_factory is WinMMCapture else _capture_factory()
    cap.open()
    return cap


def _idle_line():
    return "聞いています…" if settings()["mode"] == "active" else "「Es」待機中…"


def _recover_mic(cap, dev_id, reason):
    """The stream stopped (device lost, buffers refused): show it and reopen with a growing wait.
    Returns the new capture, or None when listening was stopped meanwhile (#353)."""
    try:
        cap.close()
    except Exception:
        pass
    _state["error"] = reason
    _state["last_event"] = "mic_lost"
    _set_line(f"{reason}。つなぎ直しています…")
    wait, tries = 1.0, 0
    while not _stop_evt.is_set():
        tries += 1
        try:
            new = _open_capture(dev_id)
        except Exception as e:
            if tries == 1:
                log.warning("speech: mic reopen failed: %s; retrying up to every %.0fs", e, MIC_RETRY_MAX_S)
            _state["error"] = str(e)
            _set_line(f"マイクにつなげません（{e}）。マイクを確かめてね。{int(wait)} 秒後にもう一度試します")
            if _stop_evt.wait(wait):
                break
            wait = min(MIC_RETRY_MAX_S, wait * 2)
            continue
        _state["error"] = ""
        _state["last_event"] = "mic_reopened"
        _set_line(_idle_line())
        log.info("speech: mic reopened after %d attempt(s)", tries)
        return new
    return None


def _loop(cfg):
    global _active_since
    vad = EnergyVad(
        silence_ms=min(1000, int(cfg.get("listen_silence_ms", 1200))),
        margin_db=float(cfg.get("listen_vad_margin_db", 8.5)),
        min_db=float(cfg.get("listen_vad_min_db", -55.0)),
        floor_max_db=float(cfg.get("listen_vad_floor_max_db", -32.0)),
    )
    wake_delay_s = max(0.3, int(cfg.get("listen_wake_delay_ms", 1500)) / 1000.0)
    wake_idle_s = max(0.0, int(cfg.get("listen_wake_idle_ms", 60000)) / 1000.0)
    idle_vram_s = max(60.0, float(cfg.get("whisper_idle_minutes", 15)) * 60.0)

    _clear_pending()
    _active_since = time.time()
    # Keep track of whether the user originally wanted wake standby so idle returns to wake
    return_to_wake = settings()["mode"] == "wake"

    dev_id, dev_name = resolve_mic(settings().get("mic_name", ""))
    try:
        cap = _open_capture(dev_id)
    except Exception as e:
        _state["error"] = str(e)
        _state["listening"] = False
        _set_line(str(e))
        log.warning("speech: mic open failed: %s", e)
        return

    _state["mic"] = dev_name
    _state["listening"] = True
    _state["error"] = ""
    _state["last_event"] = "started"
    debug_log = bool(cfg.get("speech_debug_log", False))
    silent_frames = 0
    silence_limit = max(1, int(cfg.get("speech_silence_reopen_frames", SILENCE_REOPEN_FRAMES)))
    log.info("speech: local capture started (mic=%s)", _state["mic"] or "default")

    try:
        while not _stop_evt.is_set():
            s = settings()
            if s["backend"] != "local" or s["mode"] == "off":
                break
            mode = s["mode"]
            if mode == "wake":
                return_to_wake = True

            now = time.time()
            # 1) Confirm pending wake after false-trigger delay if silence held
            pending = _get_pending()
            if pending and now >= pending:
                _clear_pending()
                _state["pending_wake"] = False
                if mode == "wake":
                    _switch_mode("active")
                    _active_since = now
                    _, cue_text = play_wake_cue(cfg)
                    vad.reset()
                    _state["last_event"] = "wake_confirmed"
                    _set_line("聞いています…")
                    _emit("pet_say", text=cue_text)
                    log.info("speech: wake confirmed -> active")

            # 2) Auto-return from active to wake after idle timeout
            if mode == "active" and return_to_wake and wake_idle_s > 0 and (now - _active_since) >= wake_idle_s:
                _switch_mode("wake")
                play_sleep_cue(cfg)
                _state["last_event"] = "idle_sleep"
                _set_line("「Es」待機中…")
                log.info("speech: active idle -> wake")

            # 3) Release whisper-server VRAM after long silence
            if _proc is not None and _state["last_speech"] and (now - _state["last_speech"]) >= idle_vram_s:
                stop_engine()

            frames = cap.read_frames(timeout_ms=150)
            failed = getattr(cap, "failed", None)
            if failed and not frames:
                vad.reset()
                cap = _recover_mic(cap, dev_id, failed)
                if cap is None:
                    break
                continue
            for frame in frames:
                if _stop_evt.is_set():
                    break
                if time.time() < _input_mask_until:
                    continue
                db_val = pcm_db(frame)
                _state["input_db"] = db_val
                if db_val <= SILENCE_DB_THRESHOLD:
                    silent_frames += 1
                    if silent_frames >= silence_limit:
                        silent_frames = 0
                        _state["last_event"] = "silence_reopen"
                        _set_line("マイク入力が無音のため再接続しています…")
                        log.warning("speech: 3s continuous silence (<= %.1f dBFS); reopening mic", SILENCE_DB_THRESHOLD)
                        try:
                            cap.close()
                            cap = _open_capture(dev_id)
                            vad.reset()
                        except Exception as e:
                            cap = _recover_mic(cap, dev_id, str(e))
                            if cap is None:
                                return
                        break
                else:
                    silent_frames = 0
                ev, pcm = vad.feed(frame)
                _state["floor_db"] = vad.floor
                _state["vad_active"] = vad.active
                if ev == "start":
                    _state["last_event"] = "vad_start"
                    if debug_log:
                        log.info("speech[diag]: vad_start db=%.1f floor=%.1f", db_val, vad.floor)
                    if _get_pending():
                        # Another word followed "Es" during delay -> cancel wake!
                        _clear_pending()
                        _state["pending_wake"] = False
                        _state["last_event"] = "wake_cancelled"
                        _set_line("「Es」待機中…（別の言葉が続いたためキャンセル）")
                        log.info("speech: pending wake cancelled by continued speech")
                    if settings()["mode"] == "active":
                        _active_since = time.time()
                        _emit("pet_hearing")
                elif ev == "end" and pcm:
                    _state["last_event"] = "vad_end"
                    if debug_log:
                        log.info("speech[diag]: vad_end bytes=%d floor=%.1f", len(pcm), vad.floor)
                    _active_since = time.time()
                    _enqueue_utterance(pcm, cfg, wake_delay_s)
    finally:
        if cap is not None:
            cap.close()
        _state["listening"] = False
        _state["vad_active"] = False
        _state["pending_wake"] = False
        _clear_pending()
        log.info("speech: local capture stopped")


def _dispatch_active_text(text, cfg):
    voice.stop()
    fixed = fix_heard(text, voice.listen_corrections(cfg))
    _set_line(f"送信：{fixed}")
    cb = _hooks.get("on_transcript")
    if cb:
        try:
            cb(fixed)
        except Exception:
            log.exception("speech: on_transcript failed")
            report_dispatch_failure()
            return
    if settings()["mode"] == "active":
        _set_line("聞いています…")


def report_dispatch_failure(reason=""):
    """What was heard could not reach the chat: say so instead of failing silently (#353).
    The heard text is not repeated here or in the log."""
    _state["error"] = "聞き取った言葉をチャットに送れませんでした" + (f"（{reason}）" if reason else "")
    _state["last_event"] = "dispatch_failed"
    _set_line("聞き取った言葉を送れなかったよ。もう一度話しかけるか、チャットに入力してね")


def _handle_utterance(pcm, cfg, wake_delay_s, schedule_wake):
    """Transcribe one VAD utterance and route it through wake/echo/chat logic."""
    mode = settings()["mode"]
    try:
        wav = pcm_to_wav(normalize_pcm(pcm))
        text = transcribe_wav(wav, cfg)
    except Exception as e:
        _state["error"] = str(e)
        _set_line(str(e))
        log.warning("speech: transcribe failed: %s", e)
        return

    _state["error"] = ""
    if not text or is_hallucination(text):
        return
    if is_echo(text, list(voice.recent_lines() or []) + _recent_wake_echoes()):
        log.debug("speech: dropped echo: %s", text)
        return

    _state["last_text"] = text
    if mode == "wake":
        oneshot = split_wake_oneshot(text)
        if oneshot:
            _clear_pending()
            _state["pending_wake"] = False
            _switch_mode("active")
            _dispatch_active_text(oneshot, cfg)
            return
        if is_wake_call(text):
            _state["pending_wake"] = True
            _set_line(f"「Es」を検知… {wake_delay_s:.1f} 秒後に会話モードにします（別の言葉が続くとキャンセル）")
            schedule_wake(time.time() + wake_delay_s)
        else:
            _set_line("「Es」待機中…")
        return

    # Active mode: barge-in stop VOICEVOX, apply corrections, dispatch to chat
    _dispatch_active_text(text, cfg)
