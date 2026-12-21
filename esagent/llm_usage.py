"""Provider-agnostic LLM token usage & rate-limit 7-day cache (USG-1).

Python 3.12 standard library only. Stores measured token counts and 429/error events
in SQLite `llm_usage_events` (registered in `conversation_jobs.SCRATCH_TABLES`).
Includes pure-stdlib timezone fallbacks for Windows environments without `tzdata`.
"""
import csv
import datetime as dt
import io
import json
import logging
import os
import tempfile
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


DEFAULT_RATE_LIMITS: dict[str, dict[str, dict]] = {
    "gemini_cli": {
        "auto": {"rpd": 1000, "rpm": 60, "tpm": 250000, "reset_tz": DEFAULT_RESET_TZ, "warn_pct": 80},
        "gemini-2.5-flash": {"rpd": 1000, "rpm": 60, "tpm": 250000, "reset_tz": DEFAULT_RESET_TZ, "warn_pct": 80},
        "gemini-2.5-pro": {"rpd": 100, "rpm": 5, "tpm": 250000, "reset_tz": DEFAULT_RESET_TZ, "warn_pct": 80},
    }
}


def get_rate_limits(cfg: dict | None = None) -> dict[str, dict[str, dict]]:
    """Return merged rate_limits map (defaults overlaid with cfg['llm']['rate_limits'])."""
    merged: dict[str, dict[str, dict]] = {
        p: {m: dict(v) for m, v in models.items()}
        for p, models in DEFAULT_RATE_LIMITS.items()
    }
    if isinstance(cfg, dict):
        llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
        raw = llm_cfg.get("rate_limits") if isinstance(llm_cfg.get("rate_limits"), dict) else {}
        for p, models in raw.items():
            if not isinstance(models, dict):
                continue
            target = merged.setdefault(str(p), {})
            for m, vals in models.items():
                if isinstance(vals, dict):
                    base = dict(target.get(str(m), {}))
                    base.update(vals)
                    target[str(m)] = base
    return merged


def _limit_for(limits: dict, provider: str, model: str) -> dict:
    p_map = limits.get(provider) or {}
    m_cfg = p_map.get(model) or p_map.get("auto") or {}
    return {
        "rpd": max(0, int(m_cfg.get("rpd", 1000) or 0)),
        "rpm": max(0, int(m_cfg.get("rpm", 60) or 0)),
        "tpm": max(0, int(m_cfg.get("tpm", 250000) or 0)),
        "reset_tz": str(m_cfg.get("reset_tz") or DEFAULT_RESET_TZ),
        "warn_pct": max(1, min(100, int(m_cfg.get("warn_pct", 80) or 80))),
    }


def _pct(used: int, limit: int) -> float | None:
    if limit <= 0:
        return None
    return round((used / limit) * 100.0, 1)


