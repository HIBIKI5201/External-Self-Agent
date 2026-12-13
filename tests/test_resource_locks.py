"""Generic exclusive resource locks (FIFO queue, TTL purge) & 4-agent common Hook tests (#364)."""
import datetime as dt
import io
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from unittest.mock import patch

import agent_cli
import agent_hub
import conversation_jobs as jobs
import db
import local_api
import project_setup
from support import ROOT, Sandbox


def _projects(folder=None):
    with db.connect() as con:
        con.execute("INSERT OR IGNORE INTO projects(name, kind, folder) VALUES('SymphonyKillChord', 'unity', ?)",
                    (folder,))
        con.execute("INSERT OR IGNORE INTO projects(name, kind) VALUES('WebApp', 'general')")


def _cli(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = agent_cli.main(argv)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else {})


def test_resource_locks_table_is_scratch_and_migrated():
    with Sandbox(copy_real=False):
        with db.connect() as con:
            assert db.schema_version(con) == len(db.VERSIONS)
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            assert "resource_locks" in tables
    assert "resource_locks" in jobs.SCRATCH_TABLES
    assert jobs.durable("INSERT INTO resource_locks(resource_key, scope, project, owner_id, agent_name, status, created_at, expires_at) VALUES('u','project','','o','a','held','x','y')") is False


def test_resource_scope_ttl_purge_and_force_release():
    with Sandbox(copy_real=False):
        _projects()
        # Same resource key in different projects does not collide under project scope
        a = agent_hub.acquire_resource("unity-editor", "claude", scope="project", project="SymphonyKillChord", owner_id="o1")
        b = agent_hub.acquire_resource("unity-editor", "codex", scope="project", project="WebApp", owner_id="o2")
        assert a["ok"] and b["ok"]

        # Same project collides when wait_sec=0
        c = agent_hub.acquire_resource("unity-editor", "gemini", scope="project", project="SymphonyKillChord", owner_id="o3", wait_sec=0)
        assert not c["ok"] and c["conflict"]["holder"] == "claude" and c["conflict"]["owner"] == "o1"

        # Global scope shares across all projects
        g1 = agent_hub.acquire_resource("port:3000", "claude", scope="global", owner_id="g1")
        g2 = agent_hub.acquire_resource("port:3000", "codex", scope="global", owner_id="g2", wait_sec=0)
        assert g1["ok"] and not g2["ok"] and g2["conflict"]["scope"] == "global"

        # Wrong owner cannot release; force=True releases any holder
        r_wrong = agent_hub.release_resource("port:3000", owner_id="g2", scope="global")
        assert r_wrong["released"] == 0
        assert agent_hub.release_resource("port:3000", scope="global", force=True)["released"] == 1
        assert agent_hub.acquire_resource("port:3000", "codex", scope="global", owner_id="g2")["ok"]

        # Expired locks are auto-purged on next acquire/list
        later = dt.datetime.now() + dt.timedelta(minutes=6)
        with patch.object(agent_hub, "_now", return_value=later):
            listed = agent_hub.list_resources()
            assert listed["resources"] == []
            c2 = agent_hub.acquire_resource("unity-editor", "gemini", scope="project", project="SymphonyKillChord", owner_id="o3")
            assert c2["ok"]


