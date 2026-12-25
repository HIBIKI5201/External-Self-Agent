"""Es on the desktop: the black cat, always on top in a transparent window.

Sprites: Pet Cats Pack by LuizMelo (CC0), static/cat/pack. It follows the server's focus timer
and event feed, talks in a small bubble, opens the chat on click and has a right-click menu.
Started by server.py; only one instance runs.
"""
import ctypes
import json
import os
import random
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import care  # noqa: E402
import db  # noqa: E402
import pet_react  # noqa: E402
import winfocus  # noqa: E402

CFG = db.load_config()
BASE = f"http://127.0.0.1:{CFG['port']}"
SPRITES = os.path.join(HERE, "static", "cat", "pack")
STATE_FILE = os.path.join(db.DATA_DIR, "pet.json")

CAT = CFG.get("pet_cat", 2)              # 2 = black cat
SCALE = CFG.get("pet_scale", 3)          # cat is ~25px wide in a frame -> ~75px on screen
CROP = (8, 13, 40, 34)                   # the cat spans x11-36, y16-32 of each 50x50 frame
KEY = "#ff00fe"                          # this colour is made transparent
FX_H = 20                                # room above the cat for "z", "…", "♪"
RIM_COLOR = "#8b7cf6"                    # 1px lavender rim outline for black cat visibility (PET-2)
BUBBLE_BG = "#1c1c26"                    # dark-glass bubble background (PET-2)
BUBBLE_BORDER = "#3a3650"
BUBBLE_FG = "#f0eef8"
BUBBLE_BTN_BG = "#2e2a45"
BUBBLE_BTN_FG = "#d8d0ff"
BUBBLE_BTN_ACTIVE = "#403a61"
BUBBLE_ALPHA = 0.94


def compute_outline_pixels(opaque: set[tuple[int, int]], width: int, height: int) -> set[tuple[int, int]]:
    """Return 1px 4-connected rim coordinates around opaque pixels, clamped to [0, width) x [0, height)."""
    outline: set[tuple[int, int]] = set()
    for x, y in opaque:
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < width and 0 <= ny < height and (nx, ny) not in opaque:
                outline.add((nx, ny))
    return outline


def add_rim_outline(img, color: str = RIM_COLOR) -> int:
    """Draw a 1px rim outline around non-transparent pixels of a tk.PhotoImage in place."""
    w, h = img.width(), img.height()
    opaque: set[tuple[int, int]] = set()
    for y in range(h):
        for x in range(w):
            if not img.transparency_get(x, y):
                opaque.add((x, y))
    outline = compute_outline_pixels(opaque, w, h)
    for x, y in outline:
        img.put(color, (x, y))
    return len(outline)
MARGIN_BOTTOM = 6                        # keep a small gap above the taskbar (PET-1)
SNAP_BOTTOM_PX = 20                      # magnet-snap to the taskbar top within this distance
_MONITOR_DEFAULTTONEAREST = 2
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010

ANIMS = {  # frames per strip, ms per frame
    "Idle": (10, 120), "Sleeping1": (1, 1000), "Sleeping2": (1, 1000), "Laying": (8, 150),
    "Stretching": (13, 120), "Meow": (4, 150), "Sitting": (1, 1000), "Licking 1": (5, 180), "Itch": (2, 170),
    "Run": (8, 90),
}
MOOD_ANIM = {"idle": "Idle", "focus": "Sleeping1", "break": "Laying", "stretch": "Stretching",
             "thinking": "Sitting", "happy": "Meow", "talk": "Meow", "worried": "Itch", "sleep": "Sleeping2",
             "lick": "Licking 1", "itch": "Itch", "sit": "Sitting", **pet_react.REACT_ANIM}
MOOD_FX = {"focus": "z", "sleep": "💤", "thinking": "…", "happy": "♪", "talk": "♪", "worried": "!?", **pet_react.REACT_FX}
FIDGETS = ("lick", "itch", "sit", "lick")


def api(path, body=None, timeout=1.5):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", "X-EsAgent": "1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


class _RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]