def summary(cfg: dict | None = None, provider: str | None = None, now_utc: dt.datetime | None = None) -> dict:
    """Return today's quota/token summary (reset-timezone aligned) + 60s rolling RPM/TPM."""
    utc_now = _as_utc(now_utc)
    limits = get_rate_limits(cfg)
    prov = (provider or "").strip() or None
    min_cutoff = format_utc(utc_now - dt.timedelta(seconds=60))
    pt_today = reset_date_for(utc_now, DEFAULT_RESET_TZ)

    with db.connect() as con:
        prov_rows = con.execute("SELECT DISTINCT provider FROM llm_usage_events ORDER BY provider").fetchall()
        providers = sorted({*(limits.keys()), *(r["provider"] for r in prov_rows if r["provider"])})

        where_today = "WHERE pt_date = ?"
        params_today: list = [pt_today]
        where_min = "WHERE created_at >= ?"
        params_min: list = [min_cutoff]
        if prov:
            where_today += " AND provider = ?"
            params_today.append(prov)
            where_min += " AND provider = ?"
            params_min.append(prov)

        day_rows = con.execute(
            f"SELECT provider, model, COUNT(*) AS reqs, "
            f"SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END) AS rl, "
            f"SUM(CASE WHEN status NOT IN ('ok', 'rate_limited') THEN 1 ELSE 0 END) AS errs, "
            f"COALESCE(SUM(prompt_tokens), 0) AS pt, "
            f"COALESCE(SUM(output_tokens), 0) AS ot, "
            f"COALESCE(SUM(thought_tokens), 0) AS tt, "
            f"COALESCE(SUM(cached_tokens), 0) AS ct, "
            f"COALESCE(SUM(total_tokens), 0) AS tot "
            f"FROM llm_usage_events {where_today} "
            f"GROUP BY provider, model ORDER BY reqs DESC, provider, model",
            params_today,
        ).fetchall()

        min_rows = con.execute(
            f"SELECT provider, model, COUNT(*) AS rpm, COALESCE(SUM(total_tokens), 0) AS tpm "
            f"FROM llm_usage_events {where_min} GROUP BY provider, model",
            params_min,
        ).fetchall()

    min_map = {(r["provider"], r["model"]): (int(r["rpm"] or 0), int(r["tpm"] or 0)) for r in min_rows}
    models_out = []
    tot_reqs = tot_rl = tot_err = tot_pt = tot_ot = tot_tt = tot_ct = tot_tokens = 0
    tot_rpm = tot_tpm = 0
    for r in day_rows:
        p, m = r["provider"], r["model"]
        reqs = int(r["reqs"] or 0)
        rl = int(r["rl"] or 0)
        errs = int(r["errs"] or 0)
        pt = int(r["pt"] or 0)
        ot = int(r["ot"] or 0)
        tt = int(r["tt"] or 0)
        ct = int(r["ct"] or 0)
        tot = int(r["tot"] or 0)
        rpm, tpm = min_map.get((p, m), (0, 0))
        lim = _limit_for(limits, p, m)
        models_out.append({
            "provider": p, "model": m,
            "requests": reqs, "rate_limited": rl, "errors": errs,
            "prompt_tokens": pt, "output_tokens": ot, "thought_tokens": tt,
            "cached_tokens": ct, "total_tokens": tot,
            "rpm": rpm, "tpm": tpm,
            "limit": lim,
            "rpd_pct": _pct(reqs, lim["rpd"]),
            "rpm_pct": _pct(rpm, lim["rpm"]),
            "tpm_pct": _pct(tpm, lim["tpm"]),
        })
        tot_reqs += reqs; tot_rl += rl; tot_err += errs
        tot_pt += pt; tot_ot += ot; tot_tt += tt; tot_ct += ct; tot_tokens += tot
        tot_rpm += rpm; tot_tpm += tpm

    primary_prov = prov or (models_out[0]["provider"] if models_out else "gemini_cli")
    primary_model = models_out[0]["model"] if models_out else "auto"
    primary_lim = _limit_for(limits, primary_prov, primary_model)
    return {
        "provider_filter": prov,
        "providers": providers,
        "pt_date": pt_today,
        "jst_date": jst_date_for(utc_now),
        "cache_days": cache_days(cfg),
        "next_reset_sec": next_reset_seconds(utc_now, primary_lim["reset_tz"]),
        "reset_tz": primary_lim["reset_tz"],
        "totals": {
            "requests": tot_reqs, "rate_limited": tot_rl, "errors": tot_err,
            "prompt_tokens": tot_pt, "output_tokens": tot_ot, "thought_tokens": tot_tt,
            "cached_tokens": tot_ct, "total_tokens": tot_tokens,
            "rpm": tot_rpm, "tpm": tot_tpm,
            "limit": primary_lim,
            "rpd_pct": _pct(tot_reqs, primary_lim["rpd"]),
            "rpm_pct": _pct(tot_rpm, primary_lim["rpm"]),
            "tpm_pct": _pct(tot_tpm, primary_lim["tpm"]),
        },
        "models": models_out,
        "rate_limits": limits,
    }


