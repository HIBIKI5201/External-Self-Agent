"""A Unity project inside a registered project's repository belongs to that project (#359)."""
import os
import tempfile
from contextlib import contextmanager

import agent_hub
import db
import gsync
import project_setup
from support import FakeTasks, Sandbox

CHILD = "SKC-KillChordUnity"


def _dirs(*parts):
    os.makedirs(os.path.join(*parts))


@contextmanager
def _repo(register=True):
    """root/SKC is a Git repository with the Unity project in SKC/KillChordUnity."""
    with Sandbox(copy_real=False) as sb, tempfile.TemporaryDirectory() as root:
        top = os.path.join(root, "SKC")
        _dirs(top, ".git")
        for d in ("Assets", "ProjectSettings"):
            _dirs(top, "KillChordUnity", d)
        with db.connect() as con:
            con.execute("DELETE FROM projects")
            if register:
                con.execute("INSERT INTO projects(name, kind, folder) VALUES('SKC', 'unity', ?)", (top,))
        sb.top, sb.sub, sb.scan = top, os.path.join(top, "KillChordUnity"), {"project_roots": [root]}
        yield sb


def _register_child(sb, **cols):
    with db.connect() as con:
        con.execute("INSERT INTO projects(name, kind, folder, glist_id, description) VALUES(?, 'unity', ?, ?, ?)",
                    (CHILD, sb.sub, cols.get("glist_id"), cols.get("description")))


def _projects():
    return {p["name"]: p for p in db.list_projects(include_stale=True)}


def test_the_subfolder_is_not_registered_again_on_any_start():
    with _repo() as sb:
        _register_child(sb)
        for _ in range(3):
            db.sync_projects(sb.scan)
            assert CHILD not in _projects() and "SKC" in _projects()


def test_without_a_registered_parent_the_subfolders_stay_projects():
    with _repo(register=False) as sb:
        for d in ("Assets", "ProjectSettings"):  # VR_Chat_Creater: Avatar and World
            _dirs(sb.top, "World", d)
        db.sync_projects(sb.scan)
        assert {CHILD, "SKC-World"} <= set(_projects())


def test_merging_moves_tasks_sessions_and_the_description():
    with _repo() as sb:
        _register_child(sb, description="ゲーム本体")
        t = db.add_task("音ズレ", project=CHILD, notes="メモ")
        with db.connect() as con:
            con.execute("INSERT INTO agent_sessions(session_id, agent_name, project, status, started_at, "
                        "last_heartbeat, expires_at) VALUES('s1', 'claude', ?, 'working', '2026', '2026', '2999')", (CHILD,))
        db.sync_projects(sb.scan)
        after = db.get_task(t["id"])
        assert after["project"] == "SKC" and after["notes"] == "メモ" and after["rev"] == t["rev"] + 1, after
        assert _projects()["SKC"]["description"] == "ゲーム本体"
        assert agent_hub.peers("SKC")["peers"][0]["session"] == "s1"


def test_a_google_list_is_not_imported_back_as_a_project():
    with _repo() as sb:
        fake = FakeTasks().install()
        _register_child(sb)
        t = db.add_task("音ズレ", project=CHILD)
        gsync.sync_once()
        db.sync_projects(sb.scan)
        assert _projects()[CHILD]["folder"] is None  # kept only for its Google list
        stats = gsync.sync_once()
        assert stats["deleted"] == 0, stats
        row = db.get_task(t["id"])
        assert row["project"] == "SKC" and row["glist_id"] == _projects()["SKC"]["glist_id"], row
        titles = [x["title"] for x in fake.tasks[row["glist_id"]].values()]
        assert titles == ["音ズレ"] and not fake.tasks[_projects()[CHILD]["glist_id"]]
        before = len(_projects())
        db.sync_projects(sb.scan)
        gsync.sync_once(full=True)
        assert len(_projects()) == before and agent_hub.peers(cwd=sb.sub)["project"] == "SKC"


def test_agents_in_the_subfolder_and_in_a_worktree_see_each_others_locks():
    with _repo() as sb:
        _register_child(sb)
        db.sync_projects(sb.scan)
        wt = os.path.join(sb.top, ".claude", "worktrees", "a")
        _dirs(wt, "KillChordUnity")
        with open(os.path.join(wt, ".git"), "w", encoding="utf-8") as f:
            f.write("gitdir: x\n")
        a = agent_hub.claim("codex", paths=["Assets/UI/"], cwd=sb.sub)
        assert a["ok"] and a["project"] == "SKC", a
        b = agent_hub.claim("claude", paths=["KillChordUnity/Assets/UI/Title.cs"], cwd=wt)
        assert not b["ok"] and b["conflict"]["reason"] == "paths", b
        c = agent_hub.claim("claude", paths=["Docs/"], cwd=wt)
        assert c["ok"] and c["peers"][0]["paths"] == ["killchordunity/assets/ui"], c


def test_the_subfolders_es_agent_files_name_the_parent():
    with _repo() as sb:
        _register_child(sb)
        project_setup.setup(CHILD, sb.sub)  # what an earlier version wrote
        db.sync_projects(sb.scan)
        project_setup.setup_all()
        for folder in (sb.top, sb.sub):
            text = open(os.path.join(folder, ".es-agent", "PROTOCOL.md"), encoding="utf-8").read()
            assert "プロジェクト: SKC\n" in text, text
        rules = open(os.path.join(sb.top, ".git", "info", "exclude"), encoding="utf-8").read()
        assert "/.es-agent/" in rules and rules.count("/KillChordUnity/.es-agent/") == 1
        assert project_setup.setup("SKC", sb.top)["written"] == []


def test_the_sandbox_never_writes_into_a_real_project_folder():
    with Sandbox(copy_real=False):
        here = os.path.dirname(os.path.abspath(__file__))
        assert project_setup.setup("実在", here)["written"] == []
        assert not os.path.exists(os.path.join(here, ".es-agent"))