def work_area(x=None, y=None, hwnd=None):
    """(left, top, right, bottom) of the monitor work area without the taskbar (multi-monitor aware)."""
    user32 = getattr(ctypes, "windll", None) and ctypes.windll.user32
    if user32 is not None:
        hmon = None
        try:
            if hwnd:
                hmon = user32.MonitorFromWindow(ctypes.c_void_p(int(hwnd)), _MONITOR_DEFAULTTONEAREST)
            elif x is not None and y is not None:
                pt = _POINT(int(x), int(y))
                hmon = user32.MonitorFromPoint(pt, _MONITOR_DEFAULTTONEAREST)
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                    rc = mi.rcWork
                    return rc.l, rc.t, rc.r, rc.b
        except Exception:
            pass
        rc = _RECT()
        user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rc), 0)
        return rc.l, rc.t, rc.r, rc.b
    return 0, 0, 1920, 1040


def clamp_to_work_area(x, y, w, h, area, margin_bottom=MARGIN_BOTTOM, snap_px=SNAP_BOTTOM_PX):
    """Clamp (x, y) into the monitor work area so the cat never hides behind the taskbar."""
    l, t, r, b = area
    max_x = max(l, r - w)
    max_y = max(t, b - h - margin_bottom)
    cx = min(max(l, int(x)), max_x)
    cy = min(max(t, int(y)), max_y)
    if snap_px > 0 and (max_y - cy) <= snap_px:
        cy = max_y
    return cx, cy


def ensure_topmost(hwnd):
    """Keep a window topmost without stealing focus (SWP_NOACTIVATE)."""
    user32 = getattr(ctypes, "windll", None) and ctypes.windll.user32
    if user32 is None or not hwnd:
        return False
    try:
        return bool(user32.SetWindowPos(
            ctypes.c_void_p(int(hwnd)),
            ctypes.c_void_p(_HWND_TOPMOST),
            0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        ))
    except Exception:
        return False


def poll_delay_ms(fails):
    """1 s between polls; after failures 2, 4, then 8 s (#285). A server that stalls for seconds got a
    new request every second from the cat, which then all failed together when it came back."""
    return 1000 * min(8, 2 ** fails) if fails else 1000


