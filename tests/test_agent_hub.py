"""The control hub for parallel coding agents (#355): claim / memo / release, TTL purge,
path-prefix and task conflicts, the MCP worker mode and the CLI."""
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from unittest.mock import patch

import agent_cli
import agent_hub
import conversation_jobs as jobs
import db
import local_api
import mcp_server
import project_setup
from support import ROOT, Sandbox


def _projects(folder=None):
    with db.connect() as con:
        con.execute("INSERT OR IGNORE INTO projects(name, kind, folder) VALUES('SymphonyKillChord', 'unity', ?)",
                    (folder,))
        con.execute("INSERT OR IGNORE INTO projects(name, kind) VALUES('就活', 'jobhunt')")


def test_hub_tables_are_scratch_and_created():
    with Sandbox(copy_real=False):
        with db.connect() as con:
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"agent_sessions", "agent_notices"} <= names
    assert {"agent_sessions", "agent_notices"} <= jobs.SCRATCH_TABLES
    assert jobs.durable("INSERT INTO agent_sessions(session_id) VALUES('x')") is False
    assert jobs.durable("DELETE FROM agent_notices WHERE id = 1") is False


def test_paths_overlap_by_directory_prefix():
    n = agent_hub.norm_path
    assert n(".\\Assets\\Scripts\\Audio\\") == "assets/scripts/audio"
    assert n("") == n(".") == n("/") == agent_hub.WHOLE
    ov = agent_hub.paths_overlap
    assert ov(n("Assets/Scripts/Audio/"), n("assets/scripts/audio/Beat.cs"))
    assert ov(n("Assets/Scripts/Audio/Beat.cs"), n("Assets/Scripts/Audio"))
    assert not ov(n("Assets/Scripts/Aud"), n("Assets/Scripts/Audio"))  # whole components only
    assert not ov(n("Assets/Scripts/UI"), n("Assets/Scripts/Audio"))
    assert ov(n("."), n("Assets/Anything"))
    assert agent_hub.norm_paths("Assets/A, Assets/B") == ["assets/a", "assets/b"]
    assert n("Assets/./Audio") == n("Assets/Tmp/../Audio") == "assets/audio"
    assert not ov(n("Assets/A"), n("Assets/AB"))
    for bad in ("../Other", "Assets/../../x", "C:/Windows", "C:\\Windows", "/etc/passwd", "\\\\server\\share"):
        try:
            n(bad)
            raise AssertionError(f"{bad} leaves the project")
        except agent_hub.HubError:
            pass


def test_claim_conflicts_on_task_and_paths_and_returns_peers_and_notices():
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("ジャンプ修正", project="SymphonyKillChord")
        other = db.add_task("音ズレ修正", project="SymphonyKillChord")
        a = agent_hub.claim("codex-2", "SymphonyKillChord", task_id=task["id"], paths=["Assets/Scripts/Audio/"],
                            cwd="C:/wt/a", git_branch="feat/sync")
        assert a["ok"] and a["session"].startswith("codex-2-") and "peers" not in a

        same_task = agent_hub.claim("claude", "symphonykillchord", task_id=task["id"], paths=["Docs/"], cwd="C:/wt/b")
        assert same_task == {"ok": False, "conflict": {"agent": "codex-2", "reason": "task", "task_id": task["id"],
                                                       "branch": "feat/sync", "paths": ["assets/scripts/audio"]}}
        inside = agent_hub.claim("claude", "SymphonyKillChord", task_id=other["id"],
                                 paths=["Assets/Scripts/Audio/Beat.cs"], cwd="C:/wt/b")
        assert not inside["ok"] and inside["conflict"]["reason"] == "paths"
        # Unity: the same working folder breaks the other agent even on other files (design §4.3).
        same_dir = agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/UI/"], cwd="C:/wt/a")
        assert not same_dir["ok"] and same_dir["conflict"]["reason"] == "same_worktree"

        agent_hub.memo("SymphonyKillChord", "codex-2", "IBeatSyncにGetPhase追加")
        b = agent_hub.claim("claude", "SymphonyKillChord", task_id=other["id"], paths=["Assets/UI/"], cwd="C:/wt/b")
        assert b["ok"] and b["peers"][0]["agent"] == "codex-2" and b["peers"][0]["paths"] == ["assets/scripts/audio"]
        assert [n["message"] for n in b["notices"]] == ["IBeatSyncにGetPhase追加"]
        # Read once: the same agent's next claim does not show the note again, its own notes never.
        agent_hub.release(b["session"], "UI 直した", notify=False)
        again = agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/UI/"], cwd="C:/wt/b")
        assert again["ok"] and "notices" not in again
        assert "notices" not in agent_hub.peers("SymphonyKillChord", agent="codex-2")

        # A conflict answer is one short line of compact JSON.
        assert len(mcp_server.dumps(same_task)) < 160