def analytics(
    cfg: dict | None = None,
    days: int = DEFAULT_CACHE_DAYS,
    provider: str | None = None,
    now_utc: dt.datetime | None = None,
) -> dict:
    """Return N-day daily breakdown (JST), stage breakdown, model breakdown, and recent events."""
    utc_now = _as_utc(now_utc)
    try:
        n_days = max(1, min(30, int(days)))
    except (TypeError, ValueError):
        n_days = cache_days(cfg)
    prov = (provider or "").strip() or None
    jst_today = _as_utc(utc_now).astimezone(get_tz("Asia/Tokyo")).date()
    date_list = [(jst_today - dt.timedelta(days=i)).isoformat() for i in range(n_days - 1, -1, -1)]
    since_date = date_list[0]

    where = "WHERE jst_date >= ?"
    params: list = [since_date]
    if prov:
        where += " AND provider = ?"
        params.append(prov)

    with db.connect() as con:
        d_rows = con.execute(
            f"SELECT jst_date, COUNT(*) AS reqs, "
            f"COALESCE(SUM(prompt_tokens), 0) AS pt, "
            f"COALESCE(SUM(output_tokens), 0) AS ot, "
            f"COALESCE(SUM(thought_tokens), 0) AS tt, "
            f"COALESCE(SUM(cached_tokens), 0) AS ct, "
            f"COALESCE(SUM(total_tokens), 0) AS tot, "
            f"SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END) AS rl, "
            f"SUM(CASE WHEN status NOT IN ('ok', 'rate_limited') THEN 1 ELSE 0 END) AS errs "
            f"FROM llm_usage_events {where} GROUP BY jst_date ORDER BY jst_date",
            params,
        ).fetchall()
        s_rows = con.execute(
            f"SELECT stage, COUNT(*) AS reqs, COALESCE(SUM(total_tokens), 0) AS tot, "
            f"COALESCE(AVG(elapsed_ms), 0) AS avg_ms "
            f"FROM llm_usage_events {where} GROUP BY stage ORDER BY tot DESC, reqs DESC",
            params,
        ).fetchall()
        m_rows = con.execute(
            f"SELECT provider, model, COUNT(*) AS reqs, COALESCE(SUM(total_tokens), 0) AS tot, "
            f"SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END) AS rl, "
            f"SUM(CASE WHEN status NOT IN ('ok', 'rate_limited') THEN 1 ELSE 0 END) AS errs, "
            f"COALESCE(AVG(elapsed_ms), 0) AS avg_ms "
            f"FROM llm_usage_events {where} GROUP BY provider, model ORDER BY tot DESC, reqs DESC",
            params,
        ).fetchall()
        r_rows = con.execute(
            f"SELECT id, created_at, jst_date, provider, model, stage, kind, "
            f"prompt_tokens, output_tokens, thought_tokens, cached_tokens, total_tokens, "
            f"elapsed_ms, status, error_detail "
            f"FROM llm_usage_events {where} ORDER BY id DESC LIMIT 30",
            params,
        ).fetchall()

    by_date = {r["jst_date"]: r for r in d_rows}
    daily = []
    for d in date_list:
        r = by_date.get(d)
        daily.append({
            "date": d,
            "requests": int(r["reqs"]) if r else 0,
            "prompt_tokens": int(r["pt"]) if r else 0,
            "output_tokens": int(r["ot"]) if r else 0,
            "thought_tokens": int(r["tt"]) if r else 0,
            "cached_tokens": int(r["ct"]) if r else 0,
            "total_tokens": int(r["tot"]) if r else 0,
            "rate_limited": int(r["rl"]) if r else 0,
            "errors": int(r["errs"]) if r else 0,
        })

    by_stage = [
        {"stage": r["stage"], "requests": int(r["reqs"]), "total_tokens": int(r["tot"]), "avg_ms": int(round(r["avg_ms"] or 0))}
        for r in s_rows
    ]
    by_model = [
        {
            "provider": r["provider"], "model": r["model"],
            "requests": int(r["reqs"]), "total_tokens": int(r["tot"]),
            "rate_limited": int(r["rl"]), "errors": int(r["errs"]),
            "avg_ms": int(round(r["avg_ms"] or 0)),
        }
        for r in m_rows
    ]
    recent = [dict(r) for r in r_rows]
    return {"days": n_days, "provider_filter": prov, "daily": daily, "by_stage": by_stage, "by_model": by_model, "recent": recent}


_EXPORT_COLS = (
    "id", "created_at", "pt_date", "jst_date", "request_id", "provider", "model",
    "stage", "kind", "prompt_tokens", "output_tokens", "thought_tokens",
    "cached_tokens", "total_tokens", "elapsed_ms", "status", "error_detail",
)