def test_fifo_waiting_promotion_and_timeout_cleanup():
    with Sandbox(copy_real=False):
        _projects()
        a = agent_hub.acquire_resource("unity-editor", "claude", scope="project", project="SymphonyKillChord", owner_id="owner-a", note="first")
        assert a["ok"]

        order = []
        results = {}
        entered_b = threading.Event()
        entered_c = threading.Event()

        def waiter(name, owner, ready_ev):
            # Poll quickly in test; record acquisition order
            orig_sleep = time.sleep
            with patch.object(agent_hub.time, "sleep", side_effect=lambda s: orig_sleep(min(s, 0.03))):
                pass
            res = agent_hub.acquire_resource(
                "unity-editor", name, scope="project", project="SymphonyKillChord",
                owner_id=owner, wait_sec=5.0, poll_sec=0.03,
            )
            results[name] = res
            if res.get("ok"):
                order.append(name)
                ready_ev.set()
                agent_hub.release_resource("unity-editor", owner_id=owner, scope="project", project="SymphonyKillChord")

        tb = threading.Thread(target=waiter, args=("codex", "owner-b", entered_b))
        tb.start()
        # Wait until owner-b has inserted its waiting row so owner-c queues behind it
        deadline = time.time() + 2.0
        while time.time() < deadline:
            cur = agent_hub.list_resources("SymphonyKillChord")
            if cur["resources"] and cur["resources"][0]["waiting_count"] >= 1:
                break
            time.sleep(0.02)

        tc = threading.Thread(target=waiter, args=("gemini", "owner-c", entered_c))
        tc.start()
        deadline = time.time() + 2.0
        while time.time() < deadline:
            cur = agent_hub.list_resources("SymphonyKillChord")
            if cur["resources"] and cur["resources"][0]["waiting_count"] >= 2:
                break
            time.sleep(0.02)

        # Release A -> B must be promoted strictly before C
        agent_hub.release_resource("unity-editor", owner_id="owner-a", scope="project", project="SymphonyKillChord")
        tb.join(timeout=5)
        tc.join(timeout=5)
        assert order == ["codex", "gemini"], f"FIFO order violated: {order}, results={results}"

        # Timeout removes waiting row and sends Es waiting notification outside transaction
        agent_hub.acquire_resource("unity-editor", "claude", scope="project", project="SymphonyKillChord", owner_id="owner-hold")
        sent = []
        with patch.object(local_api, "post", side_effect=lambda path, payload: sent.append((path, payload)) or True):
            to = agent_hub.acquire_resource(
                "unity-editor", "codex", scope="project", project="SymphonyKillChord",
                owner_id="owner-timeout", wait_sec=0.08, poll_sec=0.02,
            )
        assert not to["ok"] and to.get("timeout") is True
        assert any(p == "/api/es/notify" and pl["event"] == "waiting" for p, pl in sent), sent
        snap = agent_hub.list_resources("SymphonyKillChord")
        assert snap["resources"][0]["waiting_count"] == 0, "timed-out waiter must be cleaned up"


def test_cli_lock_unlock_run_wrapper_and_cmd_crlf():
    cmd_path = os.path.join(ROOT, "tools", "es-lock.cmd")
    raw_cmd = open(cmd_path, "rb").read()
    assert b"\r\n" in raw_cmd and b"\n" not in raw_cmd.replace(b"\r\n", b""), "tools/es-lock.cmd must use CRLF"

    with Sandbox(copy_real=False):
        _projects()
        code, r1 = _cli(["lock", "--resource", "build", "--agent", "claude", "--project", "SymphonyKillChord", "--owner", "c1"])
        assert code == 0 and r1["ok"]
        code, c1 = _cli(["lock", "--resource", "build", "--agent", "codex", "--project", "SymphonyKillChord", "--owner", "c2"])
        assert code == agent_cli.CONFLICT and not c1["ok"]
        code, l1 = _cli(["locks", "--project", "SymphonyKillChord"])
        assert code == 0 and len(l1["resources"]) == 1 and l1["resources"][0]["waiting_count"] == 0
        code, u1 = _cli(["unlock", "--resource", "build", "--project", "SymphonyKillChord", "--force"])
        assert code == 0 and u1["released"] == 1

        # run wrapper executes command and always releases lock even on non-zero exit
        exit_ok = agent_cli.main([
            "run", "build", "--project", "SymphonyKillChord", "--agent", "claude", "--wait", "2", "--",
            sys.executable, "-c", "import sys; sys.exit(0)",
        ])
        assert exit_ok == 0
        assert agent_hub.list_resources("SymphonyKillChord")["resources"] == []

        exit_fail = agent_cli.main([
            "run", "build", "--project", "SymphonyKillChord", "--agent", "claude", "--wait", "2", "--",
            sys.executable, "-c", "import sys; sys.exit(7)",
        ])
        assert exit_fail == 7
        assert agent_hub.list_resources("SymphonyKillChord")["resources"] == []


