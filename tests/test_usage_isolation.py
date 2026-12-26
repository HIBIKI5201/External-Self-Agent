"""Tests never write LLM usage into the real data/esagent.db (#395).

The fake Gemini process of test_gemini_fallback runs outside Sandbox; its success, error and
timeout records used to land in the app's own usage counts (model "auto", 0-2 ms, "auth expired").
Each call here carries a stage of its own, so the running app's real records never count.
"""
import json
import os
import pathlib
import sqlite3
import uuid
from unittest.mock import patch

import db
import gemini
import llm
import support
from test_gemini_fallback import Setup

STAGE = f"test-isolation-{uuid.uuid4().hex[:8]}"


def _real_count():
    if not os.path.exists(support.REAL_DB):
        return None
    uri = pathlib.Path(support.REAL_DB).resolve().as_uri() + "?mode=ro"  # a path with # or ? stays a path
    con = sqlite3.connect(uri, uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM llm_usage_events WHERE stage = ?", (STAGE,)).fetchone()[0]
    except sqlite3.OperationalError:
        return None  # an old DB without the table: nothing to compare
    finally:
        con.close()


def _run_count(status):
    with db.connect() as con:
        return con.execute("SELECT COUNT(*) FROM llm_usage_events WHERE stage = ? AND status = ?",
                           (STAGE, status)).fetchone()[0]


class _FiresAtOnce:
    """gemini's time-limit timer, firing as soon as it starts: the timeout path without waiting."""

    def __init__(self, seconds, fn):
        self.fn, self.daemon = fn, True

    def start(self):
        self.fn()

    def cancel(self):
        pass


def _call(status, **setup):
    before = _run_count(status)
    with Setup(**setup) as s, llm.stage(STAGE):
        try:
            llm.chat(s.cfg, [{"role": "user", "content": "やあ"}])
        except llm.LLMError:
            pass
    assert _run_count(status) == before + 1, f"no {status} record: the test no longer reaches _record_usage"


def test_whole_run_points_away_from_the_real_db():
    assert os.path.normcase(os.path.abspath(db.DB_PATH)) != os.path.normcase(os.path.abspath(support.REAL_DB)), db.DB_PATH


def test_fake_gemini_success_error_and_timeout_stay_out_of_real_usage():
    real_before = _real_count()
    _call("ok")
    _call("error", lines=[], returncode=1, stderr="auth expired")
    _call("error", lines=[json.dumps({"type": "init", "model": "auto"})])  # an empty reply
    with patch.object(gemini.threading, "Timer", _FiresAtOnce):
        _call("timeout")
    assert _real_count() == real_before, (real_before, _real_count())
