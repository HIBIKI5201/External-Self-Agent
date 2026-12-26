"""Tests never write LLM usage into the real data/esagent.db (#395).

The fake Gemini process of test_gemini_fallback runs outside Sandbox; its success, error and
empty-reply records used to land in the app's own usage counts (model "auto", 0-2 ms, "auth expired").
"""
import json
import os
import sqlite3

import db
import llm
import support
from test_gemini_fallback import Setup


def _real_count():
    if not os.path.exists(support.REAL_DB):
        return None
    con = sqlite3.connect(f"file:{support.REAL_DB}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM llm_usage_events").fetchone()[0]
    except sqlite3.OperationalError:
        return None  # an old DB without the table: nothing to compare
    finally:
        con.close()


def _run_count():
    with db.connect() as con:
        return con.execute("SELECT COUNT(*) FROM llm_usage_events").fetchone()[0]


def test_whole_run_points_away_from_the_real_db():
    assert os.path.normcase(os.path.abspath(db.DB_PATH)) != os.path.normcase(os.path.abspath(support.REAL_DB)), db.DB_PATH


def test_fake_gemini_success_error_and_empty_reply_stay_out_of_real_usage():
    real_before, run_before = _real_count(), _run_count()
    with Setup() as s:
        llm.chat(s.cfg, [{"role": "user", "content": "やあ"}])
    with Setup(lines=[], returncode=1, stderr="auth expired") as s:
        try:
            llm.chat(s.cfg, [{"role": "user", "content": "やあ"}])
        except llm.LLMError:
            pass
    empty = [json.dumps({"type": "init", "model": "auto"})]
    with Setup(lines=empty) as s:
        try:
            llm.chat(s.cfg, [{"role": "user", "content": "やあ"}])
        except llm.LLMError:
            pass
    assert _run_count() > run_before, "the records went nowhere: the test no longer exercises _record_usage"
    assert _real_count() == real_before, (real_before, _real_count())