def test_expired_sessions_are_purged_before_claim():
    with Sandbox(copy_real=False):
        _projects()
        old = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/"], cwd="C:/wt/a", ttl_min=5)
        later = dt.datetime.now() + dt.timedelta(minutes=6)
        with patch.object(agent_hub, "_now", return_value=later):
            c = agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/Audio"], cwd="C:/wt/b")
        assert c["ok"], c
        with db.connect() as con:
            assert not con.execute("SELECT 1 FROM agent_sessions WHERE session_id = ?", (old["session"],)).fetchone()


def test_memo_extends_heartbeat_and_rejects_long_text():
    with Sandbox(copy_real=False):
        _projects()
        s = agent_hub.claim("claude", "SymphonyKillChord", paths=["A/"], ttl_min=10, cwd="C:/wt/a")
        later = dt.datetime.now() + dt.timedelta(minutes=8)
        with patch.object(agent_hub, "_now", return_value=later):
            agent_hub.memo("SymphonyKillChord", "claude", "共有メモ")
        with db.connect() as con:
            row = con.execute("SELECT * FROM agent_sessions WHERE session_id = ?", (s["session"],)).fetchone()
        assert row["expires_at"] > (later + dt.timedelta(minutes=9)).isoformat()
        try:
            agent_hub.memo("SymphonyKillChord", "claude", "あ" * 201)
            raise AssertionError("a memo over 200 characters must be refused")
        except agent_hub.HubError:
            pass
        try:
            agent_hub.claim("claude", "存在しない案件", paths=["A"])
            raise AssertionError("an unknown project must be refused with the names")
        except agent_hub.HubError as e:
            assert "SymphonyKillChord" in str(e)


