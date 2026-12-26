"""Test sandbox for E.S. Agent.

- Works on a *copy* of the real database (or an empty one when there is none, e.g. in CI),
  never on data/esagent.db itself, because that one syncs with Google.
- Google APIs can be replaced with in-memory fakes; any real Google HTTP call raises.
- Every request sent to Ollama is recorded so tests can check what the model actually saw.
"""
import atexit
import itertools
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "esagent"))

import db  # noqa: E402
import gemini  # noqa: E402

# Tests ask the local model (or a fake one) only: GEMINI_API_KEY on the PC must not send test
# conversations to Google. Tests of gemini.py turn this off for themselves.
gemini.BLOCKED = True

REAL_DB = db.DB_PATH

# A test outside Sandbox (e.g. tests of llm.py / gemini.py with a fake process) still writes through
# db.connect(): usage records, statuses. Point the whole run at a throwaway DB so nothing reaches
# data/esagent.db, the one the running app and its usage counts read (#395). Sandbox copies REAL_DB.
_RUN_DIR = tempfile.mkdtemp(prefix="esagent-run-")
db.DB_PATH = os.path.join(_RUN_DIR, "esagent.db")
atexit.register(shutil.rmtree, _RUN_DIR, True)
db.init()


class SkipModule(Exception):
    """Raised at import time by a test module that cannot run here; tests/run.py counts it as skipped."""


def require_windows():
    """Call at the top of a test module that needs tkinter or the Windows API (pet.py, winfocus.py)."""
    if sys.platform != "win32":
        raise SkipModule("Windows のみ")
    try:
        import tkinter  # noqa: F401
    except ImportError:
        raise SkipModule("tkinter がない")


def ollama_ready(cfg=None):
    """Compatibility alias for gemini_ready (Ollama was removed in #316)."""
    return gemini_ready(cfg)


def gemini_ready(cfg=None):
    cfg = cfg or db.load_config()
    # Tests never send the conversation to Google (BLOCKED above), so model tests are skipped, not failed.
    return not gemini.BLOCKED and gemini.executable(cfg) is not None and gemini.online()


def voicevox_ready(cfg=None):
    cfg = cfg or db.load_config()
    try:
        with urllib.request.urlopen(cfg.get("voicevox_url", "http://127.0.0.1:50021").rstrip("/") + "/version", timeout=2):
            return True
    except Exception:
        return False


def task_log(task_id):
    """The task's progress log (where notes_append writes), one entry per line."""
    import db
    return "\n".join(l["body"] for l in db.list_task_logs(task_id))


class Sandbox:
    """with Sandbox() as sb: sb.chat("..."), sb.skill("/tasks"), sb.llm_calls ..."""

    def __init__(self, copy_real=True):
        self.copy_real = copy_real
        self.llm_calls = []

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="esagent-test-")
        path = os.path.join(self.dir, "esagent.db")
        if self.copy_real and os.path.exists(REAL_DB):
            src, dst = sqlite3.connect(REAL_DB), sqlite3.connect(path)
            src.backup(dst)
            src.close()
            dst.close()
        self._saved = (db.DB_PATH, db.DATA_DIR)
        db.DB_PATH, db.DATA_DIR = path, self.dir
        db.init()
        with db.connect() as con:  # start every test from a clean conversation
            con.execute("DELETE FROM messages")
            con.execute("DELETE FROM memories")
            con.execute("DELETE FROM settings WHERE key LIKE 'pending%' OR key LIKE 'snooze:%' "
                        "OR key IN ('last_advice', 'chat_mode', 'pending_mode', 'conversation_game')")
        self.cfg = db.load_config()
        db.sync_projects(self.cfg)

        import gapi
        import gsync
        import handoff
        import llm
        import local_api
        import project_setup
        handoff.HANDOFF_DIR = os.path.join(self.dir, "handoffs")
        llm._STATUS.clear()  # the model's state as another test's fake Ollama answered it
        self._patches = [(gsync, "run_once", gsync.run_once), (gapi, "request", gapi.request),
                         (llm, "_post", llm._post), (llm, "chat_tools", llm.chat_tools), (gsync, "_req", gsync._req), (gsync, "_paged", gsync._paged),
                         (local_api, "post", local_api.post),
                         (project_setup, "_setup_one", project_setup._setup_one)]
        self.sync_once = gsync.run_once      # the real sync, for tests that use FakeTasks
        gsync.run_once = lambda: "online"    # chat code must not sync during tests
        local_api.post = lambda path, payload: False  # tests never poke or notify a running live server

        def no_real_google(*a, **k):
            raise AssertionError("a test tried to call the real Google API")
        gapi.request = no_real_google

        setup_one, temp = project_setup._setup_one, os.path.normcase(os.path.realpath(tempfile.gettempdir())) + os.sep

        def only_temp_folders(name, folder):
            """The sandbox DB lists this PC's real projects: never write .es-agent into their folders (#359)."""
            if os.path.normcase(os.path.realpath(folder)).startswith(temp):
                return setup_one(name, folder)
            return {"project": name, "folder": folder, "written": []}
        project_setup._setup_one = only_temp_folders

        orig_post = llm._post

        def record(cfg, body, timeout, on_text=None):
            out = orig_post(cfg, body, timeout, on_text)
            self.llm_calls.append({"stage": "router" if "format" in body else "reply",
                                   "messages": body["messages"], "out": out})
            return out
        llm._post = record

        orig_tools = llm.chat_tools

        def record_tools(cfg, messages, tools, options=None, timeout=180):
            out = orig_tools(cfg, messages, tools, options, timeout)
            self.llm_calls.append({"stage": "tools", "messages": list(messages), "out": out})
            return out
        llm.chat_tools = record_tools
        return self

    def __exit__(self, *exc):
        for mod, name, value in self._patches:
            setattr(mod, name, value)
        db.DB_PATH, db.DATA_DIR = self._saved
        shutil.rmtree(self.dir, ignore_errors=True)

    def chat(self, text):
        import brain
        return brain.chat(text, self.cfg)

    def skill(self, text):
        import skills
        return skills.run(text, self.cfg)

    def sent_contains(self, needle, stage=None):
        """Did `needle` appear in what was sent to the model (optionally for one stage)?"""
        return any(needle in m["content"] for c in self.llm_calls
                   if stage in (None, c["stage"]) for m in c["messages"])