def test_hook_four_agent_formats_and_protocol_lines():
    example = json.load(open(os.path.join(ROOT, "config.example.json"), encoding="utf-8"))
    hooks = example["resource_hooks"]
    assert len(hooks) >= 2 and hooks[0]["resource"] == "unity-editor" and hooks[1]["resource"] == "port:3000"

    # PROTOCOL.md stays within 10..15 lines and mentions es-lock
    generated = project_setup.files("SymphonyKillChord")
    proto = generated[os.path.join(project_setup.DIR, "PROTOCOL.md")]
    assert "es-lock" in proto
    assert 10 <= len(proto.strip().splitlines()) <= 15, len(proto.strip().splitlines())

    with Sandbox(copy_real=False):
        _projects()
        # Non-matching tool skips DB touch and exits 0
        with patch.object(db, "init", side_effect=AssertionError("unmatched hook must not touch DB")):
            out = io.StringIO()
            with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(json.dumps({
                "tool_name": "Read", "tool_input": {"file_path": "README.md"}, "session_id": "s1"
            }))):
                rc = agent_cli.main(["hook", "--phase", "pre", "--agent", "claude"])
            res = json.loads(out.getvalue())
            assert rc == 0 and res["matched"] is False

        # 1) Claude Code / Codex CLI format (tool_name + tool_input) -> unity-editor lock & release
        for agent_name, sid in (("claude", "cc-1"), ("codex", "cx-1")):
            pre_in = json.dumps({"tool_name": "mcp__unity__run_tests", "tool_input": {"mode": "PlayMode"}, "session_id": sid})
            out = io.StringIO()
            with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(pre_in)):
                assert agent_cli.main(["hook", "--phase", "pre", "--agent", agent_name, "--cwd", "."]) == 0
            assert json.loads(out.getvalue())["resource"] == "unity-editor"
            assert len(agent_hub.list_resources()["resources"]) == 1

            post_in = json.dumps({"tool_name": "mcp__unity__run_tests", "tool_input": {}, "session_id": sid})
            out = io.StringIO()
            with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(post_in)):
                assert agent_cli.main(["hook", "--phase", "post", "--agent", agent_name, "--cwd", "."]) == 0
            assert agent_hub.list_resources()["resources"] == []

        # 2) Antigravity camelCase format (toolCall.name / toolCall.args) -> port:3000 global lock & stop cleanup
        agy_pre = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "npm run dev"}}, "sessionId": "agy-1"})
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(agy_pre)):
            assert agent_cli.main(["hook", "--phase", "pre"]) == 0
        r_agy = json.loads(out.getvalue())
        assert r_agy["resource"] == "port:3000" and r_agy["scope"] == "global" and r_agy["agent"] == "antigravity"

        agy_stop = json.dumps({"sessionId": "agy-1"})
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(agy_stop)):
            assert agent_cli.main(["hook", "--phase", "stop"]) == 0
        assert agent_hub.list_resources()["resources"] == []

        # 3) Gemini CLI format (BeforeTool / AfterTool + tool_name/tool_input)
        gem_pre = json.dumps({"hook_event_name": "BeforeTool", "tool_name": "run_shell_command",
                              "tool_input": {"command": "npm run dev -- --port 3000"}, "session_id": "gem-1"})
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(gem_pre)):
            assert agent_cli.main(["hook", "--phase", "pre"]) == 0
        r_gem = json.loads(out.getvalue())
        assert r_gem["resource"] == "port:3000" and r_gem["agent"] == "gemini"

        gem_post = json.dumps({"hook_event_name": "AfterTool", "tool_name": "run_shell_command",
                               "tool_input": {"command": "npm run dev -- --port 3000"}, "session_id": "gem-1"})
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(gem_post)):
            assert agent_cli.main(["hook", "--phase", "post"]) == 0
        assert agent_hub.list_resources()["resources"] == []