def hover_text(pomo):
    """The timer's state shown while the pointer is on the cat, or "" when idle (#189)."""
    if not pomo or pomo.get("mode", "idle") == "idle":
        return ""
    mins = int(pomo.get("remaining", 0) // 60) + 1
    what = "集中" if pomo["mode"] == "focus" else "休憩"
    paused = "（一時停止中）" if pomo.get("paused") else ""
    task = f"（{pomo['task']}）" if pomo.get("task") else ""
    return f"{what}{paused} あと{mins}分{task}"


def start_label(pomo):
    """The menu item that starts a focus session, with its length (#248): while idle, the server's
    remaining time is the configured focus_minutes."""
    secs = (pomo or {}).get("remaining") or 25 * 60
    return f"集中を始める（{max(1, round(secs / 60))}分）"


def perch_timer_text(pomo):
    """Compact mm:ss label for the perch mini-pedestal while a focus/break timer runs (PET-3)."""
    if not pomo or pomo.get("mode", "idle") == "idle":
        return ""
    secs = max(0, int(pomo.get("remaining", 0) or 0))
    mm, ss = divmod(secs, 60)
    tag = "集中" if pomo.get("mode") == "focus" else "休憩"
    pause = " ⏸" if pomo.get("paused") else ""
    return f"{tag} {mm:02d}:{ss:02d}{pause}"


def quick_actions_for(pomo):
    """Hover quick action buttons (label, action_id) based on current timer state (PET-3)."""
    mode = (pomo or {}).get("mode", "idle")
    if mode == "idle":
        return [("▶ 集中", "start"), ("💬", "chat"), ("♪", "bgm")]
    toggle_label = "▶" if pomo.get("paused") else "⏸"
    return [(toggle_label, "toggle"), ("⏹", "reset"), ("💬", "chat"), ("♪", "bgm")]


class Pet:
    _snooze_until = 0  # 「30分かくれる」: hidden until this time, whatever the chat window does (#251)

    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", KEY)
        self.root.config(bg=KEY)
        self.w = (CROP[2] - CROP[0]) * SCALE
        self.h = (CROP[3] - CROP[1]) * SCALE + FX_H
        self.canvas = tk.Canvas(self.root, width=self.w, height=self.h, bg=KEY, highlightthickness=0, cursor="hand2")
        self.canvas.pack()
        self.img = self.canvas.create_image(0, FX_H, anchor="nw")
        self.fx = self.canvas.create_text(self.w - 14, FX_H // 2 + 2, text="", fill="#9b83ff",
                                          font=("Segoe UI", 11, "bold"))
        self.cache, self.anim, self.frame = {}, "", 0
        self.mood, self.override, self.override_until = "idle", None, 0
        self.pomo, self.last_event, self.online, self.warned_day = {}, None, True, ""
        self.bubble, self.asking = None, False
        self.bubble_key = None
        self.voice = {}
        self.chat_on = True  # show chat replies in the bubble while the chat window is out of sight (#121)
        self.drag = None
        self.hovering, self.hearing = False, False  # pointer on the cat / the user talking to Es (#279)
        self._hidden = winfocus.chat_window_visible()
        self._place()
        self._bind()
        if not self._hidden:
            self.root.deiconify()
        self.root.after(500, self._visibility_tick)
        self.root.after(50, self._animate)
        self.root.after(200, self._poll)
        self.root.after(12000, self._fidget)
        self.root.after(1500, lambda: self.say(self._greeting(), kind="notice", source="clock"))
        self.care_kind = None
        self.root.after(care.delay_seconds() * 1000, self._care)

    # ---- placement ------------------------------------------------------------------
    def _visibility_tick(self):
        self._apply_visibility()
        if not self._hidden:
            self._ensure_topmost()
        self.root.after(500, self._visibility_tick)

    def _ensure_topmost(self):
        try:
            ensure_topmost(self.root.winfo_id())
            if self.bubble:
                ensure_topmost(self.bubble.winfo_id())
        except Exception:
            pass

    def _clamp_to_work_area(self, x=None, y=None, snap=True):
        w = getattr(self, "w", 0)
        h = getattr(self, "h", 0)
        if x is None:
            x = self.root.winfo_x()
        if y is None:
            y = self.root.winfo_y()
        area = work_area(x=x + w // 2, y=y + h // 2)
        return clamp_to_work_area(x, y, w, h, area, snap_px=SNAP_BOTTOM_PX if snap else 0)

    def _apply_visibility(self):
        """Hidden while the chat window is shown (#35) or while snoozed (#251); one place decides."""
        hidden = winfocus.chat_window_visible() or time.time() < self._snooze_until
        if hidden != self._hidden:
            self._hidden = hidden
            if hidden:
                self._close_bubble()
                self.root.withdraw()
            else:
                cx, cy = self._clamp_to_work_area()
                self.root.geometry(f"{self.w}x{self.h}+{cx}+{cy}")
                self.root.deiconify()
                self._ensure_topmost()

    def _place(self):
        try:
            pos = json.load(open(STATE_FILE, encoding="utf-8"))
            x, y = int(pos["x"]), int(pos["y"])
        except (OSError, ValueError, KeyError):
            l, t, r, b = work_area()
            x, y = r - self.w - 60, b - self.h - MARGIN_BOTTOM
        x, y = self._clamp_to_work_area(x, y, snap=True)
        self.root.geometry(f"{self.w}x{self.h}+{x}+{y}")

    def _save_pos(self):
        os.makedirs(db.DATA_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"x": self.root.winfo_x(), "y": self.root.winfo_y()}, f)

    # ---- sprites --------------------------------------------------------------------
    def _restyle(self, cat, scale):
        """Switch the cat or its size (admin page), keeping the bottom-right corner in place."""
        global CAT, SCALE
        right, bottom = self.root.winfo_x() + self.w, self.root.winfo_y() + self.h
        CAT, SCALE = cat, scale
        self.cache, self.anim = {}, ""
        self.w = (CROP[2] - CROP[0]) * SCALE
        self.h = (CROP[3] - CROP[1]) * SCALE + FX_H
        self.canvas.config(width=self.w, height=self.h)
        self.canvas.coords(self.fx, self.w - 14, FX_H // 2 + 2)
        cx, cy = self._clamp_to_work_area(right - self.w, bottom - self.h, snap=True)
        self.root.geometry(f"{self.w}x{self.h}+{cx}+{cy}")
        self._save_pos()

    def _frames(self, name):
        if name not in self.cache:
            strip = tk.PhotoImage(file=os.path.join(SPRITES, f"Cat-{CAT}", f"Cat-{CAT}-{name}.png"))
            frames = []
            rim_on = CFG.get("pet_rim_outline", True)
            for i in range(strip.width() // 50):
                f = tk.PhotoImage()
                f.tk.call(f, "copy", strip, "-from", i * 50 + CROP[0], CROP[1], i * 50 + CROP[2], CROP[3],
                          "-zoom", SCALE, SCALE)
                if rim_on:
                    add_rim_outline(f, color=RIM_COLOR)
                frames.append(f)
            self.cache[name] = frames
        return self.cache[name]

    def _current(self):
        if self.override and time.time() < self.override_until:
            if not (self.override in FIDGETS and self.mood != "idle"):
                return self.override
        return self.mood

    def _animate(self):
        flashing = bool(self.override and time.time() < self.override_until and self.override not in FIDGETS)
        mood = pet_react.choose(self._current(), dragging=bool(self.drag and self.drag[4]), flashing=flashing,
                                hovering=self.hovering, hearing=self.hearing)
        name = MOOD_ANIM.get(mood, "Idle")
        if name != self.anim:
            self.anim, self.frame = name, 0
        frames = self._frames(name)
        self.canvas.itemconfigure(self.img, image=frames[self.frame % len(frames)])
        self.canvas.itemconfigure(self.fx, text=MOOD_FX.get(mood, ""))
        self.frame += 1
        self.root.after(ANIMS[name][1], self._animate)

    def flash(self, mood, secs=3.0):
        self.override, self.override_until = mood, time.time() + secs

    def _fidget(self):
        if self.mood == "idle" and not (self.override and time.time() < self.override_until):
            self.flash(random.choice(FIDGETS), 2.4)
        self.root.after(random.randint(9000, 18000), self._fidget)

    # ---- speech bubble ------------------------------------------------------------------
    def say(self, text, buttons=None, secs=None, voice=True, key=None, kind="feedback", source="pet", ukey=None,
            record=True, on_click=None, wake_voice=True):
        if self._hidden:
            return  # the chat window owns companion speech while the desktop cat is hidden
        # Everything the cat says goes to the one utterance log (#139); an event's line carries its key
        # so the server, other windows and the cat record it only once. A chat reply is already saved,
        # and the timer's remaining time on hover is a display, not something Es said (#189).
        if record:
            body = {"text": text, "kind": kind, "source": source, **({"key": ukey} if ukey else {})}
            threading.Thread(target=lambda: self._quiet(lambda: api("/api/es/said", body)), daemon=True).start()
        if voice and self.voice.get("enabled"):
            self._speak(text, key, wake_voice)
        self._close_bubble()
        b = tk.Toplevel(self.root)
        b.overrideredirect(True)
        b.attributes("-topmost", True)
        try:
            b.attributes("-alpha", BUBBLE_ALPHA)
        except tk.TclError:
            pass
        self.bubble_key = ukey  # the question it asks, so an answer in the chat can take it down (#171)
        frame = tk.Frame(b, bg=BUBBLE_BG, highlightbackground=BUBBLE_BORDER, highlightthickness=1)
        frame.pack()
        tk.Label(frame, text=text, bg=BUBBLE_BG, fg=BUBBLE_FG, font=("Yu Gothic UI", 10), wraplength=230,
                 justify="left", padx=10, pady=6).pack(anchor="w")
        if buttons:
            row = tk.Frame(frame, bg=BUBBLE_BG)
            row.pack(anchor="w", padx=8, pady=(0, 6))
            for label, fn in buttons:
                tk.Button(row, text=label, font=("Yu Gothic UI", 9), relief="flat", bg=BUBBLE_BTN_BG, fg=BUBBLE_BTN_FG,
                          activebackground=BUBBLE_BTN_ACTIVE, activeforeground=BUBBLE_FG, padx=8,
                          command=lambda fn=fn: (self._close_bubble(), fn and fn())).pack(side="left", padx=2)
        b.update_idletasks()
        bw, bh = b.winfo_width(), b.winfo_height()
        w = getattr(self, "w", 0)
        h = getattr(self, "h", 0)
        l, t, r, _ = work_area(x=self.root.winfo_x() + w // 2, y=self.root.winfo_y() + h // 2)
        x = min(max(l, self.root.winfo_x() + w // 2 - bw // 2), r - bw)
        y = max(t, self.root.winfo_y() - bh - 2)
        b.geometry(f"+{x}+{y}")
        ensure_topmost(b.winfo_id())
        # A click anywhere on the bubble closes it, except on its buttons (#170): the toplevel is in every
        # child's bindtags, so it sees clicks on the text too, once; closing on a button's press destroyed
        # the bubble before the button's command could run.
        def click(e):
            if isinstance(e.widget, tk.Button):
                return
            self._close_bubble()
            if on_click:
                on_click()
        b.bind("<Button-1>", click)
        self.bubble, self.asking = b, bool(buttons)
        if not buttons:
            self.root.after(int((secs or max(4, len(text) * 0.16)) * 1000), lambda bb=b: self._close_bubble(bb))

    def _speak(self, text, key=None, wake=True):
        """Hand the line to the server's single voice player (#44); the cat never plays audio itself.
        wake=False: only if the VOICEVOX engine is already running (#284)."""
        body = {"text": text, **({"key": key} if key else {}), **({} if wake else {"wake": False})}
        threading.Thread(target=lambda: self._quiet(lambda: api("/api/voice/say", body)), daemon=True).start()

    @staticmethod
    def _quiet(fn):
        try:
            fn()
        except Exception:
            pass

    def _close_bubble(self, only=None):
        if self.bubble and (only is None or only is self.bubble):
            self.bubble.destroy()
            self.bubble, self.asking = None, False
            self.bubble_key = None

    # ---- server polling ----------------------------------------------------------------
    def _poll(self):
        try:
            st = api("/api/pet")
            if not st.get("enabled", True):  # switched off in the chat window
                self.root.destroy()
                return
            if (st.get("cat", CAT), st.get("scale", SCALE)) != (CAT, SCALE):
                self._restyle(st.get("cat", CAT), st.get("scale", SCALE))
            self.online = True
            self.pomo = st["pomo"]
            self.voice = st.get("voice") or {}
            self.chat_on = st.get("chat", True)
            self.mood = st["mood"]
            self.hearing = bool(st.get("hearing"))
            bedtime = st.get("bedtime")
            self.bedtime = tuple(bedtime) if isinstance(bedtime, list) and len(bedtime) == 2 else None
            if self.last_event is None:
                self.last_event = st["last_event"]  # don't replay what happened before we started
            for ev in api(f"/api/events?after={self.last_event}")["events"]:
                self.last_event = ev["id"]
                self._on_event(ev)
            today = time.strftime("%Y-%m-%d")
            if st["overdue"] and self.warned_day != today and self.mood == "idle":
                self.warned_day = today
                self.flash("worried", 6)
                self.say(f"「{st['overdue']}」の締切、過ぎちゃってるよ…", kind="notice", source="task")
            self._poll_fails = 0
        except Exception:
            self.online, self.mood, self.hearing = False, "sleep", False  # no server: nobody is heard
            self.bedtime = None  # nor a usual bedtime that may since have been removed
            self._poll_fails = getattr(self, "_poll_fails", 0) + 1
        self.root.after(poll_delay_ms(getattr(self, "_poll_fails", 0)), self._poll)

    def _on_event(self, ev):
        kind = ev["kind"]
        if kind == "focus_start":
            task = ev.get("task")
            self.say(f"「{task}」、いこう。となりで丸くなってるね。" if task else "集中タイム。となりで丸くなってるね。", secs=3.5,
                     kind="notice", source="timer", ukey=ev.get("key"),
                     voice=False)  # timer notices are read aloud by the server
        elif kind == "focus_end":
            self.flash("stretch", 1.7)
            if ev.get("leveled_up"):
                self.say(f"なかよし度が上がった！ Lv{ev['level']}「{ev['level_name']}」", secs=7, voice=False,
                         kind="notice", source="timer", ukey=ev.get("key"))
            elif ev.get("task_id"):
                tid = ev["task_id"]
                self.say(f"おつかれさま！{'長めに休もう。' if ev.get('long') else 'ひと休みしよ。'}\n「{ev['task']}」、終わった？",
                         buttons=[("終わった", lambda: self._done(tid)), ("まだ", lambda: self.say("了解。次の集中で進めよ。"))],
                         kind="question", source="timer", ukey=ev.get("key"),
                         voice=False)
            else:
                self.say("おつかれさま！ちょっと休憩しよ。", voice=False, kind="notice", source="timer", ukey=ev.get("key"))
        elif kind == "break_end":
            self.say("休憩おわり。次、いく？", buttons=[("集中する", self._start), ("あとで", None)], voice=False,
                     kind="question", source="timer", ukey=ev.get("key"))
        elif kind == "question_answered":  # answered in the chat or by voice: no second answer here (#171)
            if ev.get("question") and ev["question"] == getattr(self, "bubble_key", None):
                self._close_bubble()
        elif kind == "chat_reply":
            # The chat window is closed or minimised (otherwise the cat is hidden): show what was sent and how
            # Es answered, so a misheard voice message is noticed (#121). Reading aloud stays with the server.
            if not self.chat_on or getattr(self, "asking", False):
                return  # never cover a question that is waiting for a button
            mark = "🎙 " if ev.get("via") == "voice" else ""
            self.say(f"{mark}送信: {ev.get('said', '')}\nEs: {ev.get('reply', '')}", voice=False, record=False,
                     secs=max(6, len(ev.get("reply", "")) * 0.2), on_click=self._open_chat)
        elif kind == "day_prompt":  # #308: the same offer as in the chat, answered by its buttons
            if getattr(self, "asking", False):
                return
            offer_id = ev.get("offer_id")
            buttons = [(o["label"], (lambda o=o: self._choose(offer_id, o))) for o in ev.get("options") or []]
            self.say(ev.get("text") or "", buttons=buttons, kind="question", source="es", ukey=ev.get("key"),
                     voice=False)
        elif kind == "reminder":
            self.say(ev.get("text") or f"⏰ {ev.get('title', 'リマインダー')}", secs=12,
                     kind="notice", source="reminder", ukey=ev.get("key"), voice=False)
        elif kind == "ai_notify":
            self.say(ev.get("text") or "AI からのお知らせだよ。", secs=10,
                     kind="notice", source="system", ukey=ev.get("key"), voice=False)
        elif kind == "thinking_narration":
            if getattr(self, "asking", False):
                return
            self.say(ev.get("text") or "うーん…", secs=4, voice=False, record=False)
        elif kind == "chat_events":
            lines, key = ev.get("lines") or [], f"event:{ev['id']}"
            # The server chose and recorded the line (ev["text"]); the cat shows that same line.
            line, opts = ev.get("text") or "", {"key": key, "kind": "murmur", "source": "task", "ukey": ev.get("key")}
            if any(l.startswith("✔") for l in lines):
                self.flash("happy"); self.say(line or random.choice(["やったね！", "えらい！", "ひとつ片づいたね。"]), secs=3, **opts)
            elif any(l.startswith("→") for l in lines):
                self.flash("happy"); self.say(line or "Claude に頼んだよ。", secs=3, **opts)
            elif any(l.startswith("＋") for l in lines):
                self.flash("talk", 2); self.say(line or "メモしたよ。", secs=2.5, **opts)

    # ---- actions -------------------------------------------------------------------------
    def _safe(self, fn):
        try:
            return fn()
        except Exception:
            self.say("E.S. Agent のサーバーに届かなかった…", secs=3, voice=False)

    def _done(self, task_id):
        try:
            api(f"/api/tasks/{task_id}", {"status": "done"})
        except urllib.error.HTTPError as e:  # e.g. a read-only task (#182): say why instead of cheering
            try:
                reason = json.load(e)["error"]
            except Exception:
                reason = "完了にできなかった…"
            self.say(reason, secs=6, voice=False)
            return
        except Exception:
            self.say("E.S. Agent のサーバーに届かなかった…", secs=3, voice=False)
            return
        self.flash("happy"); self.say("やったね！えらい。", secs=3)

    def _start(self):
        self._safe(lambda: api("/api/pomo", {"action": "start"}))

    def _choose(self, offer_id, option):
        """A button of an offer shown on the cat: answered as if pressed in the chat (#308)."""
        def run():
            try:
                r = api("/api/chat", {"text": option["label"], "choice": {"offer_id": offer_id, "value": option["value"]}},
                        timeout=15)
                msg = r.get("reply") or ""
            except Exception:
                msg = "E.S. Agent のサーバーに届かなかった…"
            if msg:
                self.root.after(0, lambda: self.say(msg, secs=5, voice=False))
        threading.Thread(target=run, daemon=True).start()

    def _open_chat(self):
        """Bring the chat window forward if it is open; otherwise open it."""
        if winfocus.focus_chat_window():
            return
        subprocess.Popen([sys.executable, os.path.join(HERE, "launch.py")], cwd=db.ROOT)

    def _bgm_toggle(self):
        # Media control can take several seconds; keep the cat responsive.
        def run():
            try:
                sessions = api("/api/media", {"action": "status"}, timeout=50)["sessions"]
                if not sessions:
                    msg = "YouTube のウィンドウが見つからないよ。チャットの BGM 欄から開いてね。"
                else:
                    playing = any(s["status"] == "Playing" for s in sessions)
                    api("/api/media", {"action": "pause" if playing else "play"}, timeout=50)
                    msg = "BGM、止めたよ。" if playing else "BGM、流すね。"
            except Exception:
                msg = "BGM を操作できなかった…"
            self.root.after(0, lambda: self.say(msg, secs=3))
        threading.Thread(target=run, daemon=True).start()

    def _toggle_chat(self):
        self.chat_on = not self.chat_on
        self._safe(lambda: api("/api/pet/chat", {"enabled": self.chat_on}))

    def _disable(self):
        """Same as turning the switch off in the chat window."""
        try:
            api("/api/pet/enabled", {"enabled": False})
        except Exception:
            pass
        self.root.destroy()

    def _hide(self, minutes=30):
        # The visibility tick brings the cat back once the time is up and the chat window is not shown.
        self._snooze_until = time.time() + minutes * 60
        self._apply_visibility()

    def _run_quick_action(self, action_id):
        if action_id == "start":
            self._start()
        elif action_id == "toggle":
            self._safe(lambda: api("/api/pomo", {"action": "toggle"}))
        elif action_id == "reset":
            self._safe(lambda: api("/api/pomo", {"action": "reset"}))
        elif action_id == "chat":
            self._open_chat()
        elif action_id == "bgm":
            self._bgm_toggle()

    def _show_quick_bar(self):
        """Display a dark-glass hover quick action bar below/above the cat (PET-3)."""
        self._hide_quick_bar()
        bar = tk.Toplevel(self.root)
        bar.overrideredirect(True)
        bar.attributes("-topmost", True)
        try:
            bar.attributes("-alpha", BUBBLE_ALPHA)
        except tk.TclError:
            pass
        frame = tk.Frame(bar, bg=BUBBLE_BG, highlightbackground=BUBBLE_BORDER, highlightthickness=1)
        frame.pack()
        perch = perch_timer_text(self.pomo)
        if perch:
            tk.Label(frame, text=perch, bg=BUBBLE_BG, fg=RIM_COLOR, font=("Segoe UI", 8, "bold"), padx=5).pack(side="left")
        for label, act in quick_actions_for(self.pomo):
            tk.Button(
                frame, text=label, font=("Yu Gothic UI", 8), relief="flat",
                bg=BUBBLE_BTN_BG, fg=BUBBLE_BTN_FG, activebackground=BUBBLE_BTN_ACTIVE,
                padx=5, pady=1, command=lambda a=act: (self._hide_quick_bar(), self._run_quick_action(a)),
            ).pack(side="left", padx=1, pady=2)
        bar.update_idletasks()
        bw, bh = bar.winfo_width(), bar.winfo_height()
        w = getattr(self, "w", 0)
        h = getattr(self, "h", 0)
        l, t, r, b = work_area(x=self.root.winfo_x() + w // 2, y=self.root.winfo_y() + h // 2)
        x = min(max(l, self.root.winfo_x() + w // 2 - bw // 2), r - bw)
        y = self.root.winfo_y() + h + 2
        if y + bh > b:
            y = max(t, self.root.winfo_y() - bh - 2)
        bar.geometry(f"+{x}+{y}")
        ensure_topmost(bar.winfo_id())
        self._quick_bar = bar

    def _hide_quick_bar(self):
        bar = getattr(self, "_quick_bar", None)
        if bar:
            try:
                bar.destroy()
            except Exception:
                pass
            self._quick_bar = None

    def _menu(self, event):
        m = tk.Menu(self.root, tearoff=0, font=("Yu Gothic UI", 10))
        mode = self.pomo.get("mode", "idle")
        if mode == "idle":
            m.add_command(label=start_label(self.pomo), command=self._start)
        else:
            m.add_command(label="再開" if self.pomo.get("paused") else "一時停止",
                          command=lambda: self._safe(lambda: api("/api/pomo", {"action": "toggle"})))
            m.add_command(label="タイマーをリセット", command=lambda: self._safe(lambda: api("/api/pomo", {"action": "reset"})))
        m.add_separator()
        m.add_command(label="チャットを開く（ダブルクリックでも）", command=self._open_chat)
        m.add_command(label="BGM 再生 / 一時停止（YouTube ウィンドウ）", command=self._bgm_toggle)
        if self.voice.get("enabled"):
            m.add_command(label="読み上げを止める", command=lambda: self._safe(lambda: api("/api/voice/stop", {})))
        m.add_command(label=("✓ " if self.chat_on else "") + "会話を吹き出しに出す", command=self._toggle_chat)
        m.add_separator()
        m.add_command(label="30分かくれる", command=self._hide)
        m.add_command(label="デスクトップから消す（チャット画面の切り替えで戻せます）", command=self._disable)
        m.tk_popup(event.x_root, event.y_root)

    # ---- mouse -----------------------------------------------------------------------------
    def _bind(self):
        c = self.canvas
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._move)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Double-Button-1>", self._double)
        c.bind("<Button-3>", self._menu)
        c.bind("<Enter>", self._hover)
        c.bind("<Leave>", self._unhover)

    def _press(self, e):
        self.drag = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y(), False)

    def _move(self, e):
        if not self.drag:
            return
        x0, y0, wx, wy, _ = self.drag
        dx, dy = e.x_root - x0, e.y_root - y0
        if abs(dx) + abs(dy) > 3:
            self.drag = (x0, y0, wx, wy, True)
            self._close_bubble()
            self.root.geometry(f"+{wx + dx}+{wy + dy}")

    def _release(self, e):
        moved = self.drag and self.drag[4]
        self.drag = None
        if moved:
            if getattr(self, "root", None) is not None and hasattr(self, "w") and hasattr(self, "h"):
                cx, cy = self._clamp_to_work_area(snap=True)
                self.root.geometry(f"{self.w}x{self.h}+{cx}+{cy}")
                self._ensure_topmost()
            self._save_pos()
            self.flash("stretch", 1.6)  # put down: a stretch (#279)
        else:  # a single click is just a hello; double-click opens the chat
            self.flash("talk", 1.8)
            self.say(random.choice(["にゃ？", "なになに？", "にゃー"]), secs=1.5, kind="murmur")

    def _double(self, e):
        self.drag = None
        self._close_bubble()
        self._open_chat()

    def _hover(self, e):
        self.hovering = True
        text = hover_text(self.pomo)
        if self.bubble or not text:
            return
        self.say(text, secs=2.5, voice=False, record=False)

    def _unhover(self, e):
        self.hovering = False

    def _care(self):
        """A caring line every 15-25 minutes (#140), only while the focus timer is running and not
        paused (#345). A question on screen must not be covered, not while the user is away
        either (#284), and the voice is not worth starting a stopped VOICEVOX engine for."""
        self.root.after(care.delay_seconds() * 1000, self._care)
        focusing = self.pomo.get("mode") == "focus" and not self.pomo.get("paused")
        if not care.due(care.idle_seconds(), focusing, busy=bool(self.asking or self.bubble)):
            return
        now = time.localtime()
        self.care_kind, line = care.pick(now.tm_hour, self.care_kind,
                                         bedtime=getattr(self, "bedtime", None), minute=now.tm_min)
        self.say(line, kind="notice", source="care", wake_voice=False)

    @staticmethod
    def _greeting():
        h = time.localtime().tm_hour
        if 5 <= h < 11:
            return "おはよ。今日もとなりにいるね。"
        if 11 <= h < 17:
            return "ここにいるよ。何かあったら呼んでね。"
        if 17 <= h < 23:
            return "おつかれさま。あと少し、一緒にやる？"
        return "夜ふかし？ 無理しないでね。"

    def run(self):
        self.root.mainloop()


def main():
    # One cat only.
    ctypes.windll.kernel32.CreateMutexW(None, False, "EsAgentDesktopCat")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    Pet().run()


if __name__ == "__main__":
    main()
