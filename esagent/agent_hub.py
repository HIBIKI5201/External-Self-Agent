"""The control hub for coding agents working in parallel on this PC (#355).

Claude Code, Codex, Gemini CLI, Antigravity ... share only who works on which project, branch, task
and paths (a session holding a lock) and short notes for each other. No conversation, no long context.

- claim:   before editing. Refused with one conflict when another live session of the same project
           holds the same task or an overlapping path (directory prefix). Otherwise registers the
           session and returns the peers and the unread notes (at most NOTICE_LIMIT).
- memo:    a note of at most MEMO_CHARS for the others (an interface change, a blocker). Extends the
           sender's sessions.
- release: done. Frees the locks, writes the summary into the task (or the handoff) and tells the cat.

Expired rows are purged before every claim, so a crashed agent's lock lasts at most its TTL.
Paths are compared case-insensitively with / separators, by whole path components.
"""
import datetime as dt
import json
import os
import posixpath
import re
import secrets
import time

import db
import local_api

DEFAULT_TTL_MIN = 30
MAX_TTL_MIN = 24 * 60
NOTICE_TTL_HOURS = 24
DONE_KEEP_HOURS = 24      # a released session is kept (status done) so its agent's read notes stay read
NOTICE_LIMIT = 5
MEMO_CHARS = 200
STATUSES = ("working", "waiting_user", "done")
WHOLE = "*"               # a path entry that locks the whole project


class HubError(ValueError):
    """Bad input: an unknown project, session or status."""


def _now():
    return dt.datetime.now()


def _iso(t):
    return t.isoformat(timespec="milliseconds")


def norm_path(path):
    """'.\\Assets\\Scripts\\Audio\\' -> 'assets/scripts/audio'. '', '.', '/', '*' -> WHOLE.
    Inner '.' and '..' are resolved ('Assets/./Audio' is 'assets/audio'); a path leaving the project is refused."""
    raw = str(path or "").strip().strip('"').replace("\\", "/")
    if raw in ("", ".", "/", "*"):
        return WHOLE
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):  # absolute: may name anything on the PC
        raise HubError(f"path must be relative to the project folder: {path}")
    p = raw.strip("/")
    if p in ("", ".", "*"):
        return WHOLE
    p = posixpath.normpath(p)
    if p == "..":
        raise HubError(f"path outside the project: {path}")
    if p.startswith("../"):
        raise HubError(f"path outside the project: {path}")
    return WHOLE if p == "." else p.casefold()


def norm_paths(paths):
    if isinstance(paths, str):
        paths = [p for p in re.split(r"[,\n]", paths)]
    out = []
    for p in paths or []:
        if str(p).strip():
            n = norm_path(p)
            if n not in out:
                out.append(n)
    return out


def paths_overlap(a, b):
    """True if one path is the other or lies inside it (component-wise)."""
    if a == WHOLE or b == WHOLE:
        return True
    pa, pb = a.split("/"), b.split("/")
    n = min(len(pa), len(pb))
    return pa[:n] == pb[:n]


def worktree_root(path):
    """The top of the Git working copy that contains path (the nearest folder with .git), or the path itself."""
    here = os.path.normpath(os.path.abspath(path))
    if not os.path.isdir(here):  # not on this PC (or not yet): compare the path as given
        return here
    probe = here
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return here
        probe = parent


def _same_dir(a, b):
    """Both inside the same working copy (a subfolder of it counts as the same)."""
    if not a or not b:
        return False
    key = lambda p: os.path.normcase(worktree_root(p)).rstrip("\\/")
    return key(a) == key(b)


def _project(con, name, cwd=None):
    """The registered project for a name, or for the folder the agent works in. Returns the row."""
    if name:
        p = db.find_project(con, name)
        if p:
            return p
        names = "、".join(r["name"] for r in con.execute("SELECT name FROM projects ORDER BY name"))
        raise HubError(f"project not found: {name} (projects: {names})")
    if cwd:
        here = os.path.normcase(os.path.abspath(cwd))
        best = None
        for p in con.execute("SELECT * FROM projects WHERE folder IS NOT NULL AND folder != ''"):
            folder = os.path.normcase(os.path.abspath(p["folder"]))
            if (here == folder or here.startswith(folder.rstrip("\\/") + os.sep)) and \
                    (best is None or len(folder) > len(os.path.normcase(best["folder"]))):
                best = p
        if best:
            return best
    raise HubError("project is required (no registered project folder contains the working directory)")


