"""SQLite store shared by the chat server and the MCP server."""
import datetime as dt
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from contextlib import closing, contextmanager

import db_health

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")


def code_version():
    """The running code: VERSION and the git commit, read from the files (no git process). It lets a
    conversation in the logs be matched to the code that answered it (#156)."""
    def read(*parts):
        try:
            with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    commit = ""
    head = read(".git") if os.path.isfile(os.path.join(ROOT, ".git")) else read(".git", "HEAD")
    if head.startswith("gitdir:"):  # a worktree: .git is a file that points at its own folder
        gitdir = head.split(":", 1)[1].strip()
        head = read(gitdir, "HEAD")
        common = read(gitdir, "commondir")
        base = os.path.normpath(os.path.join(gitdir, common)) if common else gitdir
    else:
        base = os.path.join(ROOT, ".git")
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        commit = read(base, *ref.split("/"))
        if not commit:
            for line in read(base, "packed-refs").splitlines():
                if line.endswith(" " + ref):
                    commit = line.split()[0]
    else:
        commit = head
    return {"version": read("VERSION"), "commit": commit[:7]}


CODE_VERSION = code_version()
DB_PATH = os.path.join(DATA_DIR, "esagent.db")
health = db_health.Health(lambda: DB_PATH)  # read at failure time: tests point DB_PATH at a copy
CONFIG_PATH = os.path.join(ROOT, "config.json")