def export_rows(
    days: int = DEFAULT_CACHE_DAYS,
    fmt: str = "csv",
    provider: str | None = None,
    now_utc: dt.datetime | None = None,
) -> tuple[bytes, str, str]:
    """Export usage events from the last N days as CSV or JSON bytes."""
    utc_now = _as_utc(now_utc)
    try:
        n_days = max(1, min(30, int(days)))
    except (TypeError, ValueError):
        n_days = DEFAULT_CACHE_DAYS
    prov = (provider or "").strip() or None
    cutoff = format_utc(utc_now - dt.timedelta(days=n_days))
    where = "WHERE created_at >= ?"
    params: list = [cutoff]
    if prov:
        where += " AND provider = ?"
        params.append(prov)
    with db.connect() as con:
        rows = [dict(r) for r in con.execute(
            f"SELECT {', '.join(_EXPORT_COLS)} FROM llm_usage_events {where} ORDER BY id DESC", params
        ).fetchall()]
    kind = (fmt or "csv").strip().lower()
    tag = f"{prov or 'all'}_{n_days}d"
    if kind == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"), "application/json; charset=utf-8", f"llm_usage_{tag}.json"
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(_EXPORT_COLS))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8", f"llm_usage_{tag}.csv"


def save_limits(cfg: dict, payload: dict) -> dict:
    """Validate and persist per-provider/model rate limits into cfg and config.json."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    provider = str(payload.get("provider") or "gemini_cli").strip()
    model = str(payload.get("model") or "auto").strip()
    if not provider or not model:
        raise ValueError("provider and model are required")

    def _pos_int(key: str, default: int, hi: int = 100_000_000) -> int:
        val = payload.get(key, default)
        try:
            n = int(val)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer")
        if n < 0 or n > hi:
            raise ValueError(f"{key} out of range (0..{hi})")
        return n

    entry = {
        "rpd": _pos_int("rpd", 1000),
        "rpm": _pos_int("rpm", 60),
        "tpm": _pos_int("tpm", 250000),
        "warn_pct": max(1, min(100, _pos_int("warn_pct", 80, 100))),
        "reset_tz": str(payload.get("reset_tz") or DEFAULT_RESET_TZ).strip() or DEFAULT_RESET_TZ,
    }
    llm_cfg = cfg.setdefault("llm", {})
    if not isinstance(llm_cfg, dict):
        llm_cfg = {}
        cfg["llm"] = llm_cfg
    rl = llm_cfg.setdefault("rate_limits", {})
    if not isinstance(rl, dict):
        rl = {}
        llm_cfg["rate_limits"] = rl
    p_map = rl.setdefault(provider, {})
    if not isinstance(p_map, dict):
        p_map = {}
        rl[provider] = p_map
    p_map[model] = entry

    if "usage_cache_days" in payload:
        cfg["usage_cache_days"] = max(1, min(30, _pos_int("usage_cache_days", DEFAULT_CACHE_DAYS, 30)))

    cfg_path = getattr(db, "CONFIG_PATH", "")
    if cfg_path:
        parent = os.path.dirname(os.path.abspath(cfg_path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="cfg_", suffix=".json", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, cfg_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return {"provider": provider, "model": model, "limit": entry, "usage_cache_days": cache_days(cfg)}


def describe(cfg: dict | None = None, provider: str | None = None, now_utc: dt.datetime | None = None) -> str:
    """Compact human-readable Japanese usage summary."""
    s = summary(cfg, provider=provider, now_utc=now_utc)
    t = s["totals"]
    lim = t["limit"]
    hrs = s["next_reset_sec"] // 3600
    mins = (s["next_reset_sec"] % 3600) // 60
    label = provider or "全プロバイダ"
    rpd_pct = f" ({t['rpd_pct']}%)" if t["rpd_pct"] is not None else ""
    return (
        f"LLM使用量（{label} / {s['pt_date']}）: "
        f"本日 {t['requests']}/{lim['rpd']}回{rpd_pct}, "
        f"合計 {t['total_tokens']:,} tokens (429: {t['rate_limited']}回), "
        f"リセットまで約{hrs}時間{mins}分"
    )