UNITY_TOPS = ("assets", "packages", "projectsettings")


def _from_project_top(paths, folder):
    """Paths as seen from the project's folder. When its Unity project is in a subfolder (#359), an agent
    working there says 'Assets/UI' and one at the top 'KillChordUnity/Assets/UI': the same place."""
    subs = db.nested_unity(folder)
    if len(subs) != 1:
        return paths
    sub = os.path.basename(subs[0]).casefold()
    return list(dict.fromkeys(f"{sub}/{p}" if p.split("/")[0] in UNITY_TOPS else p for p in paths))


def purge(con, now=None):
    now = _iso(now or _now())
    con.execute("DELETE FROM agent_sessions WHERE expires_at < ?", (now,))
    con.execute("DELETE FROM agent_notices WHERE expires_at < ?", (now,))


def _live(con, project, now):
    return [dict(r) for r in con.execute(
        "SELECT * FROM agent_sessions WHERE project = ? AND status != 'done' AND expires_at >= ? "
        "ORDER BY started_at", (project, _iso(now)))]


def _peer(s):
    out = {"session": s["session_id"], "agent": s["agent_name"], "status": s["status"]}
    if s.get("task_id"):
        out["task_id"] = s["task_id"]
    if s.get("git_branch"):
        out["branch"] = s["git_branch"]
    paths = json.loads(s.get("locked_paths") or "[]")
    if paths:
        out["paths"] = paths
    return out


def _notice(n):
    return {"from": n["from_agent"], "message": n["message"], "at": n["created_at"][:16]}


def _unread(con, project, agent, after_id):
    rows = con.execute(
        "SELECT * FROM agent_notices WHERE project = ? AND from_agent != ? AND id > ? "
        "ORDER BY id LIMIT ?", (project, agent, after_id, NOTICE_LIMIT)).fetchall()
    return [dict(r) for r in rows]  # oldest first: the rest come with the next claim or peers


def _seen(con, project, agent):
    """The newest note this agent has already been shown in this project (by any of its sessions)."""
    row = con.execute("SELECT MAX(seen_notice_id) FROM agent_sessions WHERE project = ? AND agent_name = ?",
                      (project, agent)).fetchone()
    return row[0] or 0


def _conflict(mine_task, mine_paths, mine_cwd, unity, other):
    """The reason `other` blocks this claim, or None."""
    if mine_task and other.get("task_id") and int(mine_task) == int(other["task_id"]):
        return "task"
    theirs = json.loads(other.get("locked_paths") or "[]")
    if any(paths_overlap(a, b) for a in mine_paths for b in theirs):
        return "paths"
    # Unity regenerates .meta files, recompiles and touches the Git index for the whole folder: two
    # agents in one Unity working copy break each other even on different files (design §4.3).
    if unity and _same_dir(mine_cwd, other.get("cwd")):
        return "same_worktree"
    return None


def new_session_id(agent):
    slug = re.sub(r"[^a-z0-9]+", "-", str(agent or "agent").lower()).strip("-")[:24] or "agent"
    return f"{slug}-{_now():%Y%m%d}-{secrets.token_hex(2)}"


