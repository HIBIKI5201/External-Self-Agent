"""Count-only background keyboard & mouse activity tracker (Python stdlib only).

Privacy & safety rules:
- Never records which key was pressed (no keylogging, no window titles, no text).
- Avoids low-level hooks (SetWindowsHookEx) so antivirus tools do not flag EsAgent.
  Uses lightweight Win32 GetCursorPos / GetAsyncKeyState edge-detection polling on Windows,
  and becomes a clean no-op on non-Windows platforms.
- Flushes aggregated deltas to SQLite `input_daily` every FLUSH_SEC seconds (and on stop()).
- Contributes a capped daily XP bonus to `activity.stats()` so gaming/mouse-spam never
  inflates the focus level.
"""
import datetime as dt
import logging
import math
import sys
import threading
import time

import db

log = logging.getLogger("esagent.input_tracker")

POLL_SEC = 0.05       # 20 Hz sampling: responsive enough for typing, negligible CPU
FLUSH_SEC = 60.0      # flush deltas to SQLite once a minute
PX_PER_METER = 3780.0 # ~96 DPI approximation (96 px/in / 0.0254 m/in)

# Capped XP bonus formula:
# - 1,000 keys ~= 5 min (300 s) of focus
# - 500 clicks ~= 2 min (120 s) of focus
# - daily cap = 30 min (1,800 s) so games never inflate the level
KEYS_PER_BONUS_SEC = 1000.0 / 300.0
CLICKS_PER_BONUS_SEC = 500.0 / 120.0
MAX_DAILY_BONUS_SEC = 30 * 60

# Virtual-key codes scanned strictly for press-edge counting (never saved as key names).
_MOUSE_VKS = (0x01, 0x02, 0x04)  # LBUTTON, RBUTTON, MBUTTON
_KEY_VKS = tuple(
    [0x08, 0x09, 0x0D, 0x1B, 0x20]        # BS, Tab, Enter, Esc, Space
    + list(range(0x25, 0x2F))             # Arrows, Ins, Del, etc.
    + list(range(0x30, 0x3A))             # 0-9
    + list(range(0x41, 0x5B))             # A-Z
    + list(range(0x60, 0x70))             # Numpad
    + list(range(0x70, 0x7C))             # F1-F12
    + list(range(0xBA, 0xC1))             # OEM punct
    + list(range(0xDB, 0xDF))             # OEM brackets
)

_stop_event = threading.Event()
_thread = None
_lock = threading.Lock()
_pending = {"day": "", "keys": 0, "clicks": 0, "mouse_px": 0, "active_sec": 0}


def bonus_seconds(keys=0, clicks=0):
    """Return capped daily XP bonus seconds from key and click counts."""
    k = max(0, int(keys or 0))
    c = max(0, int(clicks or 0))
    raw = (k / KEYS_PER_BONUS_SEC) + (c / CLICKS_PER_BONUS_SEC)
    return min(MAX_DAILY_BONUS_SEC, int(round(raw)))


def add_delta(day, keys=0, clicks=0, mouse_px=0, active_sec=0):
    """Atomically accumulate count-only deltas for a YYYY-MM-DD day."""
    k = max(0, int(keys or 0))
    c = max(0, int(clicks or 0))
    m = max(0, int(mouse_px or 0))
    a = max(0, int(active_sec or 0))
    if not (k or c or m or a):
        return
    stamp = db.now()
    with db.connect() as con:
        con.execute(
            "INSERT INTO input_daily(day, keys, clicks, mouse_px, active_sec, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET "
            "keys = keys + excluded.keys, "
            "clicks = clicks + excluded.clicks, "
            "mouse_px = mouse_px + excluded.mouse_px, "
            "active_sec = active_sec + excluded.active_sec, "
            "updated_at = excluded.updated_at",
            (day, k, c, m, a, stamp),
        )


def daily_map():
    """Return {dt.date: {'keys', 'clicks', 'mouse_px', 'active_sec', 'bonus_seconds'}}."""
    out = {}
    try:
        with db.connect() as con:
            rows = con.execute(
                "SELECT day, keys, clicks, mouse_px, active_sec FROM input_daily"
            ).fetchall()
    except Exception:
        return out
    for r in rows:
        try:
            d = dt.date.fromisoformat(r["day"])
        except (TypeError, ValueError):
            continue
        k = int(r["keys"] or 0)
        c = int(r["clicks"] or 0)
        m = int(r["mouse_px"] or 0)
        a = int(r["active_sec"] or 0)
        out[d] = {
            "keys": k,
            "clicks": c,
            "mouse_px": m,
            "active_sec": a,
            "bonus_seconds": bonus_seconds(k, c),
        }
    return out


