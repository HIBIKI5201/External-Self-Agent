"""Immediate filler speech & thinking-stage narration (SPD-2).

Pure Python 3.12 stdlib. Never writes to `messages` or any `DURABLE_TABLES`:
narration stays strictly in memory (`conversation_state` + `events` + optional
ephemeral VOICEVOX with `wake=False` so cold VOICEVOX is never started just for a filler).
"""
import random
import threading

import conversation_state
import events
import voice

DEFAULT_DELAY_MS = 900

STAGE_NARRATIONS = {
    "判断中": ("うーん、ちょっと考えてるね…", "えっと、確認してみるね…", "ちょっと待っててね…"),
    "タスクを更新中": ("タスクを整理してるよ…", "タスクを更新してるね…"),
    "タスクを作成中": ("タスクをまとめてるよ…",),
    "返事を考え中": ("返事をまとめてるね…", "うまく言葉にしてるよ…"),
    "覚えています": ("メモに控えてるよ…",),
    "調査中": ("資料を調べてるよ…", "関連する情報を探してるね…"),
    "カレンダー確認中": ("予定を確認してるよ…",),
    "メール確認中": ("メールを確認してるよ…",),
    "ドライブ検索中": ("ドライブを探してるよ…",),
}


def pick_narration(stage: str = "判断中") -> str:
    choices = STAGE_NARRATIONS.get(stage)
    if choices:
        return random.choice(choices)
    if stage:
        return f"{stage}…"
    return "ちょっと考えてるね…"


def emit_narration(text: str, stage: str = "", cfg: dict | None = None, speak_voice: bool = False, voice_fn=None) -> str:
    """Publish an ephemeral thinking narration to conversation_state, events, and optional VOICEVOX (wake=False)."""
    line = str(text or "").strip()
    if not line:
        return ""
    conversation_state.set_narration(line, stage=stage)
    events.thinking_narration(line, stage=stage)
    if speak_voice and (cfg or {}).get("filler_voice_enabled", True):
        fn = voice_fn or voice.speak
        try:
            fn(line, cfg or {}, wake=False)
        except TypeError:
            try:
                fn(line, cfg or {})
            except Exception:
                pass
        except Exception:
            pass
    return line


class FillerTimer:
    """Fires a short filler narration if the model hasn't produced its first chunk within `delay_ms`."""

    def __init__(self, cfg=None, *, speak_voice: bool = False, delay_ms: int | None = None, on_fire=None, voice_fn=None):
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.enabled = bool(self.cfg.get("filler_enabled", True))
        raw_ms = self.cfg.get("filler_delay_ms", DEFAULT_DELAY_MS) if delay_ms is None else delay_ms
        try:
            self.delay_s = max(0.02, float(raw_ms) / 1000.0)
        except (TypeError, ValueError):
            self.delay_s = DEFAULT_DELAY_MS / 1000.0
        self.speak_voice = bool(speak_voice)
        self._on_fire = on_fire
        self._voice_fn = voice_fn
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._cancelled = False
        self._fired = False
        self._stage = "判断中"
        self._last_emitted_stage = ""

    def start(self, stage: str = "判断中"):
        if not self.enabled:
            return
        with self._lock:
            if self._cancelled or self._timer is not None:
                return
            self._stage = stage or "判断中"
            t = threading.Timer(self.delay_s, self._fire)
            t.daemon = True
            self._timer = t
            t.start()

    def _fire(self):
        with self._lock:
            if self._cancelled or self._fired:
                return
            self._fired = True
            stage = self._stage
            self._last_emitted_stage = stage
        line = pick_narration(stage)
        emit_narration(line, stage=stage, cfg=self.cfg, speak_voice=self.speak_voice, voice_fn=self._voice_fn)
        if self._on_fire:
            try:
                self._on_fire(line, stage)
            except Exception:
                pass

    def update_stage(self, stage: str, detail: str = ""):
        """Track stage transitions; once filler has fired, narrate meaningful new stages."""
        if not stage:
            return
        emit_now = False
        with self._lock:
            if self._cancelled:
                return
            self._stage = stage
            if self._fired and stage != self._last_emitted_stage:
                self._last_emitted_stage = stage
                emit_now = True
        if emit_now:
            line = detail.strip() if detail and len(detail.strip()) <= 40 else pick_narration(stage)
            emit_narration(line, stage=stage, cfg=self.cfg, speak_voice=False, voice_fn=self._voice_fn)

    def cancel(self):
        with self._lock:
            self._cancelled = True
            t, self._timer = self._timer, None
        if t is not None:
            t.cancel()

    @property
    def fired(self) -> bool:
        with self._lock:
            return self._fired