def claim(agent_name, project=None, task_id=None, paths=None, cwd=None, git_branch=None,
          ttl_min=DEFAULT_TTL_MIN, session_id=None, handoff_id=None, notify=True):
    """Declare work before editing. See the module docstring for the answer's shape."""
    agent = str(agent_name or "").strip()[:40]
    if not agent:
        raise HubError("agent is required")
    ttl = max(1, min(MAX_TTL_MIN, int(ttl_min or DEFAULT_TTL_MIN)))
    mine_paths = norm_paths(paths)
    task_id = int(task_id) if task_id not in (None, "", 0, "0") else None
    now = _now()
    task_title = ""
    conflict_out = None
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")  # two agents claiming at once: the second sees the first
        purge(con, now)
        proj = _project(con, project, cwd)
        name, unity = proj["name"], proj["kind"] == "unity"
        if unity:
            mine_paths = _from_project_top(mine_paths, proj["folder"])
        if unity and not cwd:  # the caller's worktree, never the MCP server's own folder
            raise HubError("cwd (the worktree you edit in) is required for a Unity project")
        if task_id is not None:
            trow = con.execute("SELECT title FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not trow:
                raise HubError(f"task not found: {task_id}")
            task_title = trow["title"] or ""
        live = [s for s in _live(con, name, now) if s["session_id"] != session_id]
        for other in live:
            reason = _conflict(task_id, mine_paths, cwd, unity, other)
            if reason:
                c = {"agent": other["agent_name"], "reason": reason}
                if other.get("task_id"):
                    c["task_id"] = other["task_id"]
                if other.get("git_branch"):
                    c["branch"] = other["git_branch"]
                theirs = json.loads(other.get("locked_paths") or "[]")
                if theirs:
                    c["paths"] = theirs
                if reason == "same_worktree":
                    c["cwd"] = other.get("cwd")
                conflict_out = {"ok": False, "conflict": c}
                break
        if conflict_out is None:
            notices = _unread(con, name, agent, _seen(con, name, agent))
            seen = max([n["id"] for n in notices] + [_seen(con, name, agent)])
            sid = session_id or new_session_id(agent)
            con.execute(
                "INSERT INTO agent_sessions(session_id, agent_name, project, cwd, git_branch, task_id, handoff_id, "
                "locked_paths, status, seen_notice_id, started_at, last_heartbeat, expires_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'working', ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET agent_name = excluded.agent_name, project = excluded.project, "
                "cwd = excluded.cwd, git_branch = excluded.git_branch, task_id = excluded.task_id, "
                "handoff_id = excluded.handoff_id, locked_paths = excluded.locked_paths, status = 'working', "
                "seen_notice_id = excluded.seen_notice_id, last_heartbeat = excluded.last_heartbeat, "
                "expires_at = excluded.expires_at",
                (sid, agent, name, cwd or None, (git_branch or "").strip() or None, task_id,
                 int(handoff_id) if handoff_id else None, json.dumps(mine_paths, ensure_ascii=False), seen,
                 _iso(now), _iso(now), _iso(now + dt.timedelta(minutes=ttl))))
    if conflict_out is not None:
        if notify:
            try:
                local_api.notify_es(f"{name} でロックがぶつかって止まったよ", source_ai=agent, event="conflict")
            except Exception:
                pass
        return conflict_out
    if notify:
        if task_title:
            msg = f"{name}「{task_title[:40]}」の作業を始めたよ"
        elif mine_paths and mine_paths != [WHOLE]:
            msg = f"{name}（{mine_paths[0][:40]}）の作業を始めたよ"
        else:
            msg = f"{name} の作業を始めたよ"
        try:
            local_api.notify_es(msg, source_ai=agent, event="claim")
        except Exception:
            pass
    out = {"ok": True, "session": sid, "project": name, "ttl_min": ttl}
    if live:
        out["peers"] = [_peer(s) for s in live]
    if notices:
        out["notices"] = [_notice(n) for n in notices]
    return out


def _session(con, session_id):
    row = con.execute("SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not row:
        raise HubError(f"session not found: {session_id}")
    return dict(row)


def heartbeat(session_id, status=None, ttl_min=DEFAULT_TTL_MIN, waiting=None, notify=True):
    """Keep a session alive; optionally mark it waiting_user (blocked on the human) or working again."""
    if waiting is not None and status is None:
        status = "waiting_user" if waiting else "working"
    if status is not None and status not in ("working", "waiting_user"):
        raise HubError("status must be working or waiting_user")
    now = _now()
    ttl = max(1, min(MAX_TTL_MIN, int(ttl_min or DEFAULT_TTL_MIN)))
    with db.connect() as con:
        s = _session(con, session_id)
        if s["status"] == "done":
            raise HubError(f"session already released: {session_id}")
        cur = con.execute("UPDATE agent_sessions SET status = COALESCE(?, status), last_heartbeat = ?, expires_at = ? "
                          "WHERE session_id = ? AND status != 'done'",
                          (status, _iso(now), _iso(now + dt.timedelta(minutes=ttl)), session_id))
        if not cur.rowcount:  # released meanwhile (from the screen): never bring it back
            raise HubError(f"session already released: {session_id}")
    new_status = status or s["status"]
    if notify and new_status == "waiting_user" and s["status"] != "waiting_user":
        try:
            local_api.notify_es(f"{s['project']}: 確認待ちで止まってるよ", source_ai=s["agent_name"], event="waiting")
        except Exception:
            pass
    return {"ok": True, "session": session_id, "status": new_status}


def memo(project, from_agent, message, session_id=None, cwd=None):
    """Leave a short note for the other agents of the project; extends the sender's live sessions."""
    agent = str(from_agent or "").strip()[:40]
    text = re.sub(r"\s+", " ", str(message or "")).strip()
    if not agent or not text:
        raise HubError("agent and message are required")
    if len(text) > MEMO_CHARS:
        raise HubError(f"message is longer than {MEMO_CHARS} characters ({len(text)})")
    now = _now()
    with db.connect() as con:
        if session_id and not project:
            project = _session(con, session_id)["project"]
        name = _project(con, project, cwd)["name"]
        cur = con.execute("INSERT INTO agent_notices(project, from_agent, message, created_at, expires_at) "
                          "VALUES(?, ?, ?, ?, ?)", (name, agent, text, _iso(now),
                                                     _iso(now + dt.timedelta(hours=NOTICE_TTL_HOURS))))
        mine = "session_id = ?" if session_id else "project = ? AND agent_name = ?"
        args = (session_id,) if session_id else (name, agent)
        for s in con.execute(f"SELECT session_id, last_heartbeat, expires_at FROM agent_sessions "
                             f"WHERE {mine} AND status != 'done'", args).fetchall():
            ttl = dt.datetime.fromisoformat(s["expires_at"]) - dt.datetime.fromisoformat(s["last_heartbeat"])
            # Only the lease: notes count as read when claim or peers has returned them.
            con.execute("UPDATE agent_sessions SET last_heartbeat = ?, expires_at = ? WHERE session_id = ?",
                        (_iso(now), _iso(now + max(ttl, dt.timedelta(minutes=1))), s["session_id"]))
    return {"ok": True, "id": cur.lastrowid, "project": name}


def peers(project=None, cwd=None, agent=None):
    """The live sessions of a project and, for `agent`, its unread notes (marking them read)."""
    now = _now()
    with db.connect() as con:
        purge(con, now)
        name = _project(con, project, cwd)["name"]
        live = _live(con, name, now)
        out = {"project": name, "peers": [_peer(s) for s in live if s["agent_name"] != agent] if agent
               else [_peer(s) for s in live]}
        if agent:
            notices = _unread(con, name, agent, _seen(con, name, agent))
            if notices:
                out["notices"] = [_notice(n) for n in notices]
                con.execute("UPDATE agent_sessions SET seen_notice_id = MAX(seen_notice_id, ?) "
                            "WHERE project = ? AND agent_name = ?", (notices[-1]["id"], name, agent))
    return out


def release(session_id, summary="", task_done=True, notify=True):
    """Work finished: free the locks, record the summary on the task (or handoff), tell the cat.
    The session's end and the task's record are one transaction: if the record fails, the lock is still
    held and nothing was written, so the release can simply be retried; a second release finds it done."""
    summary = re.sub(r"\s+", " ", str(summary or "")).strip()[:1000]
    now = _now()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")  # read the status and end the session with no one in between
        s = _session(con, session_id)
        if s["status"] == "done":
            return {"ok": True, "session": session_id, "already": True}
        out = _record_release(con, s, summary, task_done)
        con.execute("UPDATE agent_sessions SET status = 'done', locked_paths = '[]', last_heartbeat = ?, "
                    "expires_at = ? WHERE session_id = ?",
                    (_iso(now), _iso(now + dt.timedelta(hours=DONE_KEEP_HOURS)), session_id))
    if out.pop("changed", False):
        local_api.poke()
    if notify:
        what = summary[:120] if summary else "作業を終えたよ"
        out["notified"] = local_api.notify_es(f"{s['project']}: {what}", s["agent_name"], event="done").get("delivered_live", False)
    return out


def _record_release(con, s, summary, task_done):
    """The summary goes on the handoff or the task, inside the release's transaction."""
    out = {"ok": True, "session": s["session_id"]}
    changed = False
    if s.get("handoff_id"):
        h = db.complete_handoff(s["handoff_id"], summary or "完了", task_done=task_done, con=con)
        out["handoff"] = bool(h)
        changed = bool(h)
    elif s.get("task_id"):
        note = f"[{s['agent_name']}] {summary}" if summary else f"[{s['agent_name']}] 作業を終えた"
        try:
            t = db.update_task(s["task_id"], status="done" if task_done else None, notes_append=note, con=con)
        except db.ReadOnlyTask as e:  # completed in its own file; the report still goes on the task
            t = db.update_task(s["task_id"], notes_append=note, con=con)
            out["read_only"] = True
            out["read_only_reason"] = str(e)  # where to complete it, or why writing back failed (#357)
        out["task"] = {"id": s["task_id"], "status": t["status"]} if t else None
        changed = bool(t)
    out["changed"] = changed
    return out


def force_release(session_id, by="user"):
    """The person frees a stuck session from the screen. The task is left as it is; the other agents
    get a note so they know the lock was taken away."""
    now = _now()
    with db.connect() as con:
        s = _session(con, session_id)
        con.execute("UPDATE agent_sessions SET status = 'done', locked_paths = '[]', last_heartbeat = ?, "
                    "expires_at = ? WHERE session_id = ?",
                    (_iso(now), _iso(now + dt.timedelta(hours=DONE_KEEP_HOURS)), session_id))
        if s["status"] != "done":
            con.execute("INSERT INTO agent_notices(project, from_agent, message, created_at, expires_at) "
                        "VALUES(?, ?, ?, ?, ?)",
                        (s["project"], by, f"{s['agent_name']} のロック（{session_id}）を人が解放した",
                         _iso(now), _iso(now + dt.timedelta(hours=NOTICE_TTL_HOURS))))
    return {"ok": True, "session": session_id}


def snapshot(notice_limit=10):
    """Every live session with its paths, and the latest notes: the screen's control panel."""
    now = _now()
    with db.connect() as con:
        sessions = [dict(r) for r in con.execute(
            "SELECT * FROM agent_sessions WHERE status != 'done' AND expires_at >= ? "
            "ORDER BY project, started_at", (_iso(now),))]
        notices = [dict(r) for r in con.execute(
            "SELECT * FROM agent_notices WHERE expires_at >= ? ORDER BY id DESC LIMIT ?",
            (_iso(now), notice_limit))]
    for s in sessions:
        s["locked_paths"] = json.loads(s.get("locked_paths") or "[]")
        s.pop("seen_notice_id", None)
    return {"agents": sessions, "notices": notices, "now": _iso(now)}


# ---- generic exclusive resource locks (FIFO queue, #364) -----------------------------------

RESOURCE_SCOPES = ("project", "global")
RESOURCE_DEFAULT_TTL_MIN = 5
RESOURCE_DEFAULT_WAIT_SEC = 180
RESOURCE_POLL_SEC = 0.5


def _norm_resource_key(key):
    raw = re.sub(r"\s+", "-", str(key or "").strip().lower())
    raw = raw[:80]
    if not raw:
        raise HubError("resource is required")
    return raw


def _norm_scope(scope):
    sc = str(scope or "project").strip().lower()
    if sc not in RESOURCE_SCOPES:
        raise HubError(f"scope must be project or global (got: {scope})")
    return sc


def _resolve_resource_project(con, scope, project=None, cwd=None):
    if scope == "global":
        return ""
    if project:
        p = db.find_project(con, project)
        return p["name"] if p else str(project).strip()[:80]
    if cwd:
        here = os.path.normcase(os.path.abspath(cwd))
        best = None
        for p in con.execute("SELECT * FROM projects WHERE folder IS NOT NULL AND folder != ''"):
            folder = os.path.normcase(os.path.abspath(p["folder"]))
            if (here == folder or here.startswith(folder.rstrip("\\/") + os.sep)) and \
                    (best is None or len(folder) > len(os.path.normcase(best["folder"]))):
                best = p
        if best:
            return best["name"]
        base = os.path.basename(worktree_root(cwd).rstrip("\\/"))
        if base:
            return base.casefold()[:80]
    return "default"


def new_owner_id(agent="agent"):
    slug = re.sub(r"[^a-z0-9]+", "-", str(agent or "agent").lower()).strip("-")[:20] or "agent"
    return f"{slug}-{os.getpid()}-{secrets.token_hex(3)}"


def purge_resources(con, now=None):
    now_iso = _iso(now or _now())
    con.execute("DELETE FROM resource_locks WHERE expires_at < ?", (now_iso,))


def _remaining_sec(expires_at, now):
    try:
        rem = (dt.datetime.fromisoformat(expires_at) - now).total_seconds()
        return max(0, int(round(rem)))
    except ValueError:
        return 0


def _resource_conflict(res, sc, proj, holder, waiting, now):
    top = holder or (waiting[0] if waiting else None)
    return {
        "resource": res,
        "scope": sc,
        "project": proj,
        "holder": top["agent_name"] if top else "",
        "owner": top["owner_id"] if top else "",
        "remaining_sec": _remaining_sec(top["expires_at"], now) if top else 0,
        "waiting_count": len(waiting),
        "note": (top.get("note") or "") if top else "",
    }


def _try_acquire_step(res, sc, proj, owner, agent, ttl, note, now, waiting_id):
    """Single atomic check/promote/enqueue step inside BEGIN IMMEDIATE."""
    held_exp = _iso(now + dt.timedelta(minutes=ttl))
    wait_exp = _iso(now + dt.timedelta(minutes=min(ttl, 1)))
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        purge_resources(con, now)
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM resource_locks WHERE scope = ? AND project = ? AND resource_key = ? ORDER BY id ASC",
            (sc, proj, res),
        )]
        held = next((r for r in rows if r["status"] == "held"), None)
        waiting = [r for r in rows if r["status"] == "waiting"]

        if held and held["owner_id"] == owner:
            con.execute("UPDATE resource_locks SET expires_at = ?, note = COALESCE(NULLIF(?, ''), note) WHERE id = ?",
                        (held_exp, note, held["id"]))
            if waiting_id is not None and waiting_id != held["id"]:
                con.execute("DELETE FROM resource_locks WHERE id = ? AND status = 'waiting'", (waiting_id,))
            return "acquired", held["id"], None

        can_take = (held is None) and (not waiting or waiting[0]["owner_id"] == owner)
        if can_take:
            if waiting and waiting[0]["owner_id"] == owner:
                rid = waiting[0]["id"]
                con.execute("UPDATE resource_locks SET status = 'held', expires_at = ?, note = ? WHERE id = ?",
                            (held_exp, note, rid))
            else:
                if waiting_id is not None:
                    con.execute("DELETE FROM resource_locks WHERE id = ? AND status = 'waiting'", (waiting_id,))
                cur = con.execute(
                    "INSERT INTO resource_locks(resource_key, scope, project, owner_id, agent_name, status, note, created_at, expires_at) "
                    "VALUES(?, ?, ?, ?, ?, 'held', ?, ?, ?)",
                    (res, sc, proj, owner, agent, note, _iso(now), held_exp),
                )
                rid = cur.lastrowid
            return "acquired", rid, None

        if waiting_id is not None:
            mine = next((r for r in waiting if r["id"] == waiting_id), None)
            if mine is not None:
                con.execute("UPDATE resource_locks SET expires_at = ? WHERE id = ?", (wait_exp, waiting_id))
            else:
                cur = con.execute(
                    "INSERT INTO resource_locks(resource_key, scope, project, owner_id, agent_name, status, note, created_at, expires_at) "
                    "VALUES(?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
                    (res, sc, proj, owner, agent, note, _iso(now), wait_exp),
                )
                waiting_id = cur.lastrowid
        else:
            existing = next((r for r in waiting if r["owner_id"] == owner), None)
            if existing is not None:
                waiting_id = existing["id"]
                con.execute("UPDATE resource_locks SET expires_at = ? WHERE id = ?", (wait_exp, waiting_id))
            else:
                cur = con.execute(
                    "INSERT INTO resource_locks(resource_key, scope, project, owner_id, agent_name, status, note, created_at, expires_at) "
                    "VALUES(?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
                    (res, sc, proj, owner, agent, note, _iso(now), wait_exp),
                )
                waiting_id = cur.lastrowid

        conflict = _resource_conflict(res, sc, proj, held, waiting, now)
        return "waiting", waiting_id, conflict