def test_release_updates_task_frees_lock_and_notifies_es():
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("同期修正", project="SymphonyKillChord")
        s = agent_hub.claim("claude", "SymphonyKillChord", task_id=task["id"], paths=["Assets/"], cwd="C:/wt/a")
        sent = []
        with patch.object(local_api, "post", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            r = agent_hub.release(s["session"], "同期修正完了・テスト通過")
        assert r["ok"] and r["task"]["status"] == "done" and r["notified"]
        assert "同期修正完了・テスト通過" in db.get_task(task["id"])["notes"]
        assert [p for p, _ in sent] == ["/api/poke", "/api/es/notify"]
        assert "同期修正完了" in sent[1][1]["message"]
        assert agent_hub.claim("codex", "SymphonyKillChord", task_id=task["id"], paths=["Assets/"], cwd="C:/wt/b")["ok"]
        assert agent_hub.release(s["session"])["already"]


def test_release_can_be_retried_after_the_task_write_fails():
    """The record and the session's end are one transaction: a failed record keeps the lock and writes nothing."""
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("再試行", project="SymphonyKillChord")
        s = agent_hub.claim("claude", "SymphonyKillChord", task_id=task["id"], paths=["Assets/"], cwd="C:/wt/a")
        real = db.update_task

        def write_then_fail(*a, **k):
            real(*a, **k)  # the note is written inside the transaction, then the release fails
            raise db.sqlite3.OperationalError("database is locked")
        with patch.object(local_api, "post", return_value=True) as post:
            with patch.object(db, "update_task", side_effect=write_then_fail):
                try:
                    agent_hub.release(s["session"], "要約")
                    raise AssertionError("the failure must surface")
                except db.sqlite3.OperationalError:
                    pass
            assert not post.called, "nothing is announced for a release that did not happen"
            assert "要約" not in (db.get_task(task["id"])["notes"] or ""), "rolled back with the session"
            other = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/X"], cwd="C:/wt/b")
            assert not other["ok"], "the lock is still held after the failed release"
            r = agent_hub.release(s["session"], "要約")
        assert r["task"]["status"] == "done" and db.get_task(task["id"])["notes"].count("要約") == 1
        assert agent_hub.release(s["session"], "要約")["already"]
        assert db.get_task(task["id"])["notes"].count("要約") == 1


def test_release_under_a_real_database_lock_records_once_after_the_lock_goes():
    import sqlite3
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("ロック中の完了", project="SymphonyKillChord")
        s = agent_hub.claim("claude", "SymphonyKillChord", task_id=task["id"], paths=["Assets/"], cwd="C:/wt/a")
        holder = sqlite3.connect(db.DB_PATH)
        holder.execute("BEGIN IMMEDIATE")  # another process holds the write lock
        real_connect = sqlite3.connect
        quick = lambda path, *a, **k: real_connect(path, *a, **{**k, "timeout": 0.1})
        try:
            with patch.object(local_api, "post", return_value=True), patch.object(db.sqlite3, "connect", quick):
                try:
                    agent_hub.release(s["session"], "ロック後の要約")
                    raise AssertionError("the locked database must surface")
                except sqlite3.OperationalError:
                    pass
        finally:
            holder.rollback()
            holder.close()
        assert "ロック後の要約" not in (db.get_task(task["id"])["notes"] or "")
        assert [a["session_id"] for a in agent_hub.snapshot()["agents"]] == [s["session"]], "still held"
        with patch.object(local_api, "post", return_value=True):
            assert agent_hub.release(s["session"], "ロック後の要約")["task"]["status"] == "done"
            assert agent_hub.release(s["session"], "ロック後の要約")["already"]
        assert db.get_task(task["id"])["notes"].count("ロック後の要約") == 1


def test_a_claim_during_a_failing_release_waits_and_then_still_sees_the_lock():
    import sqlite3
    import threading
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("記録中に割り込まれる", project="SymphonyKillChord")
        s = agent_hub.claim("claude", "SymphonyKillChord", task_id=task["id"], paths=["Assets/"], cwd="C:/wt/a")
        recording, fail_now = threading.Event(), threading.Event()
        real_record = agent_hub._record_release

        def slow_then_broken(con, row, summary, task_done):
            real_record(con, row, summary, task_done)  # the summary is written inside the transaction ...
            recording.set()
            fail_now.wait(5)
            raise RuntimeError("記録に失敗した")  # ... and then the record fails
        errors = []

        def run_release():
            try:
                agent_hub.release(s["session"], "途中で失敗する要約")
            except RuntimeError as e:
                errors.append(e)
        with patch.object(local_api, "post", return_value=True), \
                patch.object(agent_hub, "_record_release", side_effect=slow_then_broken):
            worker = threading.Thread(target=run_release)
            worker.start()
            assert recording.wait(5), "release must reach the record"
            real_connect = sqlite3.connect
            quick = lambda path, *a, **k: real_connect(path, *a, **{**k, "timeout": 0.1})
            try:
                with patch.object(db.sqlite3, "connect", quick):
                    try:
                        agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/Scripts/"], cwd="C:/wt/b")
                        raise AssertionError("a claim must not slip in while release holds the write lock")
                    except sqlite3.OperationalError:
                        pass
            finally:
                fail_now.set()
                worker.join(5)
        assert len(errors) == 1, "the failed record surfaces to the caller"
        assert "途中で失敗する要約" not in (db.get_task(task["id"])["notes"] or ""), "nothing half-written"
        again = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/Scripts/"], cwd="C:/wt/b")
        assert not again["ok"] and again["conflict"]["agent"] == "claude", again
        assert [a["session_id"] for a in agent_hub.snapshot()["agents"]] == [s["session"]], "still held"


def test_heartbeat_never_revives_a_released_session():
    with Sandbox(copy_real=False):
        _projects()
        s = agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/"], cwd="C:/wt/a")
        real = agent_hub._session

        def read_then_released(con, sid):
            row = real(con, sid)  # heartbeat has read "working" ...
            with patch.object(agent_hub, "_session", real):
                agent_hub.force_release(sid)  # ... and the person frees it from the screen before the update
            return row
        with patch.object(agent_hub, "_session", side_effect=read_then_released):
            try:
                agent_hub.heartbeat(s["session"], status="working")
                raise AssertionError("a released session must stay released")
            except agent_hub.HubError:
                pass
        assert agent_hub.snapshot()["agents"] == []
        assert agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/"], cwd="C:/wt/a")["ok"]


def test_unread_notes_come_oldest_first_and_sending_a_memo_marks_nothing_read():
    with Sandbox(copy_real=False):
        _projects()
        a = agent_hub.claim("claude", "SymphonyKillChord", paths=["A/"], cwd="C:/wt/a")
        for i in range(7):
            agent_hub.memo("SymphonyKillChord", "codex", f"連絡{i}")
        agent_hub.memo("SymphonyKillChord", "claude", "自分の連絡", session_id=a["session"])
        first = agent_hub.peers("SymphonyKillChord", agent="claude")
        assert [n["message"] for n in first["notices"]] == [f"連絡{i}" for i in range(5)]
        second = agent_hub.peers("SymphonyKillChord", agent="claude")
        assert [n["message"] for n in second["notices"]] == ["連絡5", "連絡6"]
        assert "notices" not in agent_hub.peers("SymphonyKillChord", agent="claude")


def test_unity_claims_need_a_worktree_and_subfolders_share_it():
    with Sandbox(copy_real=False) as sb:
        folder = os.path.join(sb.dir, "Game")
        os.makedirs(os.path.join(folder, "Assets"))
        os.makedirs(os.path.join(folder, ".git"))
        _projects(folder)
        try:
            agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/A"])
            raise AssertionError("a Unity claim without cwd must be refused")
        except agent_hub.HubError as e:
            assert "cwd" in str(e)
        assert agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/A"], cwd=folder)["ok"]
        sub = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/B"], cwd=os.path.join(folder, "Assets"))
        assert not sub["ok"] and sub["conflict"]["reason"] == "same_worktree"


def test_force_release_from_the_screen_leaves_a_note():
    with Sandbox(copy_real=False):
        _projects()
        s = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/"], cwd="C:/wt/a")
        assert [a["session_id"] for a in agent_hub.snapshot()["agents"]] == [s["session"]]
        agent_hub.force_release(s["session"])
        snap = agent_hub.snapshot()
        assert snap["agents"] == [] and "人が解放" in snap["notices"][0]["message"]
        assert agent_hub.claim("claude", "SymphonyKillChord", paths=["Assets/"], cwd="C:/wt/a")["ok"]


def test_project_is_inferred_from_the_working_directory():
    with Sandbox(copy_real=False) as sb:
        folder = os.path.join(sb.dir, "SymphonyKillChord")
        os.makedirs(os.path.join(folder, "Assets"))
        _projects(folder)
        c = agent_hub.claim("claude", None, paths=["Assets/"], cwd=os.path.join(folder, "Assets"))
        assert c["ok"] and c["project"] == "SymphonyKillChord"
        m = mcp_server.call_tool("hub_sync", {"action": "memo", "agent": "claude", "message": "連絡",
                                              "cwd": os.path.join(folder, "Assets")})
        assert m["ok"] and m["project"] == "SymphonyKillChord"


def test_mcp_worker_mode_lists_six_short_tools_and_answers_compact_json():
    full = mcp_server.tools("full")
    worker = mcp_server.tools("worker")
    assert [t["name"] for t in worker] == ["list_tasks", "get_task", "update_task", "complete_handoff",
                                           "hub_sync", "notify_es"]
    assert len(json.dumps(worker, ensure_ascii=False)) * 2 < len(json.dumps(full, ensure_ascii=False)) + 400, \
        "the worker schema should cost about half"
    with Sandbox(copy_real=False):
        _projects()
        db.add_task("長いメモのタスク", project="SymphonyKillChord", notes="x" * 500)
        with patch.object(mcp_server, "MODE", "worker"):
            listed = mcp_server.handle({"method": "tools/list"})["tools"]
            assert len(listed) == 6
            refused = mcp_server.handle({"method": "tools/call", "params": {"name": "add_memory", "arguments": {"text": "x"}}})
            assert refused["isError"]
            rpc = mcp_server.handle({"method": "tools/call", "params": {"name": "list_tasks", "arguments": {}}})
        text = rpc["content"][0]["text"]
        assert not rpc["isError"] and "\n" not in text and '":' in text and ", " not in text
        rows = json.loads(text)
        assert set(rows[0]) <= {"id", "title", "status", "due", "project"} and "notes" not in rows[0]
        with patch.object(local_api, "post", return_value=False):
            claim = mcp_server.call_tool("hub_sync", {"action": "claim", "agent": "claude", "cwd": "C:/wt/a",
                                                      "project": "SymphonyKillChord", "paths": ["Assets/"]})
            assert claim["ok"]
            bad = mcp_server.call_tool("hub_sync", {"action": "claim", "agent": "codex", "cwd": "C:/wt/b",
                                                    "project": "SymphonyKillChord", "paths": ["Assets/X"]})
            assert bad["conflict"]["agent"] == "claude"
            assert mcp_server.call_tool("hub_sync", {"action": "heartbeat", "session": claim["session"],
                                                     "status": "waiting_user"})["status"] == "waiting_user"
            done = mcp_server.call_tool("hub_sync", {"action": "release", "session": claim["session"],
                                                     "summary": "完了"})
            assert done["ok"]
            assert "error" in mcp_server.call_tool("hub_sync", {"action": "claim", "agent": "x", "project": "無い"})
    assert mcp_server._mode(["--mode", "worker"]) == "worker"
    assert mcp_server._mode(["--mode=full"]) == "full"


def _cli(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = agent_cli.main(argv)
    return code, json.loads(out.getvalue())


def test_cli_claim_peers_memo_done():
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("CLI のタスク", project="SymphonyKillChord")
        with patch.object(local_api, "post", return_value=False):
            code, c = _cli(["claim", "--project", "SymphonyKillChord", "--agent", "claude", "--task", str(task["id"]),
                            "--paths", "Assets/Scripts/Audio/", "--branch", "feat/a", "--cwd", "C:/wt/a"])
            assert code == 0 and c["ok"]
            code, conflict = _cli(["claim", "--project", "SymphonyKillChord", "--agent", "codex",
                                   "--paths", "Assets/Scripts", "--cwd", "C:/wt/b"])
            assert code == agent_cli.CONFLICT and conflict["conflict"]["agent"] == "claude"
            code, p = _cli(["peers", "--project", "SymphonyKillChord"])
            assert code == 0 and p["peers"][0]["branch"] == "feat/a"
            code, m = _cli(["memo", "--project", "SymphonyKillChord", "--agent", "claude", "IBeatSyncにGetPhase追加"])
            assert code == 0 and m["ok"]
            code, d = _cli(["done", "--session", c["session"], "--summary", "同期修正完了・テスト通過"])
            assert code == 0 and d["ok"] and db.get_task(task["id"])["status"] == "done"
            code, e = _cli(["done", "--session", "nope"])
            assert code == 1 and "error" in e
        # A setup failure without a message still fails the command.
        with patch.object(project_setup, "setup", side_effect=OSError()):
            code, r = _cli(["setup", "--project", "SymphonyKillChord"])
        assert code == 1 and any("error" in p for p in r["projects"]), r


def test_cli_runs_as_a_script():
    """The real command line (a separate process) parses its arguments and answers in one line."""
    with Sandbox(copy_real=False):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "esagent", "agent_cli.py"), "--help"],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0 and "claim" in r.stdout


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