STATUSES = ("todo", "doing", "delegated", "done")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_requests(
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    code INTEGER,
    result TEXT
);
CREATE TABLE IF NOT EXISTS projects(
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'general',
    folder TEXT
);
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    project_id INTEGER REFERENCES projects(id),
    status TEXT NOT NULL DEFAULT 'todo',
    due TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoffs(
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    folder TEXT,
    prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready',
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Items of TODO files in other repositories and the task each became (AS-18, linked_todos.py).
-- done / notes are what the file said last time, to tell the file's changes from the user's.
CREATE TABLE IF NOT EXISTS linked_items(
    source TEXT NOT NULL,
    item TEXT NOT NULL,
    task_id INTEGER,
    done INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(source, item)
);
CREATE TABLE IF NOT EXISTS memories(
    id INTEGER PRIMARY KEY,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_jobs (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL, text TEXT NOT NULL,
    result TEXT, committed INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
);
-- Ratings of Es's replies (#144, feedback.py).
CREATE TABLE IF NOT EXISTS reply_feedback(
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL UNIQUE,
    rating INTEGER NOT NULL DEFAULT 0,
    rewrite TEXT NOT NULL DEFAULT '',
    reply TEXT NOT NULL,
    kind TEXT NOT NULL,
    context TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Events of the chosen Google calendars (#157, calendar_view.py).
CREATE TABLE IF NOT EXISTS calendar_events(
    cal_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    cal_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    location TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(cal_id, event_id)
);
"""

# Columns added before the schema had a version; version 1 adds any that are missing.
MIGRATIONS = {
    "projects": [("glist_id", "TEXT"), ("description", "TEXT")],
    "messages": [("status", "TEXT"),  # "pending" = waiting for the model to be ready
                 # Timing of a user message (#23): pressed send in the window, reached the server,
                 # Es started on it, reply done; wait_reason = "model" if it waited for the model.
                 ("queued_at", "TEXT"), ("received_at", "TEXT"), ("started_at", "TEXT"), ("finished_at", "TEXT"),
                 ("wait_reason", "TEXT"), ("request_id", "TEXT"), ("request_revision", "INTEGER"),
                 # What Es said by herself (#139, utterances.py): where, what kind, the event it
                 # belongs to (recorded once), whether the chat shows it, and what it was about.
                 ("source", "TEXT"), ("kind", "TEXT"), ("event_key", "TEXT"), ("shown", "INTEGER"),
                 ("ref", "TEXT"),
                 # How a reply was made (brain's intent): "chat"/"advise" were written by the model (#144).
                 ("intent", "TEXT")],
    "tasks": [("gtask_id", "TEXT"), ("glist_id", "TEXT"), ("g_updated", "TEXT"), ("synced_at", "TEXT"),
              ("rev", "INTEGER NOT NULL DEFAULT 1"), ("synced_rev", "INTEGER NOT NULL DEFAULT 0"),
              ("repeat", "TEXT"), ("last_reset", "TEXT"),
              # Read from a file another tool owns (#182, linked_todos): only that file completes it.
              ("read_only", "INTEGER NOT NULL DEFAULT 0"),
              # When the task last became done (#253): updated_at also moves with a memo or a rename.
              ("done_at", "TEXT")],
    # The TOML file the item was read from (#184), to tell where a read-only task is completed.
    "linked_items": [("file", "TEXT")],
}

_NOW = "strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime')"
DONE_AT_TRIGGERS = f"""
CREATE TRIGGER IF NOT EXISTS tasks_done_at AFTER UPDATE OF status ON tasks
WHEN NEW.status IS NOT OLD.status
BEGIN
  UPDATE tasks SET done_at = CASE WHEN NEW.status = 'done' THEN {_NOW} ELSE NULL END WHERE id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS tasks_done_at_insert AFTER INSERT ON tasks
WHEN NEW.status = 'done' AND NEW.done_at IS NULL
BEGIN
  UPDATE tasks SET done_at = NEW.created_at WHERE id = NEW.id;
END;
"""

# last_log / last_log_at: the newest dated entry of the task's progress log (task_logs, v11).
TASK_SELECT = """
SELECT t.*, p.name AS project, p.folder AS folder,
       (SELECT l.body FROM task_logs l WHERE l.task_id = t.id ORDER BY l.id DESC LIMIT 1) AS last_log,
       (SELECT l.created_at FROM task_logs l WHERE l.task_id = t.id ORDER BY l.id DESC LIMIT 1) AS last_log_at
FROM tasks t LEFT JOIN projects p ON p.id = t.project_id
"""


def load_config():
    if not os.path.exists(CONFIG_PATH):  # fresh clone: start from the shared example
        import shutil
        shutil.copyfile(os.path.join(ROOT, "config.example.json"), CONFIG_PATH)
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    write_atomic(CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


_write_lock = threading.Lock()


def write_atomic(path, text):
    """Replace a whole file so that a crash or shutdown leaves the old or the new contents, never a
    half-written one (#233): config.json is read when the server starts, the Google token every hour."""
    with _write_lock:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=os.path.basename(path) + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def valid_datetime(value):
    try:
        dt.datetime.fromisoformat(value)
        return len(value) <= 32
    except (TypeError, ValueError):
        return False


def normalize_datetime(value):
    """Screen ISO values may use UTC/offsets; store local naive time like other DB stamps."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = dt.datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone().replace(tzinfo=None)
        return stamp.isoformat(timespec="milliseconds")
    except (ValueError, OverflowError, OSError):
        return None


def now():
    return dt.datetime.now().isoformat(timespec="milliseconds")


@contextmanager
def _connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = None
    try:
        con = sqlite3.connect(DB_PATH, timeout=30)  # several background threads write; wait rather than fail
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")  # per connection; WAL is kept in the file, set by init()
    except sqlite3.DatabaseError as e:
        if con is not None:
            con.close()
        health.failed(e)
        raise
    try:
        yield con
        con.commit()
    except sqlite3.DatabaseError as e:
        health.failed(e)
        raise
    finally:
        con.close()
    health.ok()


@contextmanager
def connect():
    import conversation_jobs as jobs
    with jobs.boundary():
        statements = []
        with _connect() as con:
            con.set_trace_callback(statements.append)
            yield con
            changes = con.total_changes
        if changes:
            jobs.note_commit(statements)


def _statements(script):
    """Split a schema script into statements, so they can run inside one transaction
    (executescript would first commit whatever is open)."""
    out, current = [], ""
    for line in script.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            out.append(current.strip())
            current = ""
    return out


def _v1_baseline(con):
    """Everything the database had before it carried a version: every table, and the columns added
    since the first release (old databases are missing some)."""
    for statement in _statements(SCHEMA):
        con.execute(statement)
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                if table == "tasks" and name == "synced_rev":
                    con.execute("UPDATE tasks SET synced_rev = rev WHERE gtask_id IS NOT NULL "
                                "AND synced_at IS NOT NULL AND updated_at = synced_at")
                if table == "tasks" and name == "done_at":  # the best guess there is for old rows
                    con.execute("UPDATE tasks SET done_at = updated_at WHERE status = 'done'")
                if table == "tasks" and name == "read_only":
                    con.execute("UPDATE tasks SET read_only = 1 WHERE id IN "
                                "(SELECT task_id FROM linked_items WHERE task_id IS NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS messages_event_key ON messages(event_key)")
    # Every way a task is completed (chat, screen, Google, linked files, repeats) goes through an
    # UPDATE or INSERT of status, so the database itself keeps done_at (#253).
    for statement in _statements(DONE_AT_TRIGGERS):
        con.execute(statement)


def _v2_chat_request_age(con):
    """chat_requests learns when each request came, so finished ones can be removed (#239).
    Rows from before are dated now: they leave KEEP_DAYS after this upgrade."""
    if "created_at" not in {r["name"] for r in con.execute("PRAGMA table_info(chat_requests)")}:
        con.execute("ALTER TABLE chat_requests ADD COLUMN created_at TEXT")
    con.execute("UPDATE chat_requests SET created_at = ? WHERE created_at IS NULL", (now(),))


# Applied in order; PRAGMA user_version is the number of steps a database has had. Append new
# steps (type changes, indexes, data moves) here; never edit or reorder a released one.
def _v3_gtask_index(con):
    # Every task Google sends is looked up by its Google id (#272).
    con.execute("CREATE INDEX IF NOT EXISTS tasks_gtask_id ON tasks(gtask_id)")


def _v4_focus_log(con):
    # Every stretch of focus actually timed, in seconds (#48). Older sessions have only a count and
    # are not estimated into it.
    con.execute("CREATE TABLE IF NOT EXISTS focus_log(id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, "
                "ended_at TEXT NOT NULL, seconds INTEGER NOT NULL, task_id INTEGER, how TEXT NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS focus_log_ended ON focus_log(ended_at)")


def _v5_reminders(con):
    # Time-based user reminders and upcoming Google Calendar event alerts (#317).
    con.execute(
        "CREATE TABLE IF NOT EXISTS reminders("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "title TEXT NOT NULL, remind_at TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', "
        "source TEXT NOT NULL DEFAULT 'user', "
        "event_key TEXT, created_at TEXT NOT NULL, fired_at TEXT)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS reminders_pending ON reminders(status, remind_at)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS reminders_event_key ON reminders(event_key) WHERE event_key IS NOT NULL")


def _v6_agent_hub(con):
    # Which coding agents are working where right now, and short notes they leave each other (#355).
    # Both are scratch state (conversation_jobs.SCRATCH_TABLES): rows expire and are purged.
    con.execute(
        "CREATE TABLE IF NOT EXISTS agent_sessions("
        "session_id TEXT PRIMARY KEY, agent_name TEXT NOT NULL, project TEXT NOT NULL, "
        "cwd TEXT, git_branch TEXT, task_id INTEGER, handoff_id INTEGER, "
        "locked_paths TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'working', "
        "seen_notice_id INTEGER NOT NULL DEFAULT 0, started_at TEXT NOT NULL, "
        "last_heartbeat TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS agent_sessions_project ON agent_sessions(project, status)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS agent_notices("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, from_agent TEXT NOT NULL, "
        "message TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS agent_notices_project ON agent_notices(project, id)")


def _v7_resource_locks(con):
    # Generic exclusive resource locks (held / waiting FIFO queue) (#364).
    # Scratch state (conversation_jobs.SCRATCH_TABLES): rows expire by TTL and are purged.
    con.execute(
        "CREATE TABLE IF NOT EXISTS resource_locks("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "resource_key TEXT NOT NULL, "
        "scope TEXT NOT NULL, "
        "project TEXT NOT NULL DEFAULT '', "
        "owner_id TEXT NOT NULL, "
        "agent_name TEXT NOT NULL, "
        "status TEXT NOT NULL, "
        "note TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL, "
        "expires_at TEXT NOT NULL)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS resource_locks_key ON resource_locks(scope, project, resource_key, id)")
    con.execute("CREATE INDEX IF NOT EXISTS resource_locks_owner ON resource_locks(owner_id)")


def _v8_llm_usage_events(con):
    # Provider-agnostic LLM token & rate-limit cache (USG-1, 7-day rolling window).
    # Scratch state (conversation_jobs.SCRATCH_TABLES): purged by usage_cache_days.
    con.execute(
        "CREATE TABLE IF NOT EXISTS llm_usage_events("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "created_at TEXT NOT NULL, "
        "pt_date TEXT NOT NULL, "
        "jst_date TEXT NOT NULL, "
        "request_id TEXT NOT NULL DEFAULT '', "
        "provider TEXT NOT NULL, "
        "model TEXT NOT NULL, "
        "stage TEXT NOT NULL DEFAULT 'other', "
        "kind TEXT NOT NULL DEFAULT 'text', "
        "prompt_tokens INTEGER NOT NULL DEFAULT 0, "
        "output_tokens INTEGER NOT NULL DEFAULT 0, "
        "thought_tokens INTEGER NOT NULL DEFAULT 0, "
        "cached_tokens INTEGER NOT NULL DEFAULT 0, "
        "total_tokens INTEGER NOT NULL DEFAULT 0, "
        "elapsed_ms INTEGER NOT NULL DEFAULT 0, "
        "status TEXT NOT NULL DEFAULT 'ok', "
        "error_detail TEXT NOT NULL DEFAULT '')"
    )
    con.execute("CREATE INDEX IF NOT EXISTS llm_usage_events_created ON llm_usage_events(created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS llm_usage_events_provider_model_pt ON llm_usage_events(provider, model, pt_date)")
    con.execute("CREATE INDEX IF NOT EXISTS llm_usage_events_request ON llm_usage_events(request_id)")


def _v9_task_source(con):
    # Track tasks created via MCP so the Integration (連携) tab can surface them distinctly.
    have = {r["name"] for r in con.execute("PRAGMA table_info(tasks)")}
    if "source" not in have:
        con.execute("ALTER TABLE tasks ADD COLUMN source TEXT")
    if "source_ai" not in have:
        con.execute("ALTER TABLE tasks ADD COLUMN source_ai TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS tasks_source ON tasks(source, status)")


def _v10_input_daily(con):
    # Count-only daily keyboard/mouse activity totals (no key contents stored).
    # Scratch state (conversation_jobs.SCRATCH_TABLES): background flushes never disturb chat jobs.
    con.execute(
        "CREATE TABLE IF NOT EXISTS input_daily("
        "day TEXT PRIMARY KEY, "
        "keys INTEGER NOT NULL DEFAULT 0, "
        "clicks INTEGER NOT NULL DEFAULT 0, "
        "mouse_px INTEGER NOT NULL DEFAULT 0, "
        "active_sec INTEGER NOT NULL DEFAULT 0, "
        "updated_at TEXT NOT NULL)"
    )


def _v11_task_logs(con):
    # A dated progress log per task, apart from its memo (notes): the memo holds what the task is,
    # the log what was done or decided and when. Local only: Google ToDo has no place for it.
    con.execute(
        "CREATE TABLE IF NOT EXISTS task_logs("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "  # a deleted entry's id never names a new one
        # No REFERENCES: an older version that deletes a task (gsync) without knowing this table
        # must not fail on a foreign key; deleting a task deletes its log here (gsync._delete_local).
        "task_id INTEGER NOT NULL, "
        "body TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS task_logs_task ON task_logs(task_id, id)")


def _v12_project_tree(con):
    # Projects the user makes and arranges themselves (#397): a parent project (local only: Google
    # ToDo lists have no hierarchy), archived ones kept out of the lists, and a rename waiting to
    # reach the project's Google list title.
    have = {r["name"] for r in con.execute("PRAGMA table_info(projects)")}
    for column, kind in (("parent_id", "INTEGER"), ("archived", "INTEGER NOT NULL DEFAULT 0"),
                         ("gtitle_pending", "INTEGER NOT NULL DEFAULT 0")):
        if column not in have:
            con.execute(f"ALTER TABLE projects ADD COLUMN {column} {kind}")


VERSIONS = [_v1_baseline, _v2_chat_request_age, _v3_gtask_index, _v4_focus_log, _v5_reminders, _v6_agent_hub, _v7_resource_locks, _v8_llm_usage_events, _v9_task_source, _v10_input_daily, _v11_task_logs, _v12_project_tree]
KEEP_DAYS = 7  # finished chat requests and conversation jobs are kept this long


def schema_version(con):
    return con.execute("PRAGMA user_version").fetchone()[0]


def init():
    """Bring the database to the current schema, once per process start (#239)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as con:
        con.execute("PRAGMA journal_mode=WAL")  # kept in the file; connections need not set it again
    with connect() as con:
        if schema_version(con) < len(VERSIONS):
            # The chat server and the MCP server may start together: the second waits here and
            # then finds the steps already done.
            con.execute("BEGIN IMMEDIATE")
            done = schema_version(con)
            for number, step in enumerate(VERSIONS[done:], done + 1):
                step(con)
                con.execute(f"PRAGMA user_version = {number}")
    prune()


def prune(days=KEEP_DAYS):
    """Remove what only matters for a short while, so these tables do not grow forever (#239):
    finished chat requests and conversation jobs older than `days`, and hashes of deleted memories'
    source messages once those messages are gone."""
    cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="milliseconds")
    import hashlib
    with connect() as con:
        con.execute("DELETE FROM chat_requests WHERE result IS NOT NULL AND created_at < ?", (cutoff,))
        con.execute("DELETE FROM conversation_jobs WHERE state IN ('done', 'failed', 'cancelled') "
                    "AND updated_at < ?", (cutoff,))
        row = con.execute("SELECT value FROM settings WHERE key = 'deleted_memory_sources'").fetchone()
        try:
            hashes = set(json.loads(row["value"] or "[]")) if row else set()
        except (ValueError, TypeError):
            return
        if hashes:
            alive = {hashlib.sha256(r[0].encode("utf-8")).hexdigest()
                     for r in con.execute("SELECT content FROM messages WHERE role = 'user'")}
            if hashes - alive:
                con.execute("UPDATE settings SET value = ? WHERE key = 'deleted_memory_sources'",
                            (json.dumps(sorted(hashes & alive)),))


def get_setting(key, default=None):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with connect() as con:
        con.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def valid_date(value):
    """Return value if it is a YYYY-MM-DD date, else None."""
    if not value or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return None
    return value


# ---- projects ---------------------------------------------------------------

def scan_unity_projects(roots):
    """Find Unity projects (Assets + ProjectSettings) up to two levels below each root."""
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            top = os.path.join(root, entry)
            if not os.path.isdir(top):
                continue
            candidates = [top] + [os.path.join(top, s) for s in sorted(os.listdir(top))
                                  if os.path.isdir(os.path.join(top, s))]
            for path in candidates:
                if _is_worktree(path):
                    continue  # a working copy of a project, not one of its own (#286)
                if os.path.isdir(os.path.join(path, "Assets")) and \
                        os.path.isdir(os.path.join(path, "ProjectSettings")):
                    rel = os.path.relpath(path, root).replace(os.sep, "/")
                    name = entry if rel.endswith("/unity") else rel.replace("/", "-")
                    found.append((name, path))
                    if path == top:
                        break
    return found


def _is_worktree(path):
    """A Git worktree has a .git file (「gitdir: …」) instead of a .git folder (#286)."""
    return os.path.isfile(os.path.join(path, ".git"))


def _stale(project):
    """A scanned Unity project with no tasks whose folder is gone or is a worktree (#286): kept in the
    DB (its description and Google list stay), but left out of the lists and the model's context."""
    folder = project.get("folder")
    return project.get("kind") == "unity" and not project.get("task_count") and bool(folder) and \
        (not os.path.isdir(folder) or _is_worktree(folder))


def nested_unity(folder):
    """The Unity projects directly inside a repository whose own top is not one (SymphonyKillChord/KillChordUnity,
    #359). Empty for a folder that is not the main working copy of a Git repository."""
    if not folder or not os.path.isdir(os.path.join(folder, ".git")) or os.path.isdir(os.path.join(folder, "Assets")):
        return []
    subs = [os.path.join(folder, s) for s in sorted(os.listdir(folder))]
    return [p for p in subs if os.path.isdir(os.path.join(p, "Assets"))
            and os.path.isdir(os.path.join(p, "ProjectSettings")) and not os.path.exists(os.path.join(p, ".git"))]


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _merge_into(con, child, parent):
    """Move everything of a project into another and remove it (#359). The tasks get a new rev, so the
    Google sync moves them to the parent's list."""
    con.execute("UPDATE tasks SET project_id = ?, rev = rev + 1, updated_at = ? WHERE project_id = ?",
                (parent["id"], dt.datetime.now().isoformat(timespec="microseconds"), child["id"]))
    for table in ("agent_sessions", "agent_notices"):
        con.execute(f"UPDATE {table} SET project = ? WHERE project = ?", (parent["name"], child["name"]))
    if child["description"] and not parent["description"]:
        con.execute("UPDATE projects SET description = ? WHERE id = ?", (child["description"], parent["id"]))
    if child["glist_id"]:  # without its row the sync would import the Google list as a new project
        con.execute("UPDATE projects SET kind = 'general', folder = NULL WHERE id = ?", (child["id"],))
    else:
        con.execute("DELETE FROM projects WHERE id = ?", (child["id"],))


def _fold_nested(con):
    """A Unity project inside a registered project's repository belongs to that project (#359): the hub
    must see one project, or the agents in the subfolder and in the worktrees miss each other's locks.
    Merges the rows an earlier scan made and returns the folders not to register."""
    nested = {}
    for p in con.execute("SELECT * FROM projects WHERE folder IS NOT NULL AND folder != ''").fetchall():
        for sub in nested_unity(p["folder"]):
            nested[_path_key(sub)] = p["id"]
    for r in con.execute("SELECT * FROM projects WHERE kind = 'unity' AND folder IS NOT NULL AND folder != ''").fetchall():
        parent_id = nested.get(_path_key(r["folder"]))
        if parent_id and parent_id != r["id"]:
            parent = con.execute("SELECT * FROM projects WHERE id = ?", (parent_id,)).fetchone()
            _merge_into(con, r, parent)
    return set(nested)


def sync_projects(cfg):
    with connect() as con:
        nested = _fold_nested(con)
        for name, folder in scan_unity_projects(cfg.get("project_roots", [])):
            if _path_key(folder) in nested:
                continue
            con.execute(
                "INSERT INTO projects(name, kind, folder) VALUES(?, 'unity', ?) "
                "ON CONFLICT(name) DO UPDATE SET folder = excluded.folder",
                (name, folder))
        for p in cfg.get("extra_projects", []):
            con.execute(
                "INSERT INTO projects(name, kind, folder) VALUES(?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET kind = excluded.kind",
                (p["name"], p.get("kind", "general"), p.get("folder")))


def ensure_project(name, kind="general"):
    """Create a project unless an existing one matches the name the way find_project does (so
    「Sinfonia」 finds 「Sinfonia Studio」, #197). Returns True if it was created."""
    with connect() as con:
        if find_project(con, name):
            return False
        con.execute("INSERT INTO projects(name, kind) VALUES(?, ?)", (name.strip(), kind))
        return True


class ProjectError(ValueError):
    """A project change the user asked for that cannot be made; the message says why (400 on the screen)."""


# Names that mean "no project" (未分類) are never a project's name.
NO_PROJECT_NAMES = {"未分類", "なし", "無し", "-"}
PROJECT_NAME_MAX = 60


def _clean_name(name):
    name = re.sub(r"\s+", " ", (name or "")).strip().lstrip("#").strip()
    if not name:
        raise ProjectError("プロジェクトの名前が空です。")
    if name in NO_PROJECT_NAMES:
        raise ProjectError(f"「{name}」はプロジェクトなし（未分類）を表すので、名前にできません。")
    if len(name) > PROJECT_NAME_MAX:
        raise ProjectError(f"プロジェクトの名前は {PROJECT_NAME_MAX} 文字までです。")
    return name


def _same_name(con, name, except_id=None):
    """A project whose name is the same as `name` (case, spaces and width ignored, #197)."""
    key = _project_key(name)
    return next((r for r in con.execute("SELECT * FROM projects").fetchall()
                 if _project_key(r["name"]) == key and r["id"] != except_id), None)


def _parent_for(con, parent, child_id=None):
    """The parent row a name or id means, or None for no parent. A project cannot be its own
    parent or a parent of one of its ancestors (a loop)."""
    if parent in (None, "", 0) or (isinstance(parent, str) and parent.strip().lstrip("#") in NO_PROJECT_NAMES):
        return None
    if isinstance(parent, int) or (isinstance(parent, str) and parent.isdigit()):
        row = con.execute("SELECT * FROM projects WHERE id = ?", (int(parent),)).fetchone()
    else:
        row = find_project(con, parent.strip().lstrip("#"))
    if not row:
        raise ProjectError(f"親にするプロジェクト「{parent}」が見つかりません。")
    if child_id is not None:
        seen, cur = set(), row
        while cur is not None and cur["id"] not in seen:
            if cur["id"] == child_id:
                raise ProjectError(f"「{row['name']}」は自分自身か子孫なので、親にできません。")
            seen.add(cur["id"])
            cur = con.execute("SELECT * FROM projects WHERE id = ?", (cur["parent_id"],)).fetchone() \
                if cur["parent_id"] else None
    return row


def create_project(name, parent=None, description="", folder=None):
    """A project the user makes (#397). Refuses a name that an existing project already has
    (find_project's way of comparing), so 「就活」 and 「就活 」 are never two projects."""
    name = _clean_name(name)
    with connect() as con:
        same = _same_name(con, name)
        if same:
            raise ProjectError(f"「{same['name']}」というプロジェクトがもうあります。")
        p = _parent_for(con, parent)
        cur = con.execute("INSERT INTO projects(name, kind, folder, description, parent_id) VALUES(?, 'general', ?, ?, ?)",
                          (name, (folder or "").strip() or None, (description or "").strip(), p["id"] if p else None))
        return get_project(cur.lastrowid, con)


def _fixed_name(row, cfg):
    """Why a project's name is not the user's to change, or "": config and the Unity scan make it
    again under its old name at every start."""
    if row["kind"] == "unity":
        return "Unity のフォルダから自動で登録したプロジェクトなので、名前はフォルダ名のままです。"
    if any(_project_key(p.get("name")) == _project_key(row["name"]) for p in (cfg or {}).get("extra_projects", [])):
        return "config.json の extra_projects で決めているプロジェクトなので、名前はそちらで変えてください。"
    return ""


def update_project(project_id, description=None, folder=None, name=None, parent=None, archived=None, cfg=None):
    """None leaves a field as it is; "" clears description, folder and parent.
    A new name follows into the agent hub's records, and into the Google list title at the next sync."""
    with connect() as con:
        row = con.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not row:
            raise LookupError(f"project {project_id} not found")
        sets, args = [], []
        if description is not None:
            sets.append("description = ?"); args.append(description.strip())
        if folder is not None:
            sets.append("folder = ?"); args.append(folder.strip() or None)
        if name is not None and name.strip() != row["name"]:
            new = _clean_name(name)
            if new != row["name"]:
                why = _fixed_name(row, cfg if cfg is not None else load_config())
                if why:
                    raise ProjectError(why)
                same = _same_name(con, new, except_id=project_id)
                if same:
                    raise ProjectError(f"「{same['name']}」というプロジェクトがもうあります。")
                sets += ["name = ?", "gtitle_pending = 1"]; args.append(new)
                for table in ("agent_sessions", "agent_notices", "resource_locks"):
                    con.execute(f"UPDATE {table} SET project = ? WHERE project = ?", (new, row["name"]))
        if parent is not None:
            p = _parent_for(con, parent, child_id=project_id)
            sets.append("parent_id = ?"); args.append(p["id"] if p else None)
        if archived is not None:
            if archived:
                left = con.execute("SELECT COUNT(*) FROM tasks WHERE project_id = ? AND status != 'done'",
                                   (project_id,)).fetchone()[0]
                if left:
                    raise ProjectError(f"未完了のタスクが {left} 件あるので、アーカイブできません。")
            sets.append("archived = ?"); args.append(int(bool(archived)))
        if sets:
            con.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", (*args, project_id))
        if archived:  # its children move up to its parent, so none is hidden under an archived one
            con.execute("UPDATE projects SET parent_id = ? WHERE parent_id = ?", (row["parent_id"], project_id))
        return get_project(project_id, con)


def get_project(project_id, con=None):
    """One project with its tree fields (see list_projects), archived or not; None if there is none."""
    rows = list_projects(include_stale=True, include_archived=True, con=con)
    return next((r for r in rows if r["id"] == project_id), None)


def _tree_order(rows):
    """Parents before their children, depth-first; a child whose parent is missing or left out is a root."""
    ids = {r["id"] for r in rows}
    kids = {}
    for r in rows:
        kids.setdefault(r["parent_id"] if r["parent_id"] in ids else None, []).append(r)
    out, seen = [], set()

    def walk(parent, depth, path):
        for r in kids.get(parent, []):
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            r["depth"], r["path"] = depth, " / ".join(path + [r["name"]])
            r["parent"] = path[-1] if path else None
            out.append(r)
            walk(r["id"], depth + 1, path + [r["name"]])
    walk(None, 0, [])
    for r in rows:  # a loop written by hand into the DB: still listed, as a root
        if r["id"] not in seen:
            r["depth"], r["path"], r["parent"] = 0, r["name"], None
            out.append(r)
    return out


def list_projects(include_stale=False, include_archived=False, con=None):
    """Every project, except stale scanned ones (see _stale) unless include_stale and archived ones
    unless include_archived (#397). Parents come before their children (#397); each row has
    `depth`, `parent` (its name) and `path` (「就活 / ES」) besides its columns, and `open_tasks`."""
    if con is None:
        with connect() as own:
            return list_projects(include_stale, include_archived, own)
    rows = [dict(r) for r in con.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM tasks t WHERE t.project_id = p.id) AS all_tasks, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.project_id = p.id AND t.status != 'done') AS open_tasks "
        "FROM projects p ORDER BY p.kind DESC, p.name")]
    keep = []
    for r in rows:
        all_tasks = r.pop("all_tasks")
        if not include_stale and _stale({**r, "task_count": all_tasks}):
            continue
        if not include_archived and r.get("archived"):
            continue
        keep.append(r)
    return _tree_order(keep)


def project_family(con, project_id):
    """The ids of a project and all its descendants (#397)."""
    family, todo = [], [project_id]
    while todo:
        pid = todo.pop()
        if pid in family:
            continue
        family.append(pid)
        todo += [r["id"] for r in con.execute("SELECT id FROM projects WHERE parent_id = ?", (pid,))]
    return family


# 「EsAgentカテゴリー」「Warframeのリスト」: the words around a project name are not part of it.
_PROJECT_SUFFIX = re.compile(r"(?:の)?(?:プロジェクト|カテゴリー?|リスト|分類|タスク)$")


def _project_key(name):
    """Compare names without case, spaces or full/half-width differences (#197)."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name or "")).lower()


def find_project(con, name):
    """The project a name means (#197): the same name (case, spaces and width ignored) first.

    Otherwise a shortened name ("Sinfonia" for "Sinfonia Studio") is accepted only when it is two
    or more characters, covers most of the project's name and fits exactly one project. A name
    that merely contains a project's name ("Warframeウィークリー" vs "Warframe") is another project."""
    if not name or not name.strip():
        return None
    key = _project_key(name)
    rows = con.execute("SELECT * FROM projects").fetchall()
    for k in dict.fromkeys((key, _PROJECT_SUFFIX.sub("", key) or key)):
        for r in rows:
            if _project_key(r["name"]) == k:
                return r
    key = _PROJECT_SUFFIX.sub("", key) or key
    if len(key) < 2:
        return None
    hits = [r for r in rows if key in _project_key(r["name"]) and len(key) * 2 > len(_project_key(r["name"]))]
    return hits[0] if len(hits) == 1 else None


# ---- tasks ------------------------------------------------------------------

def _task(con, task_id):
    row = con.execute(TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def set_read_only(task_id, read_only=True):
    with connect() as con:
        con.execute("UPDATE tasks SET read_only = ? WHERE id = ?", (int(read_only), task_id))


def get_task(task_id):
    with connect() as con:
        return _task(con, task_id)


def first_overdue(today):
    """The title of the open task whose due date passed longest ago, or "" (the cat asks every second, #241)."""
    with connect() as con:
        row = con.execute("SELECT title FROM tasks WHERE status != 'done' AND due IS NOT NULL AND due != '' "
                          "AND due < ? ORDER BY due, id LIMIT 1", (today,)).fetchone()
    return row["title"] if row else ""


def list_tasks(include_done=False, project=None, children=False):
    """children: a project's descendants' tasks too (「/tasks 就活」 also lists 「就活 / ES」, #397)."""
    where, args = [], []
    with connect() as con:
        if not include_done:
            where.append("t.status != 'done'")
        if project:
            p = find_project(con, project)
            if not p:
                return []
            ids = project_family(con, p["id"]) if children else [p["id"]]
            where.append(f"t.project_id IN ({','.join('?' * len(ids))})")
            args += ids
        sql = TASK_SELECT + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY CASE WHEN t.due IS NULL OR t.due = '' THEN 1 ELSE 0 END, t.due, t.id"
        return [dict(r) for r in con.execute(sql, args)]


def recently_done(limit=8):
    with connect() as con:
        sql = TASK_SELECT + " WHERE t.status = 'done' ORDER BY COALESCE(t.done_at, t.updated_at) DESC LIMIT ?"
        return [dict(r) for r in con.execute(sql, (limit,))]


def done_on(day):
    """Tasks completed on a day ('YYYY-MM-DD'), by when they became done, not by their last edit (#253)."""
    with connect() as con:
        sql = TASK_SELECT + " WHERE t.status = 'done' AND substr(t.done_at, 1, 10) = ? ORDER BY t.done_at, t.id"
        return [dict(r) for r in con.execute(sql, (day,))]


def list_mcp_tasks(include_done=False, limit=30, statuses=None):
    """Tasks registered through MCP (source='mcp'), newest active first.
    statuses: only these states, filtered before the limit (#400)."""
    where, args = ["t.source = 'mcp'"], []
    if statuses:
        where.append(f"t.status IN ({','.join('?' * len(statuses))})")
        args += list(statuses)
    elif not include_done:
        where.append("t.status != 'done'")
    with connect() as con:
        sql = (
            TASK_SELECT
            + " WHERE " + " AND ".join(where)
            + " ORDER BY CASE WHEN t.status = 'done' THEN 1 ELSE 0 END, t.updated_at DESC, t.id DESC LIMIT ?"
        )
        return [dict(r) for r in con.execute(sql, (*args, max(1, min(100, int(limit or 30)))))]


def mcp_tasks_page(statuses, limit):
    """(the first `limit` MCP-registered tasks in these states, how many there are), read in one
    snapshot so the count never disagrees with the rows shown (#400)."""
    marks = ",".join("?" * len(statuses))
    with connect() as con:
        con.execute("BEGIN")
        try:
            rows = [dict(r) for r in con.execute(
                TASK_SELECT + f" WHERE t.source = 'mcp' AND t.status IN ({marks})"
                " ORDER BY t.updated_at DESC, t.id DESC LIMIT ?", (*statuses, max(1, int(limit))))]
            total = con.execute(f"SELECT COUNT(*) FROM tasks WHERE source = 'mcp' AND status IN ({marks})",
                                list(statuses)).fetchone()[0]
        finally:
            con.execute("COMMIT")
    return rows, total


def count_mcp_tasks(statuses):
    """How many MCP-registered tasks are in these states (the list above is cut at its limit)."""
    with connect() as con:
        return con.execute(f"SELECT COUNT(*) FROM tasks WHERE source = 'mcp' AND status IN ({','.join('?' * len(statuses))})",
                           list(statuses)).fetchone()[0]


def add_task(title, project=None, due=None, notes="", status="todo", read_only=False, source=None, source_ai=None):
    with connect() as con:
        p = find_project(con, project)
        _unarchive(con, p)
        ts = now()
        src = str(source).strip()[:30] if source else None
        src_ai = str(source_ai).strip()[:30] if source_ai else None
        cur = con.execute(
            "INSERT INTO tasks(title, project_id, status, due, notes, created_at, updated_at, read_only, source, source_ai) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title.strip(), p["id"] if p else None, status, valid_date(due), notes or "", ts, ts, int(read_only), src, src_ai))
        return _task(con, cur.lastrowid)


READ_ONLY_REPLY = "「{title}」はリポジトリのファイルから読み取ったタスクだから、ここでは完了や未完了に変えられないよ。元のファイル{where}の done を書き換えてね。"


def source_file(task_id):
    """The TOML file a read-only task was read from (#184), or None when it is not known."""
    with connect() as con:
        row = con.execute("SELECT file FROM linked_items WHERE task_id = ? AND file IS NOT NULL AND file != '' "
                          "LIMIT 1", (task_id,)).fetchone()
    return row["file"] if row else None


def read_only_reply(task):
    path = source_file(task["id"])
    return READ_ONLY_REPLY.format(title=task["title"], where=f"（{path}）" if path else "")


class ReadOnlyTask(ValueError):
    """A read-only task (#182) is completed or reopened only by the file it was read from.
    A ValueError, so the screen (400) and MCP (isError) show the message as it is."""

    def __init__(self, task):
        super().__init__(read_only_reply(task))
        self.task = task


def update_task(task_id, title=None, status=None, due=None, project=None, notes_append=None, notes=None,
                source=None, con=None):
    """None means "leave unchanged"; due="" clears the due date; notes replaces the memo;
    notes_append adds a dated entry to the task's progress log (task_logs), not to the memo.
    A read-only task's status cannot move to or from done unless source="linked" (raises ReadOnlyTask),
    or its source allows writing back and the file was changed first (#357; linked_todos.WritebackFailed).
    con: write inside the caller's open transaction (the agent hub's release, #355)."""
    if con is None:
        with connect() as own:
            return _update_task(own, task_id, title, status, due, project, notes_append, notes, source)
    return _update_task(con, task_id, title, status, due, project, notes_append, notes, source)


def _update_task(con, task_id, title, status, due, project, notes_append, notes, source):
    task = _task(con, task_id)
    if not task:
        return None
    if (task.get("read_only") and source != "linked" and status in STATUSES and status != task["status"]
            and "done" in (status, task["status"])):
        import linked_todos  # a source that allows it takes the change into its file first (#357)
        if not linked_todos.write_back(task, status, con):
            raise ReadOnlyTask(task)
    # Only fields whose value changes are written: an unchanged update keeps rev and updated_at,
    # so it neither syncs to Google again nor reorders "recently done" (#200).
    sets, args = [], []
    if title and title.strip() != task["title"]:
        sets.append("title = ?"); args.append(title.strip())
    if status in STATUSES and status != task["status"]:
        sets.append("status = ?"); args.append(status)
    if due is not None and valid_date(due) != (task["due"] or None):
        sets.append("due = ?"); args.append(valid_date(due))
    if project:
        p = find_project(con, project)
        if p and p["id"] != task["project_id"]:
            sets.append("project_id = ?"); args.append(p["id"])
            _unarchive(con, p)
    if notes is not None and notes.strip() != (task["notes"] or ""):
        sets.append("notes = ?"); args.append(notes.strip())
    if notes_append and notes_append.strip():
        _add_task_log(con, task_id, notes_append)
    # The log alone moves neither rev nor updated_at: both are what Google ToDo sync compares,
    # and a log entry must not make a stale local edit win over a newer one on Google.
    if sets:
        sets.append("rev = rev + 1")
        sets.append("updated_at = ?"); args.append(dt.datetime.now().isoformat(timespec="microseconds"))
        con.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", (*args, task_id))
    return _task(con, task_id)


def _unarchive(con, project):
    """A task put into an archived project brings the project back to the lists (#397)."""
    if project and project["archived"]:
        con.execute("UPDATE projects SET archived = 0 WHERE id = ?", (project["id"],))


# ---- task progress log ------------------------------------------------------

LOG_SELECT = "SELECT id, task_id, body, created_at FROM task_logs"


def _add_task_log(con, task_id, body):
    return con.execute("INSERT INTO task_logs(task_id, body, created_at) VALUES(?, ?, ?)",
                       (task_id, body.strip(), now())).lastrowid


def add_task_log(task_id, body):
    """A dated entry (progress, a decision) on the task; touches neither the memo nor rev / updated_at.
    Returns the entry this call added (read in the same transaction), or None if there is no such task."""
    if not (body or "").strip():
        raise ValueError("経過メモが空です。")
    with connect() as con:
        if not _task(con, task_id):
            return None
        log_id = _add_task_log(con, task_id, body)
        return dict(con.execute(LOG_SELECT + " WHERE id = ?", (log_id,)).fetchone())


def list_task_logs(task_id, limit=None):
    """The task's log, oldest first (limit: only the newest that many)."""
    with connect() as con:
        sql = LOG_SELECT + " WHERE task_id = ? ORDER BY id DESC"
        rows = [dict(r) for r in con.execute(sql + (" LIMIT ?" if limit else ""), (task_id, limit) if limit else (task_id,))]
    return rows[::-1]


def update_task_log(log_id, body):
    if not (body or "").strip():
        raise ValueError("経過メモが空です。")
    with connect() as con:
        if not con.execute("UPDATE task_logs SET body = ? WHERE id = ?", (body.strip(), log_id)).rowcount:
            return None
        return dict(con.execute(LOG_SELECT + " WHERE id = ?", (log_id,)).fetchone())


def delete_task_log(log_id):
    with connect() as con:
        return con.execute("DELETE FROM task_logs WHERE id = ?", (log_id,)).rowcount > 0


# ---- messages ---------------------------------------------------------------

# /clear empties the table, and SQLite would then number messages from 1 again, so ratings that keep a
# message id would land on a different reply (#232). New ids continue after the highest one ever used.
NEW_MESSAGE_ID = ("(SELECT MAX(COALESCE((SELECT MAX(id) FROM messages), 0), COALESCE((SELECT CAST(value AS INTEGER) "
                  "FROM settings WHERE key = 'messages_last_id'), 0)) + 1)")


def add_message(role, content, status=None):
    with connect() as con:
        import conversation_jobs as jobs
        request_id, revision = jobs.message_metadata()
        cur = con.execute(f"INSERT INTO messages(id, role, content, created_at, status, request_id, request_revision) "
                          f"VALUES({NEW_MESSAGE_ID}, ?, ?, ?, ?, ?, ?)",
                          (role, content, now(), status, request_id, revision))
        return cur.lastrowid


def add_message_after(last_user_id, role, content, deadline=None):
    """Store only while `last_user_id` is still the newest user message (None if a message came or the chat
    was cleared): one statement, so nothing can be saved between the check and the write. deadline: a
    time.monotonic() value checked once the write lock is held (waiting for it can take a while)."""
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if deadline is not None and time.monotonic() > deadline:
            return None
        import conversation_jobs as jobs
        request_id, revision = jobs.message_metadata()
        cur = con.execute(f"INSERT INTO messages(id, role, content, created_at, status, request_id, request_revision) "
                          f"SELECT {NEW_MESSAGE_ID}, ?, ?, ?, NULL, ?, ? "
                          "WHERE (SELECT MAX(id) FROM messages WHERE role = 'user') IS ?",
                          (role, content, now(), request_id, revision, last_user_id))
        return cur.lastrowid if cur.rowcount else None


def set_message_status(message_id, status):
    with connect() as con:
        con.execute("UPDATE messages SET status = ? WHERE id = ?", (status, message_id))
        if status == "pending":
            con.execute("UPDATE messages SET wait_reason = 'model' WHERE id = ?", (message_id,))


def set_message_timing(message_id, queued_at=None, received_at=None, started_at=None, finished_at=None):
    """Keeps the first queued/received time (a waiting message is picked up again later)."""
    with connect() as con:
        con.execute("UPDATE messages SET queued_at = COALESCE(queued_at, ?), received_at = COALESCE(received_at, ?), "
                    "started_at = COALESCE(?, started_at), finished_at = COALESCE(?, finished_at) WHERE id = ?",
                    (queued_at, received_at, started_at, finished_at, message_id))


def last_timed_message(before=None):
    """The user message whose reply finished last (questions about the wait itself excluded)."""
    with connect() as con:
        sql = ("SELECT * FROM messages WHERE role = 'user' AND finished_at IS NOT NULL "
               "AND COALESCE(wait_reason, '') != 'status'")
        args = []
        if before:
            sql += " AND id < ?"
            args.append(before)
        row = con.execute(sql + " ORDER BY finished_at DESC, id DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None


def pending_messages():
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM messages WHERE status = 'pending' ORDER BY id")]


def recent_messages(limit, roles=None, before=None):
    with connect() as con:
        # 'merged': a spoken piece that was joined into the next one (#116); the joined text is stored.
        sql = ("SELECT * FROM messages WHERE NOT (role IN ('assistant','es') AND COALESCE(status,'') = 'cancelled') "
               "AND COALESCE(status,'') != 'merged'")
        args = []
        if roles:
            sql += f" AND role IN ({','.join('?' * len(roles))})"
            args.extend(roles)
        if before:
            sql += " AND id < ?"
            args.append(before)
        sql += " ORDER BY id DESC LIMIT ?"
        rows = con.execute(sql, (*args, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]


def clear_messages():
    import conversation_jobs as jobs
    jobs.clear_pending()
    with connect() as con:
        con.execute(f"INSERT INTO settings(key, value) VALUES('messages_last_id', {NEW_MESSAGE_ID} - 1) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        con.execute("DELETE FROM messages")
        con.execute("DELETE FROM settings WHERE key IN ('conversation_game', 'pending_mcp_tasks')")


# ---- memories ---------------------------------------------------------------

def add_memory(content):
    with connect() as con:
        cur = con.execute("INSERT INTO memories(content, created_at) VALUES(?, ?)", (content.strip(), now()))
        return cur.lastrowid


def list_memories():
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM memories ORDER BY id")]


def delete_memory(memory_id):
    with connect() as con:
        row = con.execute("SELECT content FROM memories WHERE id = ?", (memory_id,)).fetchone()
        if not row:
            return False
        import hashlib
        prior = con.execute("SELECT value FROM settings WHERE key = 'deleted_memory_sources'").fetchone()
        hashes = set(json.loads(prior[0] or "[]")) if prior else set()
        for source in con.execute("SELECT content FROM messages WHERE role = 'user' AND instr(content, ?) > 0",
                                  (row["content"],)):
            hashes.add(hashlib.sha256(source[0].encode("utf-8")).hexdigest())
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('deleted_memory_sources', ?)",
                    (json.dumps(sorted(hashes)),))
        return con.execute("DELETE FROM memories WHERE id = ?", (memory_id,)).rowcount > 0


# ---- handoffs ---------------------------------------------------------------

HANDOFF_SELECT = """
SELECT h.*, t.title AS task_title, p.name AS project
FROM handoffs h JOIN tasks t ON t.id = h.task_id LEFT JOIN projects p ON p.id = t.project_id
"""


def create_handoff(task_id, folder):
    with connect() as con:
        ts = now()
        cur = con.execute(
            "INSERT INTO handoffs(task_id, folder, created_at, updated_at) VALUES(?, ?, ?, ?)",
            (task_id, folder, ts, ts))
        con.execute("UPDATE tasks SET status = 'delegated', updated_at = ?, rev = rev + 1 WHERE id = ?",
                    (dt.datetime.now().isoformat(timespec="microseconds"), task_id))
        return cur.lastrowid


def get_handoff(handoff_id):
    with connect() as con:
        row = con.execute(HANDOFF_SELECT + " WHERE h.id = ?", (handoff_id,)).fetchone()
        return dict(row) if row else None


def set_handoff(handoff_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in ("prompt", "status", "result", "folder")}
    if not allowed:
        return
    with connect() as con:
        cols = ", ".join(f"{k} = ?" for k in allowed)
        con.execute(f"UPDATE handoffs SET {cols}, updated_at = ? WHERE id = ?",
                    (*allowed.values(), now(), handoff_id))


def list_handoffs(statuses=("ready", "opened"), limit=20):
    with connect() as con:
        sql = HANDOFF_SELECT + f" WHERE h.status IN ({','.join('?' * len(statuses))})" \
              " ORDER BY h.id DESC LIMIT ?"
        return [dict(r) for r in con.execute(sql, (*statuses, limit))]


def complete_handoff(handoff_id, summary, task_done=True, con=None):
    """con: inside the caller's open transaction (the agent hub's release, #355)."""
    if con is None:
        with connect() as own:
            return complete_handoff(handoff_id, summary, task_done, con=own)
    row = con.execute(HANDOFF_SELECT + " WHERE h.id = ?", (handoff_id,)).fetchone()
    if not row:
        return None
    h = dict(row)
    con.execute("UPDATE handoffs SET status = ?, result = ?, updated_at = ? WHERE id = ?",
                ("done", summary, now(), handoff_id))
    note = f"Claude Code (handoff #{handoff_id}): {summary}"
    try:
        update_task(h["task_id"], status="done" if task_done else "doing", notes_append=note, con=con)
    except ReadOnlyTask:  # the work is reported; the task itself is completed in its file
        update_task(h["task_id"], notes_append=note, con=con)
    row = con.execute(HANDOFF_SELECT + " WHERE h.id = ?", (handoff_id,)).fetchone()
    return dict(row) if row else None