def acquire_resource(resource_key, agent_name, scope="project", project="", owner_id=None,
                     ttl_min=RESOURCE_DEFAULT_TTL_MIN, wait_sec=0, note="", cwd=None,
                     poll_sec=RESOURCE_POLL_SEC, notify=True):
    """Acquire an exclusive resource lock, optionally polling in FIFO order up to wait_sec."""
    res = _norm_resource_key(resource_key)
    sc = _norm_scope(scope)
    agent = str(agent_name or "").strip()[:40]
    if not agent:
        raise HubError("agent is required")
    owner = str(owner_id or "").strip()[:80] or new_owner_id(agent)
    ttl = max(1, min(MAX_TTL_MIN, int(ttl_min or RESOURCE_DEFAULT_TTL_MIN)))
    wait_limit = max(0.0, float(wait_sec or 0))
    poll = max(0.02, float(poll_sec or RESOURCE_POLL_SEC))
    note_text = re.sub(r"\s+", " ", str(note or "")).strip()[:200]

    with db.connect() as con:
        proj = _resolve_resource_project(con, sc, project=project, cwd=cwd)

    start_mono = time.monotonic()
    now = _now()
    if wait_limit <= 0:
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            purge_resources(con, now)
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM resource_locks WHERE scope = ? AND project = ? AND resource_key = ? ORDER BY id ASC",
                (sc, proj, res),
            )]
            held = next((r for r in rows if r["status"] == "held"), None)
            waiting = [r for r in rows if r["status"] == "waiting"]
            held_exp = _iso(now + dt.timedelta(minutes=ttl))
            if held and held["owner_id"] == owner:
                con.execute("UPDATE resource_locks SET expires_at = ?, note = COALESCE(NULLIF(?, ''), note) WHERE id = ?",
                            (held_exp, note_text, held["id"]))
                rid = held["id"]
                conflict = None
            elif held is None and (not waiting or waiting[0]["owner_id"] == owner):
                if waiting and waiting[0]["owner_id"] == owner:
                    rid = waiting[0]["id"]
                    con.execute("UPDATE resource_locks SET status = 'held', expires_at = ?, note = ? WHERE id = ?",
                                (held_exp, note_text, rid))
                else:
                    cur = con.execute(
                        "INSERT INTO resource_locks(resource_key, scope, project, owner_id, agent_name, status, note, created_at, expires_at) "
                        "VALUES(?, ?, ?, ?, ?, 'held', ?, ?, ?)",
                        (res, sc, proj, owner, agent, note_text, _iso(now), held_exp),
                    )
                    rid = cur.lastrowid
                conflict = None
            else:
                rid = None
                conflict = _resource_conflict(res, sc, proj, held, waiting, now)
        if conflict is not None:
            return {"ok": False, "conflict": conflict}
        return {"ok": True, "resource": res, "scope": sc, "project": proj, "owner": owner,
                "agent": agent, "id": rid, "expires_at": held_exp, "waited_sec": 0.0}

    waiting_id = None
    acquired = False
    last_conflict = None
    try:
        while True:
            now = _now()
            state, row_id, conflict = _try_acquire_step(res, sc, proj, owner, agent, ttl, note_text, now, waiting_id)
            if state == "acquired":
                acquired = True
                held_exp = _iso(now + dt.timedelta(minutes=ttl))
                waited = round(time.monotonic() - start_mono, 2)
                return {"ok": True, "resource": res, "scope": sc, "project": proj, "owner": owner,
                        "agent": agent, "id": row_id, "expires_at": held_exp, "waited_sec": waited}
            waiting_id = row_id
            last_conflict = conflict
            elapsed = time.monotonic() - start_mono
            if elapsed >= wait_limit:
                break
            time.sleep(min(poll, max(0.01, wait_limit - elapsed)))
    finally:
        if not acquired and waiting_id is not None:
            try:
                with db.connect() as con:
                    con.execute("DELETE FROM resource_locks WHERE id = ? AND status = 'waiting'", (waiting_id,))
            except Exception:
                pass

    if notify:
        try:
            local_api.notify_es(f"リソース「{res}」の順番待ちがタイムアウトしたよ", source_ai=agent, event="waiting")
        except Exception:
            pass
    return {"ok": False, "timeout": True, "conflict": last_conflict or {"resource": res, "scope": sc, "project": proj}}