def test_project_setup_writes_es_agent_folder_and_excludes_it_once():
    with Sandbox(copy_real=False) as sb:
        repo = os.path.join(sb.dir, "Game")
        os.makedirs(os.path.join(repo, "Assets"))
        _git("init", "-q", cwd=repo)
        with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as f:
            f.write("game\n")
        _git("add", "README.md", cwd=repo)
        _git("commit", "-q", "-m", "init", cwd=repo)
        wt = os.path.join(sb.dir, "Game-wt")
        _git("worktree", "add", "-q", wt, "-b", "feat/x", cwd=repo)
        _projects(repo)

        r = project_setup.setup_all()
        mine = [p for p in r["projects"] if p["project"] == "SymphonyKillChord"][0]
        assert mine["excluded"] is True
        for root in (repo, wt):  # worktrees get the files too: untracked files do not follow them
            proto = open(os.path.join(root, ".es-agent", "PROTOCOL.md"), encoding="utf-8").read()
            assert "SymphonyKillChord" in proto and "claim" in proto and "done" in proto
            assert 10 <= len(proto.strip().splitlines()) <= 15
            assert os.path.isfile(os.path.join(root, ".es-agent", "skills", "esagent-workflow", "SKILL.md"))
        status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
        assert status.strip() == "", status
        status = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True).stdout
        assert status.strip() == "", status

        again = project_setup.setup_all()
        mine = [p for p in again["projects"] if p["project"] == "SymphonyKillChord"][0]
        assert mine["written"] == [] and mine["excluded"] is False
        exclude = open(os.path.join(repo, ".git", "info", "exclude"), encoding="utf-8").read()
        assert exclude.count("/.es-agent/") == 1

        # Registered from a linked worktree, the main working copy gets the files too.
        assert os.path.normcase(project_setup.worktrees(os.path.join(repo, ".git"))[0]) == os.path.normcase(repo)
        import shutil
        shutil.rmtree(os.path.join(repo, ".es-agent"))
        from_wt = project_setup.setup("SymphonyKillChord", wt)
        assert os.path.isfile(os.path.join(repo, ".es-agent", "PROTOCOL.md")) and from_wt["excluded"] is False

        # A project in a subfolder of a repository: excluded at its own place, in every worktree.
        os.makedirs(os.path.join(repo, "Game"))
        os.makedirs(os.path.join(wt, "Game"))
        sub = project_setup.setup("Game", os.path.join(repo, "Game"))
        assert sub["excluded"] is True and os.path.isfile(os.path.join(wt, "Game", ".es-agent", "PROTOCOL.md"))
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                                capture_output=True, text=True).stdout
        assert ".es-agent" not in status, status

        # A folder name with pattern characters is matched literally.
        os.makedirs(os.path.join(repo, "Game[1]"))
        os.makedirs(os.path.join(repo, "Game1"))
        assert project_setup.setup("Game[1]", os.path.join(repo, "Game[1]"))["excluded"] is True
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                                capture_output=True, text=True).stdout
        assert ".es-agent" not in status, status
        ignored = subprocess.run(["git", "check-ignore", "-q", "Game1/.es-agent/PROTOCOL.md"], cwd=repo)
        assert ignored.returncode == 1, "the escaped rule must not match another folder"

        # An exclude file holding cp932 comments keeps its bytes and still gets the rule.
        other = os.path.join(sb.dir, "Other")
        os.makedirs(other)
        _git("init", "-q", cwd=other)
        path = os.path.join(other, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write("# 日本語のコメント\n".encode("cp932"))
        assert project_setup.setup("Other", other)["excluded"] is True
        raw = open(path, "rb").read()
        assert raw.startswith("# 日本語のコメント\n".encode("cp932")) and raw.endswith(b"/.es-agent/\n")

        plain = tempfile.mkdtemp(dir=sb.dir)  # not a Git folder: files only
        assert "excluded" not in project_setup.setup("就活", plain)
        assert project_setup.setup("就活", None)["skipped"]


def test_control_panel_api_and_event_stream():
    import threading
    import urllib.request
    import server
    with Sandbox(copy_real=False) as sb, patch.object(server, "CFG", sb.cfg), \
            patch.object(server, "AGENT_STREAM_POLL", 0.05), patch.object(server, "AGENT_STREAM_MAX", 1.0):
        _projects()
        s = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/Audio/"], git_branch="feat/a", cwd="C:/wt/a")
        app = server.Server(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{app.server_port}"
        try:
            got = json.load(urllib.request.urlopen(f"{base}/api/agents", timeout=10))
            assert [a["agent_name"] for a in got["agents"]] == ["codex"]
            assert got["agents"][0]["locked_paths"] == ["assets/audio"]
            with urllib.request.urlopen(f"{base}/api/agents/stream", timeout=10) as r:
                assert r.headers["Content-Type"].startswith("text/event-stream")
                lines = r.read().decode("utf-8").splitlines()  # the stream ends after AGENT_STREAM_MAX
            data = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
            assert data and data[0]["agents"][0]["session_id"] == s["session"]
            req = urllib.request.Request(f"{base}/api/agents/{s['session']}/release", data=b"{}",
                                         headers={"X-EsAgent": "1", "Content-Type": "application/json"})
            assert json.load(urllib.request.urlopen(req, timeout=10))["ok"]
            assert json.load(urllib.request.urlopen(f"{base}/api/agents", timeout=10))["agents"] == []
            req = urllib.request.Request(f"{base}/api/agents/nope/release", data=b"{}", headers={"X-EsAgent": "1"})
            try:
                urllib.request.urlopen(req, timeout=10)
                raise AssertionError("an unknown session must be refused")
            except urllib.error.HTTPError as e:
                assert e.code == 400
        finally:
            app.shutdown()
            app.server_close()


def test_cli_branch_reads_the_given_folder_even_when_git_dir_points_elsewhere():
    with tempfile.TemporaryDirectory() as tmp:
        hook_repo, work = os.path.join(tmp, "hook"), os.path.join(tmp, "work")
        for path, branch in ((hook_repo, "hook-branch"), (work, "feature/hub")):
            os.makedirs(path)
            _git("init", "-q", "-b", branch, cwd=path)
            _git("commit", "-q", "--allow-empty", "-m", "init", cwd=path)
        # a Git hook or another tool exports GIT_DIR for its own repository
        env = {"GIT_DIR": os.path.join(hook_repo, ".git"), "GIT_WORK_TREE": hook_repo}
        with patch.dict(os.environ, env):
            assert agent_cli._branch(work) == "feature/hub"


def test_hub_auto_notify_claim_conflict_waiting_and_release():
    with Sandbox(copy_real=False):
        _projects()
        task = db.add_task("自動発話タスク", project="SymphonyKillChord")
        sent = []
        with patch.object(local_api, "post", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            s1 = agent_hub.claim("claude", "SymphonyKillChord", task_id=task["id"], paths=["Assets/Audio/"], cwd="C:/wt/a")
            assert s1["ok"]
            assert sent[-1] == ("/api/es/notify", {
                "message": "[claude] SymphonyKillChord「自動発話タスク」の作業を始めたよ",
                "source_ai": "claude",
                "event": "claim",
                "speak": True,
            })

            s2 = agent_hub.claim("codex", "SymphonyKillChord", paths=["Assets/UI/"], cwd="C:/wt/b")
            assert s2["ok"]
            assert sent[-1][1]["event"] == "claim" and "assets/ui" in sent[-1][1]["message"]

            c = agent_hub.claim("gemini", "SymphonyKillChord", task_id=task["id"], paths=["Docs/"], cwd="C:/wt/c")
            assert not c["ok"] and c["conflict"]["reason"] == "task"
            assert sent[-1] == ("/api/es/notify", {
                "message": "[gemini] SymphonyKillChord でロックがぶつかって止まったよ",
                "source_ai": "gemini",
                "event": "conflict",
                "speak": True,
            })

            # waiting_user notifies once on transition; subsequent waiting heartbeats do not duplicate
            hb1 = agent_hub.heartbeat(s1["session"], status="waiting_user")
            assert hb1["status"] == "waiting_user"
            assert sent[-1][1]["event"] == "waiting" and sent[-1][1]["source_ai"] == "claude"
            before_repeat = len(sent)
            hb2 = agent_hub.heartbeat(s1["session"], waiting=True)
            assert hb2["status"] == "waiting_user"
            assert len(sent) == before_repeat

            # Returning to working then waiting again triggers waiting again
            agent_hub.heartbeat(s1["session"], waiting=False)
            assert len(sent) == before_repeat
            agent_hub.heartbeat(s1["session"], waiting=True)
            assert len(sent) == before_repeat + 1 and sent[-1][1]["event"] == "waiting"

            # notify=False suppresses claim and heartbeat notifications
            s3 = agent_hub.claim("agy", "SymphonyKillChord", paths=["Docs/"], cwd="C:/wt/d", notify=False)
            assert s3["ok"] and len(sent) == before_repeat + 1
            agent_hub.heartbeat(s3["session"], status="waiting_user", notify=False)
            assert len(sent) == before_repeat + 1

            rel = agent_hub.release(s1["session"], "完了したよ")
            assert rel["ok"] and rel["notified"]
            assert sent[-1][0] == "/api/es/notify" and sent[-1][1]["event"] == "done"


def test_server_es_notify_events_cooldown_priority_and_config():
    import events
    import server
    import voice

    with Sandbox(copy_real=False) as sb:
        server._reset_ai_notify_state()
        now_box = [1000.0]
        spoken_calls = []

        def fake_say(cfg, text, key=None, force=False, wake=True):
            spoken_calls.append((text, key, wake))
            return True

        # Default behavior even when config lacks ai_notify
        cfg_no_section = {k: v for k, v in sb.cfg.items() if k != "ai_notify"}
        with patch.object(server, "CFG", cfg_no_section), \
                patch.object(server, "_notify_now", side_effect=lambda: now_box[0]), \
                patch.object(voice, "say", side_effect=fake_say):
            last_id = events.last_id()
            r1 = server._es_notify({"message": "[codex] タスク1", "source_ai": "codex", "event": "task_added"})
            assert r1["ok"] and r1["spoken"] is True and r1["cooldown"] is False and r1["event"] == "task_added"
            assert len(spoken_calls) == 1 and spoken_calls[0][2] is False

            # Within 5s cooldown for same (source_ai, event): TTS skipped, bubble event still pushed
            now_box[0] = 1002.0
            r2 = server._es_notify({"message": "[codex] タスク2", "source_ai": "codex", "event": "task_added"})
            assert r2["ok"] and r2["spoken"] is False and r2["cooldown"] is True
            assert len(spoken_calls) == 1
            evs = events.since(last_id)
            assert [e["text"] for e in evs] == ["[codex] タスク1", "[codex] タスク2"]

            # Different event or different source_ai is not blocked by codex/task_added cooldown
            r3 = server._es_notify({"message": "[claude] タスク1", "source_ai": "claude", "event": "task_added"})
            assert r3["spoken"] is True and r3["cooldown"] is False
            r4 = server._es_notify({"message": "[codex] 着手", "source_ai": "codex", "event": "claim"})
            assert r4["spoken"] is True and r4["cooldown"] is False

            # After cooldown_sec (5s) elapses, same (codex, task_added) speaks again
            now_box[0] = 1006.0
            r5 = server._es_notify({"message": "[codex] タスク3", "source_ai": "codex", "event": "task_added"})
            assert r5["spoken"] is True and r5["cooldown"] is False

            # Priority events bypass cooldown, but suppress identical message within 1s
            p1 = server._es_notify({"message": "[claude] 確認待ち", "source_ai": "claude", "event": "waiting"})
            assert p1["spoken"] is True and p1["cooldown"] is False
            now_box[0] = 1006.5
            p_dup = server._es_notify({"message": "[claude] 確認待ち", "source_ai": "claude", "event": "waiting"})
            assert p_dup.get("suppressed") is True and p_dup.get("reason") == "duplicate" and p_dup["spoken"] is False
            p_other = server._es_notify({"message": "[claude] エラー停止", "source_ai": "claude", "event": "error"})
            assert p_other["spoken"] is True
            now_box[0] = 1007.2
            p_after = server._es_notify({"message": "[claude] 確認待ち", "source_ai": "claude", "event": "waiting"})
            assert p_after["spoken"] is True

            # speak=False pushes bubble without calling voice.say
            before_say = len(spoken_calls)
            ns = server._es_notify({"message": "[gemini] 静かな通知", "source_ai": "gemini", "event": "info", "speak": False})
            assert ns["ok"] and ns["spoken"] is False and len(spoken_calls) == before_say

        # tts_enabled=False mutes TTS but keeps bubbles/logs
        cfg_mute = {**sb.cfg, "ai_notify": {"enabled": True, "tts_enabled": False, "cooldown_sec": 5, "events": {}}}
        with patch.object(server, "CFG", cfg_mute), patch.object(voice, "say", side_effect=fake_say):
            before_say = len(spoken_calls)
            before_ev = events.last_id()
            rm = server._es_notify({"message": "[claude] ミュート中", "source_ai": "claude", "event": "waiting"})
            assert rm["ok"] and rm["spoken"] is False and len(spoken_calls) == before_say
            assert len(events.since(before_ev)) == 1

        # events.<type>=False or enabled=False suppresses completely
        cfg_ev_off = {**sb.cfg, "ai_notify": {"enabled": True, "tts_enabled": True, "events": {"claim": False}}}
        with patch.object(server, "CFG", cfg_ev_off), patch.object(voice, "say", side_effect=fake_say):
            before_ev = events.last_id()
            re_off = server._es_notify({"message": "[claude] 無効イベント", "source_ai": "claude", "event": "claim"})
            assert re_off["suppressed"] is True and re_off["reason"] == "disabled" and events.since(before_ev) == []

        cfg_all_off = {**sb.cfg, "ai_notify": {"enabled": False}}
        with patch.object(server, "CFG", cfg_all_off), patch.object(voice, "say", side_effect=fake_say):
            before_ev = events.last_id()
            ra_off = server._es_notify({"message": "[claude] 全体無効", "source_ai": "claude", "event": "error"})
            assert ra_off["suppressed"] is True and ra_off["reason"] == "disabled" and events.since(before_ev) == []


def test_cli_notify_subcommand_and_example_config():
    example = json.load(open(os.path.join(ROOT, "config.example.json"), encoding="utf-8"))
    assert example["ai_notify"]["enabled"] is True and example["ai_notify"]["tts_enabled"] is True
    assert example["ai_notify"]["cooldown_sec"] == 5
    assert set(example["ai_notify"]["events"]) == {"task_added", "claim", "conflict", "waiting", "error", "done", "info"}

    with Sandbox(copy_real=False):
        sent = []
        with patch.object(local_api, "post", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            code, r1 = _cli(["notify", "--agent", "claude", "--event", "waiting"])
            assert code == 0 and r1["ok"] and r1["delivered_live"] is True
            assert sent[-1] == ("/api/es/notify", {
                "message": "[claude] 確認待ちで止まってるよ",
                "source_ai": "claude",
                "event": "waiting",
                "speak": True,
            })

            code, r2 = _cli(["notify", "--agent", "codex", "--event", "error", "--message", "テスト失敗"])
            assert code == 0 and r2["ok"] and sent[-1][1]["message"] == "[codex] テスト失敗"

            code, r3 = _cli(["notify", "--agent", "gemini", "--event", "info", "--no-speak", "--message", "調査完了"])
            assert code == 0 and r3["ok"] and sent[-1][1]["speak"] is False

        # When server is offline, logs to utterances and still exits with code 0
        with patch.object(local_api, "post", return_value=False):
            code, r4 = _cli(["notify", "--agent", "claude", "--event", "done"])
            assert code == 0 and r4["ok"] and r4["delivered_live"] is False
        es_lines = [m["content"] for m in db.recent_messages(10) if m["role"] == "es"]
        assert "[claude] 作業が終わったよ" in es_lines

        r_help = subprocess.run([sys.executable, os.path.join(ROOT, "esagent", "agent_cli.py"), "notify", "--help"],
                                capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r_help.returncode == 0 and "--event" in r_help.stdout and "--no-speak" in r_help.stdout
