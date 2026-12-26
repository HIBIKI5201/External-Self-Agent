"""Completing a linked task in E.S. Agent writes `done` back to its TOML file, when the source allows it (#357, AS-18)."""
import json
import os
import threading
import urllib.request
from contextlib import contextmanager
from unittest.mock import patch

import agent_hub
import db
import gsync
import linked_todos
import mcp_server
from support import FakeTasks, Sandbox, task_log

# CRLF, a BOM, comments and a parts list whose inline `done` must not be touched.
TOML = ("﻿# 判断の一覧\r\n"
        "[[items]]\r\n"
        "name = \"設計を決める\"  # 大事\r\n"
        "parts = [{ name = \"案\", done = false }]\r\n"
        "done = false # まだ\r\n"
        "\r\n"
        "[[items]]\r\n"
        "name = \"音を決める\"\r\n"
        "note = \"done = false と書いたメモ\"\r\n"
        "done = false\r\n")


def _write(path, text):
    with open(path, "wb") as f:
        f.write(text.encode("utf-8"))
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


@contextmanager
def _linked(writeback=True, text=TOML):
    with Sandbox(copy_real=False) as sb:
        path = os.path.join(sb.dir, "decisions.toml")
        _write(path, text)
        src = {"name": "判断", "project": "Studio", "file": path}
        if writeback is not None:
            src["writeback"] = writeback
        sb.cfg["linked_todos"] = [src]
        sb.path = path
        linked_todos._seen.clear()
        with patch.object(linked_todos, "_config", lambda: sb.cfg), patch.object(gsync, "request", lambda: None):
            linked_todos.run_once(sb.cfg)
            yield sb


def _task(title):
    return next(t for t in db.list_tasks(include_done=True, project="Studio") if t["title"] == title)


def _raw(sb):
    return open(sb.path, "rb").read()


def _nothing_to_do(sb):
    """Another process (or the next minute) reads the file again: nothing undone, nothing added."""
    linked_todos._seen.clear()
    r = linked_todos.run_once(sb.cfg)["判断"]
    assert r == {"state": "ok", "added": 0, "done": 0, "reopened": 0, "updated": 0}, r


def test_off_by_default_nothing_is_written():
    for wb in (None, False):
        with _linked(writeback=wb) as sb:
            t, before = _task("設計を決める"), _raw(sb)
            try:
                db.update_task(t["id"], status="done")
                raise AssertionError("completed without writeback")
            except db.ReadOnlyTask as e:
                assert not isinstance(e, linked_todos.WritebackFailed)
            assert _raw(sb) == before and _task("設計を決める")["status"] == "todo"


def test_completing_rewrites_only_that_line_and_keeps_the_rest():
    with _linked() as sb:
        t = _task("設計を決める")
        assert db.update_task(t["id"], status="done")["status"] == "done"
        expected = TOML.replace("done = false # まだ", "done = true # まだ")
        assert _raw(sb) == expected.encode("utf-8"), _raw(sb)  # BOM, CRLF, comments, parts kept
        with db.connect() as con:
            assert con.execute("SELECT done FROM linked_items WHERE item = '設計を決める'").fetchone()[0] == 1
        _nothing_to_do(sb)
        assert _task("設計を決める")["status"] == "done" and _task("音を決める")["status"] == "todo"
        assert len([x for x in db.list_tasks(include_done=True, project="Studio")]) == 2


def test_reopening_writes_false_again():
    with _linked() as sb:
        t = _task("設計を決める")
        db.update_task(t["id"], status="done")
        assert db.update_task(t["id"], status="todo")["status"] == "todo"
        assert _raw(sb) == TOML.encode("utf-8")
        _nothing_to_do(sb)
        assert _task("設計を決める")["status"] == "todo"


def test_a_note_that_looks_like_done_is_not_touched():
    with _linked() as sb:
        t = _task("音を決める")
        db.update_task(t["id"], status="done")
        text = _raw(sb).decode("utf-8")
        assert "note = \"done = false と書いたメモ\"\r\n" in text and text.endswith("done = true\r\n"), text


def _refused(sb, title, reason):
    t, before = _task(title), _raw(sb)
    try:
        db.update_task(t["id"], status="done")
        raise AssertionError("written although unsure")
    except linked_todos.WritebackFailed as e:
        assert reason in str(e) and "元のファイル" in str(e), str(e)
    assert _raw(sb) == before
    assert _task(title)["status"] == "todo"
    with db.connect() as con:
        assert con.execute("SELECT done FROM linked_items WHERE item = ?", (title,)).fetchone()[0] == 0


def test_no_done_line_is_refused():
    text = "[[items]]\nname = \"設計を決める\"\n"
    with _linked(text=text) as sb:
        _refused(sb, "設計を決める", "done = true/false の行")


def test_two_done_lines_in_the_block_are_refused():
    # A multi-line string holding a `done = ...` line: tomllib reads one done, the lines show two.
    text = "[[items]]\nname = \"設計を決める\"\nnote = \"\"\"\ndone = false\n\"\"\"\ndone = false\n"
    with _linked(text=text) as sb:
        _refused(sb, "設計を決める", "done = true/false の行")


def test_an_item_gone_from_the_file_is_refused():
    with _linked() as sb:
        _write(sb.path, TOML.replace("設計を決める", "設計を変える"))
        _refused(sb, "設計を決める", "見つからない")