def extend_resource(resource_key, owner_id, scope="project", project="", ttl_min=RESOURCE_DEFAULT_TTL_MIN, cwd=None):
    """Extend an active held resource lock for `owner_id`."""
    res = _norm_resource_key(resource_key)
    sc = _norm_scope(scope)
    owner = str(owner_id or "").strip()[:80]
    if not owner:
        return False
    ttl = max(1, min(MAX_TTL_MIN, int(ttl_min or RESOURCE_DEFAULT_TTL_MIN)))
    now = _now()
    with db.connect() as con:
        proj = _resolve_resource_project(con, sc, project=project, cwd=cwd)
        cur = con.execute(
            "UPDATE resource_locks SET expires_at = ? "
            "WHERE scope = ? AND project = ? AND resource_key = ? AND owner_id = ? AND status = 'held'",
            (_iso(now + dt.timedelta(minutes=ttl)), sc, proj, res, owner),
        )
        return cur.rowcount > 0


def release_resource(resource_key, owner_id=None, scope="project", project="", force=False, cwd=None):
    """Release a held or waiting lock for `owner_id`, or all locks on that resource when force=True."""
    res = _norm_resource_key(resource_key)
    sc = _norm_scope(scope)
    owner = str(owner_id or "").strip()[:80]
    if not force and not owner:
        raise HubError("owner is required unless --force is set")
    now = _now()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        purge_resources(con, now)
        proj = _resolve_resource_project(con, sc, project=project, cwd=cwd)
        if force:
            cur = con.execute(
                "DELETE FROM resource_locks WHERE scope = ? AND project = ? AND resource_key = ?",
                (sc, proj, res),
            )
        else:
            cur = con.execute(
                "DELETE FROM resource_locks WHERE scope = ? AND project = ? AND resource_key = ? AND owner_id = ?",
                (sc, proj, res, owner),
            )
    return {"ok": True, "resource": res, "scope": sc, "project": proj, "released": cur.rowcount, "force": bool(force)}