class FakeTasks:
    """In-memory Google Tasks API, wired in place of gsync._req / gsync._paged."""

    def __init__(self, account="L0"):
        # The default list's id stands for the Google account (#194): FakeTasks("B") is another account.
        self.n = itertools.count(1)
        self.default = account
        self.lists = {account: {"id": account, "title": "マイタスク"}}
        self.tasks = {account: {}}
        self.offline = False
        self.calls = []  # (method, path) of every request, to count them (#272)

    def stamp(self):
        import datetime as dt
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def req(self, method, path, params=None, body=None):
        if self.offline:
            import gauth
            raise gauth.OfflineError("fake network down")
        self.calls.append((method, path))
        p = path.strip("/").split("/")
        if path == "/users/@me/lists" and method == "GET":
            return {"items": list(self.lists.values())}
        if path == "/users/@me/lists/@default":
            return self.lists[self.default]
        if path == "/users/@me/lists" and method == "POST":
            i = f"L{next(self.n)}"
            self.lists[i] = {"id": i, "title": body["title"]}
            self.tasks[i] = {}
            return self.lists[i]
        if len(p) == 4 and p[:3] == ["users", "@me", "lists"] and method == "PATCH":  # a list's title (#397)
            self.lists[p[3]].update(body)
            return self.lists[p[3]]
        lid = p[1]
        if len(p) == 3 and method == "GET":
            since = (params or {}).get("updatedMin")  # RFC 3339 in UTC compares as text
            return {"items": [t for t in self.tasks[lid].values()
                              if (not t.get("deleted") or (params or {}).get("showDeleted") == "true")
                              and (not since or t["updated"] >= since)]}
        if len(p) == 3 and method == "POST":
            i = f"T{next(self.n)}"
            t = {"id": i, **{k: v for k, v in body.items() if v is not None}, "updated": self.stamp()}
            self.tasks[lid][i] = t
            return t
        tid = p[3]
        if len(p) == 5 and p[4] == "move":
            t = self.tasks[lid].pop(tid)
            self.tasks[params["destinationTasklist"]][tid] = t
            return t
        if method == "PATCH":
            t = self.tasks[lid][tid]
            for k, v in body.items():
                if v is None:
                    t.pop(k, None)
                else:
                    t[k] = v
            t["updated"] = self.stamp()
            return t
        if method == "DELETE":
            self.tasks[lid].pop(tid)
            return {}
        raise AssertionError(f"unhandled {method} {path}")

    def delete_in_google(self, lid, tid):
        """What deleting in the Google ToDo app does: the task stays, marked deleted (showDeleted)."""
        self.tasks[lid][tid].update(deleted=True, updated=self.stamp())

    def install(self):
        import gsync
        gsync._req = self.req
        gsync._paged = lambda path, params: iter(self.req("GET", path, params)["items"])
        return self


class FakeCalendar:
    """In-memory Google Calendar API, wired in place of gcal._req / gcal._paged."""

    def __init__(self):
        self.n = itertools.count(1)
        self.cals = {}

    def req(self, method, path, params=None, body=None):
        import gapi
        p = [urllib.parse.unquote(x) for x in path.strip("/").split("/")]
        if path == "/calendars" and method == "POST":
            cid = f"c{next(self.n)}@group.calendar.google.com"
            self.cals[cid] = {}
            return {"id": cid, **body}
        cid = p[1]
        if cid not in self.cals:
            raise gapi.SyncError("404", code=404)
        evs = self.cals[cid]
        if len(p) == 2:
            return {"id": cid}
        if len(p) == 3 and method == "GET":
            return {"items": list(evs.values())}
        if len(p) == 3 and method == "POST":
            i = f"e{next(self.n)}"
            evs[i] = {"id": i, **body}
            return evs[i]
        eid = p[3]
        if method == "PUT":
            evs[eid] = {"id": eid, **body}
            return evs[eid]
        if method == "DELETE":
            if eid not in evs:
                raise gapi.SyncError("410", code=410)
            del evs[eid]
            return {}
        raise AssertionError(f"unhandled {method} {path}")

    def install(self):
        import gcal
        gcal._req = self.req
        gcal._paged = lambda path, params: iter(self.req("GET", path)["items"])
        return self

    def events(self):
        cid = db.get_setting("gcal_calendar_id")
        return sorted((e["start"]["date"], e["summary"]) for e in self.cals.get(cid, {}).values())