def test_a_file_changed_while_writing_is_refused():
    with _linked() as sb:
        orig = linked_todos.set_done_in_text

        def meanwhile(text, name, done):
            _write(sb.path, TOML + "\r\n")  # someone saves the file in between
            return orig(text, name, done)
        with patch.object(linked_todos, "set_done_in_text", meanwhile):
            t = _task("設計を決める")
            try:
                db.update_task(t["id"], status="done")
                raise AssertionError("wrote over a newer file")
            except linked_todos.WritebackFailed as e:
                assert "直前にファイルが変わった" in str(e)
        assert _raw(sb) == (TOML + "\r\n").encode("utf-8") and _task("設計を決める")["status"] == "todo"


def test_set_done_in_text_finds_one_block_only():
    text = "[[items]]\nname = \"a\"\ndone = false\n[[items.parts]]\nname = \"a\"\ndone = false\n"
    assert linked_todos.set_done_in_text(text, "a", True) == text.replace("done = false", "done = true", 1)
    for bad, reason in (("[[items]]\nname = \"a\"\ndone = true\n", "もう完了"),
                        ("[[items]]\nname = \"b\"\ndone = false\n", "見つからない")):
        try:
            linked_todos.set_done_in_text(bad, "a", True)
            raise AssertionError(bad)
        except ValueError as e:
            assert reason in str(e), e


def test_mcp_update_task_completes_and_writes():
    with _linked() as sb:
        t = _task("設計を決める")
        out = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "update_task", "arguments": {"task_id": t["id"], "status": "done"}}})
        assert not out.get("isError"), out
        assert b"done = true # \xe3\x81\xbe\xe3\x81\xa0" in _raw(sb) and _task("設計を決める")["status"] == "done"


def test_hub_release_completes_and_writes():
    with _linked() as sb:
        with db.connect() as con:
            con.execute("UPDATE projects SET folder = ? WHERE name = 'Studio'", (sb.dir,))
        t = _task("設計を決める")
        s = agent_hub.claim("claude", "Studio", task_id=t["id"], paths=["Docs/"], cwd=sb.dir)
        out = agent_hub.release(s["session"], "決めた", notify=False)
        assert out["task"]["status"] == "done" and not out.get("read_only"), out
        assert "done = true # まだ" in _raw(sb).decode("utf-8")
        _nothing_to_do(sb)


def test_hub_release_records_the_reason_when_it_cannot_write():
    with _linked(text="[[items]]\nname = \"設計を決める\"\n") as sb:
        with db.connect() as con:
            con.execute("UPDATE projects SET folder = ? WHERE name = 'Studio'", (sb.dir,))
        t = _task("設計を決める")
        s = agent_hub.claim("claude", "Studio", task_id=t["id"], paths=["Docs/"], cwd=sb.dir)
        out = agent_hub.release(s["session"], "決めた", notify=False)
        assert out["read_only"] and "書き戻せなかった" in out["read_only_reason"], out
        after = _task("設計を決める")
        assert after["status"] == "todo" and "決めた" in task_log(after["id"])


def test_a_check_in_google_is_still_put_back_and_not_written():
    with _linked() as sb:
        fake = FakeTasks().install()
        before = _raw(sb)
        t = _task("設計を決める")
        gsync.sync_once()
        lid, g = next((lid, g) for lid, ts in fake.tasks.items() for g in ts.values() if g["title"] == "設計を決める")
        g["status"], g["updated"] = "completed", fake.stamp()
        gsync.sync_once()
        assert _task("設計を決める")["status"] == "todo" and _raw(sb) == before
        assert fake.tasks[lid][g["id"]]["status"] == "needsAction"
        assert t["id"]


def test_the_screen_checkbox_works_for_writeback_tasks():
    import server
    with _linked() as sb, patch.object(server, "CFG", sb.cfg):
        t = _task("設計を決める")
        assert next(x for x in server.state()["tasks"] if x["id"] == t["id"])["writeback"] is True
        app = server.Server(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{app.server_port}/api/tasks/{t['id']}",
                                         headers={"X-EsAgent": "1"}, data=json.dumps({"status": "done"}).encode())
            assert json.load(urllib.request.urlopen(req, timeout=10))["status"] == "done"
        finally:
            app.shutdown(); app.server_close(); thread.join(timeout=2)
        assert "done = true # まだ" in _raw(sb).decode("utf-8")


def test_the_readme_says_which_files_are_written_back():
    with Sandbox(copy_real=False) as sb:
        d = os.path.join(sb.dir, ".es-agent")
        os.makedirs(d)
        for name in ("a.toml", "b.toml"):
            _write(os.path.join(d, name), '[[items]]\nname = "x"\ndone = false\n')
        sb.cfg["linked_todos"] = [{"name": "A", "project": "P", "file": os.path.join(d, "a.toml"), "writeback": True},
                                  {"name": "B", "project": "P", "file": os.path.join(d, "b.toml")}]
        linked_todos.update_readmes(sb.cfg)
        text = open(os.path.join(d, "README.md"), encoding="utf-8").read()
        assert "| `a.toml` | A | P | ファイルに書き戻す |" in text and "| `b.toml` | B | P | 読み取りのみ |" in text, text
        assert "エージェントハブの完了" in text