def release_owner_resources(owner_id):
    """Release every held or waiting resource lock owned by `owner_id` (used by hook --phase stop)."""
    owner = str(owner_id or "").strip()[:80]
    if not owner:
        return {"ok": True, "owner": "", "released": 0}
    now = _now()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        purge_resources(con, now)
        cur = con.execute("DELETE FROM resource_locks WHERE owner_id = ?", (owner,))
    return {"ok": True, "owner": owner, "released": cur.rowcount}


def list_resources(project=None, cwd=None):
    """Return all live held/waiting resource locks grouped by (scope, project, resource_key)."""
    now = _now()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        purge_resources(con, now)
        if project:
            proj = _resolve_resource_project(con, "project", project=project, cwd=cwd)
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM resource_locks WHERE project = ? OR scope = 'global' ORDER BY id ASC", (proj,))]
        else:
            rows = [dict(r) for r in con.execute("SELECT * FROM resource_locks ORDER BY id ASC")]

    grouped = {}
    for r in rows:
        r["remaining_sec"] = _remaining_sec(r["expires_at"], now)
        key = (r["scope"], r["project"], r["resource_key"])
        entry = grouped.setdefault(key, {
            "resource": r["resource_key"],
            "scope": r["scope"],
            "project": r["project"],
            "holder": None,
            "waiting": [],
            "waiting_count": 0,
        })
        if r["status"] == "held" and entry["holder"] is None:
            entry["holder"] = {
                "owner": r["owner_id"],
                "agent": r["agent_name"],
                "note": r["note"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "remaining_sec": r["remaining_sec"],
            }
        else:
            entry["waiting"].append({
                "id": r["id"],
                "owner": r["owner_id"],
                "agent": r["agent_name"],
                "note": r["note"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "remaining_sec": r["remaining_sec"],
            })
            entry["waiting_count"] += 1
    return {"ok": True, "resources": list(grouped.values()), "locks": rows, "now": _iso(now)}