def _flush_pending():
    with _lock:
        day = _pending["day"]
        k, c, m, a = _pending["keys"], _pending["clicks"], _pending["mouse_px"], _pending["active_sec"]
        _pending["keys"] = _pending["clicks"] = _pending["mouse_px"] = _pending["active_sec"] = 0
    if day and (k or c or m or a):
        try:
            add_delta(day, keys=k, clicks=c, mouse_px=m, active_sec=a)
        except Exception as e:
            log.warning("input_tracker flush failed: %s", e)


def _live_pending_for(day_iso):
    with _lock:
        if _pending["day"] != day_iso:
            return {"keys": 0, "clicks": 0, "mouse_px": 0, "active_sec": 0}
        return {
            "keys": _pending["keys"],
            "clicks": _pending["clicks"],
            "mouse_px": _pending["mouse_px"],
            "active_sec": _pending["active_sec"],
        }


def stats(days=30, today=None):
    """Return today's input counts, distance in meters, bonus XP, and rolling day series."""
    today = today or dt.date.today()
    n = max(1, min(90, int(days or 30)))
    dm = daily_map()
    today_iso = today.isoformat()
    pend = _live_pending_for(today_iso)

    series = []
    for i in range(n - 1, -1, -1):
        d = today - dt.timedelta(days=i)
        row = dict(dm.get(d) or {"keys": 0, "clicks": 0, "mouse_px": 0, "active_sec": 0, "bonus_seconds": 0})
        if d == today and any(pend.values()):
            row["keys"] += pend["keys"]
            row["clicks"] += pend["clicks"]
            row["mouse_px"] += pend["mouse_px"]
            row["active_sec"] += pend["active_sec"]
            row["bonus_seconds"] = bonus_seconds(row["keys"], row["clicks"])
        row["date"] = d.isoformat()
        row["mouse_m"] = round(row["mouse_px"] / PX_PER_METER, 1)
        series.append(row)

    cur = series[-1]
    return {
        "today": cur,
        "days": series,
        "max_daily_bonus_sec": MAX_DAILY_BONUS_SEC,
        "enabled": _thread is not None and _thread.is_alive(),
    }


def _poll_loop():
    import ctypes

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32 = ctypes.windll.user32
    pt = POINT()
    prev_pos = None
    prev_down = set()
    last_flush = time.monotonic()
    last_active_sec = 0

    while not _stop_event.is_set():
        now_dt = dt.date.today().isoformat()
        now_mono = time.monotonic()
        saw_activity = False
        dk = dc = dm = 0

        if user32.GetCursorPos(ctypes.byref(pt)):
            cur = (pt.x, pt.y)
            if prev_pos is not None:
                dx = cur[0] - prev_pos[0]
                dy = cur[1] - prev_pos[1]
                dist = int(round(math.hypot(dx, dy)))
                if 0 < dist < 5000:  # ignore monitor-jump spikes
                    dm = dist
                    saw_activity = True
            prev_pos = cur

        for vk in _MOUSE_VKS:
            down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
            if down and vk not in prev_down:
                dc += 1
                prev_down.add(vk)
                saw_activity = True
            elif not down and vk in prev_down:
                prev_down.discard(vk)

        for vk in _KEY_VKS:
            down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
            if down and vk not in prev_down:
                dk += 1
                prev_down.add(vk)
                saw_activity = True
            elif not down and vk in prev_down:
                prev_down.discard(vk)

        sec_inc = 0
        if saw_activity:
            cur_sec = int(now_mono)
            if cur_sec != last_active_sec:
                sec_inc = 1
                last_active_sec = cur_sec

        if dk or dc or dm or sec_inc:
            with _lock:
                if _pending["day"] and _pending["day"] != now_dt:
                    flush_needed = True
                else:
                    flush_needed = False
                    _pending["day"] = now_dt
                    _pending["keys"] += dk
                    _pending["clicks"] += dc
                    _pending["mouse_px"] += dm
                    _pending["active_sec"] += sec_inc
            if flush_needed:
                _flush_pending()
                with _lock:
                    _pending["day"] = now_dt
                    _pending["keys"] += dk
                    _pending["clicks"] += dc
                    _pending["mouse_px"] += dm
                    _pending["active_sec"] += sec_inc

        if now_mono - last_flush >= FLUSH_SEC:
            _flush_pending()
            last_flush = now_mono

        _stop_event.wait(POLL_SEC)

    _flush_pending()


def start(cfg=None):
    """Start background count-only polling on Windows if enabled in config."""
    global _thread
    if cfg is not None and not cfg.get("input_tracking", True):
        return False
    if sys.platform != "win32":
        return False
    if _thread is not None and _thread.is_alive():
        return True
    _stop_event.clear()
    _thread = threading.Thread(target=_poll_loop, name="input-tracker", daemon=True)
    _thread.start()
    return True


def stop():
    """Stop polling and flush any remaining counts."""
    _stop_event.set()
    if _thread is not None and _thread.is_alive():
        _thread.join(timeout=2.0)
    _flush_pending()
