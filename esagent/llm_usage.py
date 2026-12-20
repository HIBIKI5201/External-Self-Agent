"""Provider-agnostic LLM token usage & rate-limit 7-day cache (USG-1).

Python 3.12 standard library only. Stores measured token counts and 429/error events
in SQLite `llm_usage_events` (registered in `conversation_jobs.SCRATCH_TABLES`).
Includes pure-stdlib timezone fallbacks for Windows environments without `tzdata`.
"""
import datetime as dt
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import db

log = logging.getLogger("esagent.llm_usage")

DEFAULT_CACHE_DAYS = 7
DEFAULT_RESET_TZ = "America/Los_Angeles"
_JST_FIXED = dt.timezone(dt.timedelta(hours=9), name="JST")
_UTC = dt.timezone.utc


class _PacificFallbackTZ(dt.tzinfo):
    """US Pacific Time (PST UTC-8 / PDT UTC-7) fallback when Windows lacks `tzdata`.

    DST starts on the 2nd Sunday of March at 02:00 local (10:00 UTC) and ends on
    the 1st Sunday of November at 02:00 local (09:00 UTC).
    """

    @staticmethod
    def _nth_sunday(year: int, month: int, nth: int) -> dt.date:
        first = dt.date(year, month, 1)
        offset = (6 - first.weekday()) % 7
        return first + dt.timedelta(days=offset + (nth - 1) * 7)

    def _is_dst(self, d: dt.datetime | None) -> bool:
        if d is None:
            return False
        # Convert aware or naive local datetime into approximate UTC for boundary comparison.
        year = d.year
        dst_start_utc = dt.datetime.combine(self._nth_sunday(year, 3, 2), dt.time(10, 0), tzinfo=_UTC)
        dst_end_utc = dt.datetime.combine(self._nth_sunday(year, 11, 1), dt.time(9, 0), tzinfo=_UTC)
        if d.tzinfo is not None and d.tzinfo is not self:
            utc_dt = d.astimezone(_UTC)
            return dst_start_utc <= utc_dt < dst_end_utc
        # Local wall-clock comparison fallback
        naive = d.replace(tzinfo=None)
        start_local = dt.datetime.combine(self._nth_sunday(year, 3, 2), dt.time(2, 0))
        end_local = dt.datetime.combine(self._nth_sunday(year, 11, 1), dt.time(2, 0))
        return start_local <= naive < end_local

    def utcoffset(self, d: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(hours=-7 if self._is_dst(d) else -8)

    def dst(self, d: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(hours=1 if self._is_dst(d) else 0)

    def tzname(self, d: dt.datetime | None) -> str:
        return "PDT" if self._is_dst(d) else "PST"

    def fromutc(self, dt_utc: dt.datetime) -> dt.datetime:
        if dt_utc.tzinfo is not self:
            raise ValueError("dt.tzinfo is not self")
        utc_aware = dt_utc.replace(tzinfo=_UTC)
        offset = dt.timedelta(hours=-7 if self._is_dst(utc_aware) else -8)
        return (dt_utc + offset).replace(tzinfo=self)


_PACIFIC_FALLBACK = _PacificFallbackTZ()


def get_tz(tz_name: str | None = None) -> dt.tzinfo:
    """Resolve an IANA timezone name with pure-stdlib fallback for Windows."""
    name = str(tz_name or DEFAULT_RESET_TZ).strip() or DEFAULT_RESET_TZ
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        pass
    low = name.lower()
    if low in ("america/los_angeles", "us/pacific", "pst", "pdt", "pt"):
        return _PACIFIC_FALLBACK
    if low in ("asia/tokyo", "jst"):
        return _JST_FIXED
    if low in ("utc", "etc/utc", "gmt", "z"):
        return _UTC
    return _PACIFIC_FALLBACK


def _as_utc(now_utc: dt.datetime | None = None) -> dt.datetime:
    if now_utc is None:
        return dt.datetime.now(_UTC)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=_UTC)
    return now_utc.astimezone(_UTC)


def format_utc(ts: dt.datetime) -> str:
    return _as_utc(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def reset_date_for(now_utc: dt.datetime | None = None, reset_tz: str = DEFAULT_RESET_TZ) -> str:
    """Return YYYY-MM-DD date string in the configured reset timezone (default America/Los_Angeles)."""
    return _as_utc(now_utc).astimezone(get_tz(reset_tz)).strftime("%Y-%m-%d")


def jst_date_for(now_utc: dt.datetime | None = None) -> str:
    """Return YYYY-MM-DD date string in Asia/Tokyo (JST)."""
    return _as_utc(now_utc).astimezone(get_tz("Asia/Tokyo")).strftime("%Y-%m-%d")


def next_reset_seconds(now_utc: dt.datetime | None = None, reset_tz: str = DEFAULT_RESET_TZ) -> int:
    """Return seconds remaining until the next 00:00 in reset_tz."""
    utc_now = _as_utc(now_utc)
    tz = get_tz(reset_tz)
    local_now = utc_now.astimezone(tz)
    tomorrow = local_now.date() + dt.timedelta(days=1)
    # Build tomorrow 00:00 in target tz, then convert to UTC for exact DST-aware delta.
    next_midnight_local = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, 0, tzinfo=tz)
    delta = int((next_midnight_local.astimezone(_UTC) - utc_now).total_seconds())
    return max(0, delta)


def cache_days(cfg: dict | None = None) -> int:
    raw = (cfg or {}).get("usage_cache_days", DEFAULT_CACHE_DAYS) if isinstance(cfg, dict) else DEFAULT_CACHE_DAYS
    try:
        return max(1, min(30, int(raw)))
    except (TypeError, ValueError):
        return DEFAULT_CACHE_DAYS


def reset_tz_for(cfg: dict | None, provider: str, model: str) -> str:
    """Look up per-provider/model reset_tz from cfg['llm']['rate_limits'], defaulting to PT."""
    if not isinstance(cfg, dict):
        return DEFAULT_RESET_TZ
    llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    limits = llm_cfg.get("rate_limits") if isinstance(llm_cfg.get("rate_limits"), dict) else {}
    p_limits = limits.get(provider) if isinstance(limits.get(provider), dict) else {}
    m_limits = p_limits.get(model) if isinstance(p_limits.get(model), dict) else {}
    tz = str(m_limits.get("reset_tz") or "").strip()
    return tz or DEFAULT_RESET_TZ


def _int_field(usage, *names: str) -> int:
    for name in names:
        val = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if val is not None:
            try:
                return max(0, int(val))
            except (TypeError, ValueError):
                pass
    return 0


def record(
    provider: str,
    model: str,
    stage: str = "other",
    kind: str = "text",
    usage=None,
    elapsed_ms: int = 0,
    status: str = "ok",
    error_detail: str = "",
    request_id: str = "",
    reset_tz: str = DEFAULT_RESET_TZ,
    now_utc: dt.datetime | None = None,
) -> int:
    """Record one LLM request into `llm_usage_events`. Never raises so chat replies cannot break."""
    utc_now = _as_utc(now_utc)
    created_at = format_utc(utc_now)
    pt_date = reset_date_for(utc_now, reset_tz)
    jst_date = jst_date_for(utc_now)

    prompt_t = _int_field(usage, "prompt_tokens", "prompt_eval_count", "promptTokenCount", "input_tokens") if usage is not None else 0
    output_t = _int_field(usage, "output_tokens", "eval_count", "candidatesTokenCount") if usage is not None else 0
    thought_t = _int_field(usage, "thought_tokens", "thoughts_tokens", "thoughtsTokenCount") if usage is not None else 0
    cached_t = _int_field(usage, "cached_tokens", "cached", "cachedContentTokenCount") if usage is not None else 0
    total_t = _int_field(usage, "total_tokens", "totalTokenCount") if usage is not None else 0
    if total_t == 0:
        total_t = prompt_t + output_t + thought_t

    try:
        elapsed = max(0, int(elapsed_ms or 0))
    except (TypeError, ValueError):
        elapsed = 0

    detail = str(error_detail or "").strip()[:200]
    try:
        with db.connect() as con:
            cur = con.execute(
                "INSERT INTO llm_usage_events("
                "created_at, pt_date, jst_date, request_id, provider, model, stage, kind, "
                "prompt_tokens, output_tokens, thought_tokens, cached_tokens, total_tokens, "
                "elapsed_ms, status, error_detail"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    created_at,
                    pt_date,
                    jst_date,
                    str(request_id or ""),
                    str(provider or "gemini_cli"),
                    str(model or "auto"),
                    str(stage or "other"),
                    str(kind or "text"),
                    prompt_t,
                    output_t,
                    thought_t,
                    cached_t,
                    total_t,
                    elapsed,
                    str(status or "ok"),
                    detail,
                ),
            )
            return int(cur.lastrowid or 0)
    except Exception as e:
        log.warning("llm_usage.record failed: %s", e)
        return 0


def purge_old(cfg: dict | None = None, now_utc: dt.datetime | None = None) -> int:
    """Delete `llm_usage_events` older than `usage_cache_days` (default 7). Returns deleted count."""
    days = cache_days(cfg)
    cutoff = format_utc(_as_utc(now_utc) - dt.timedelta(days=days))
    try:
        with db.connect() as con:
            cur = con.execute("DELETE FROM llm_usage_events WHERE created_at < ?", (cutoff,))
            return int(cur.rowcount or 0)
    except Exception as e:
        log.warning("llm_usage.purge_old failed: %s", e)
        return 0
