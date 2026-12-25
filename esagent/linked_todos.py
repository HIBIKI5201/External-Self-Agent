"""TODO lists kept in other repositories, read into E.S. Agent tasks (AS-18, #49).

Each source in config.json "linked_todos" is one TOML file in another repository (for now the
equipment list of WarframeDocument). The TOML file is the source of truth and is read:
- every unfinished [[items]] becomes one task in the source's project, with the missing parts in the notes;
- an item that turns done in the file marks its task done; one that turns undone again reopens it;
- a task the user changed (status, notes) is left alone until the file itself changes that item.
A file that is missing, unreadable, broken or in an unknown shape changes no task; its state is shown.
A source with "writeback": true also takes completions made in E.S. Agent back into the file (#357):
only the item's `done = …` line is rewritten, and nothing is written when that is not certain.
"""
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import tomllib

import db

INTERVAL_SECONDS = 60
LOCK_SECONDS = 10
HEADER = "{label} から（読み取りのみ。完了はリポジトリ側で付ける）"

log = logging.getLogger("esagent.linked")
_lock = threading.Lock()
_seen = {}  # (source name, file) -> (mtime, size) of the file last read successfully
_failed = {}  # (source name, file) -> ((mtime, size) or None, error, state) of the last failed read (#354)

def sources(cfg):
    return [s for s in cfg.get("linked_todos", []) if s.get("name") and s.get("file") and s.get("project")]


# ---- reading ----------------------------------------------------------------

class SourceError(Exception):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


def read_items(path):
    """[{name, done, notes...}] from the TOML file, or SourceError(state) saying what is wrong with it."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        raise SourceError("missing", "ファイルがありません")
    except OSError as e:
        raise SourceError("unreadable", f"読み取れません（{e.__class__.__name__}）")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise SourceError("unreadable", f"読み取れません（{e.__class__.__name__}）")
    return _parse_items(text.removeprefix("\ufeff"))


def _parse_items(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        # A CR without LF (old Mac line ends, or one pasted into a string) is not a line end in TOML (#354).
        hint = "。改行が CR だけの行があります（LF か CRLF にしてください）" if re.search(r"\r(?!\n)", text) else ""
        raise SourceError("broken", f"TOML として読めません（{e}{hint}）")
    items = data.get("items")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise SourceError("format", "[[items]] の一覧がない、知らない形式です")
    out, names = [], set()
    for i in items:
        name = i.get("name")
        parts = i.get("parts", [])
        if not isinstance(name, str) or not name.strip() or not isinstance(i.get("done", False), bool) \
                or not isinstance(parts, list) or not all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in parts):
            raise SourceError("format", f"項目の形式が違います: {name!r}")
        if name in names:
            raise SourceError("format", f"同じ名前の項目が 2 つあります: {name}")
        names.add(name)
        out.append({"name": name.strip(), "done": i.get("done", False), "source": i.get("source"),
                    "note": i.get("note"), "parts": parts})
    return out


def _notes(label, item):
    lines = [HEADER.format(label=label)]
    if isinstance(item["source"], str) and item["source"].strip():
        lines.append(f"入手場所: {item['source'].strip()}")
    parts = item["parts"]
    if parts:
        missing = [p["name"] + (f"（{p['source']}）" if isinstance(p.get("source"), str) and p["source"] else "")
                   for p in parts if not p.get("done")]
        lines.append(f"入手済み: {len(parts) - len(missing)}/{len(parts)}")
        if missing:
            lines.append("未入手: " + "、".join(missing))
    if isinstance(item["note"], str) and item["note"].strip():
        lines.append(f"メモ: {item['note'].strip()}")
    return "\n".join(lines)


# ---- applying ---------------------------------------------------------------

def _open_task_titled(project, title, linked_ids):
    for t in db.list_tasks(project=project):
        if t["title"] == title and t["id"] not in linked_ids and t["project"] == project:
            return t
    return None


def _apply(src, items):
    """Bring the tasks in line with the file. Returns {"added", "done", "reopened", "updated"} counts."""
    name, project = src["name"], src["project"]
    label = src.get("label") or name
    stats = {"added": 0, "done": 0, "reopened": 0, "updated": 0}
    with db.connect() as con:
        rows = {r["item"]: dict(r) for r in con.execute("SELECT * FROM linked_items WHERE source = ?", (name,))}
        linked_ids = {r["task_id"] for r in con.execute("SELECT task_id FROM linked_items WHERE task_id IS NOT NULL")}
    db.ensure_project(project)

    with db.connect() as con:  # rows saved before #184, or a source moved to another file
        con.execute("UPDATE linked_items SET file = ? WHERE source = ? AND file IS NOT ?", (src["file"], name, src["file"]))

    def save(item, task_id, done, notes):
        with db.connect() as con:
            con.execute("INSERT INTO linked_items(source, item, task_id, done, notes, file) VALUES(?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(source, item) DO UPDATE SET task_id = excluded.task_id, done = excluded.done, "
                        "notes = excluded.notes, file = excluded.file", (name, item, task_id, int(done), notes,
                                                                         src["file"]))

    for item in items:
        notes = _notes(label, item)
        row = rows.get(item["name"])
        task = db.get_task(row["task_id"]) if row and row["task_id"] else None
        if row is None:
            if item["done"]:  # already done the first time we see it: nothing to track
                save(item["name"], None, True, "")
                continue
            task = _open_task_titled(project, item["name"], linked_ids)
            if task:  # the user already had this task: link it instead of adding a second one
                if not task["notes"]:
                    db.update_task(task["id"], notes=notes)
                    stats["updated"] += 1
                db.set_read_only(task["id"])
                save(item["name"], task["id"], False, notes if not task["notes"] else "")
            else:
                task = db.add_task(item["name"], project=project, notes=notes, read_only=True)
                stats["added"] += 1
                save(item["name"], task["id"], False, notes)
            linked_ids.add(task["id"])
            continue

        if item["done"] and not row["done"]:
            if task and task["status"] != "done":
                db.update_task(task["id"], status="done", source="linked")
                stats["done"] += 1
            save(item["name"], row["task_id"], True, row["notes"])
            continue
        if not item["done"] and row["done"]:
            kept = notes
            if task:
                ours = task["notes"] == row["notes"]
                db.update_task(task["id"], status="todo", notes=notes if ours else None, source="linked")
                kept = notes if ours else row["notes"]
                stats["reopened"] += 1
            else:
                task = db.add_task(item["name"], project=project, notes=notes, read_only=True)
                stats["added"] += 1
            save(item["name"], task["id"], False, kept)
            continue
        if task and not item["done"] and notes != row["notes"] and task["notes"] == row["notes"]:
            db.update_task(task["id"], notes=notes)  # only while the notes are still the ones we wrote
            stats["updated"] += 1
            save(item["name"], task["id"], False, notes)
    return stats


# ---- writing a completion back to the file (#357) ---------------------------
# The file stays the source of truth: only a source the user allowed ("writeback": true) is written,
# only the `done = true/false` line of the one [[items]] block whose name matches, and only when the
# result reads back as the same file with that one item changed. Anything less certain writes
# nothing and raises WritebackFailed, so the task is not changed either.

class WritebackFailed(db.ReadOnlyTask):
    """The file could not be changed safely; the task stays as it was. Still a ReadOnlyTask, so the
    agent hub and handoffs fall back to recording the report only."""

    def __init__(self, task, reason):
        ValueError.__init__(self, f"「{task['title']}」を元のファイルに書き戻せなかったので、完了は変えていないよ"
                                  f"（{reason}）。元のファイルの done を書き換えてね。")
        self.task, self.reason = task, reason


def _config():
    return db.load_config()


def _source_for(con, task_id, cfg):
    """(source, linked_items row) for a task read from a source that allows writing back, or (None, None)."""
    srcs = {s["name"]: s for s in sources(cfg) if s.get("writeback") is True}
    if not srcs:
        return None, None
    rows = [dict(r) for r in con.execute("SELECT * FROM linked_items WHERE task_id = ?", (task_id,))]
    rows = [r for r in rows if r["source"] in srcs]
    if len(rows) != 1:
        return None, None
    return srcs[rows[0]["source"]], rows[0]


def writable_task_ids(cfg):
    """Ids of the read-only tasks whose completion is written back to their file (the screen's checkbox)."""
    names = [s["name"] for s in sources(cfg) if s.get("writeback") is True]
    if not names:
        return set()
    with db.connect() as con:
        return {r[0] for r in con.execute(
            f"SELECT task_id FROM linked_items WHERE task_id IS NOT NULL AND source IN ({','.join('?' * len(names))})",
            names)}


_HEADER_RE = re.compile(r"^[ \t]*\[")                      # any table or array-of-tables header
_ITEMS_RE = re.compile(r"^[ \t]*\[\[[ \t]*items[ \t]*\]\][ \t]*(#.*)?$")
_NAME_RE = re.compile(r"^[ \t]*name[ \t]*=")
_DONE_RE = re.compile(r"^([ \t]*done[ \t]*=[ \t]*)(true|false)([ \t]*(#.*)?)$")


def _split_eol(line):
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def set_done_in_text(text, name, done):
    """The TOML text with the `done` line of the [[items]] block named `name` set to `done`.
    Raises ValueError (with the reason in Japanese) when that one line cannot be found for sure."""
    lines = text.splitlines(keepends=True)
    blocks, start = [], None
    for i, line in enumerate(lines):
        body = _split_eol(line)[0]
        if _HEADER_RE.match(body):
            if start is not None:
                blocks.append((start, i))
            start = i if _ITEMS_RE.match(body) else None
    if start is not None:
        blocks.append((start, len(lines)))
    matched = []
    for a, b in blocks:
        names = []
        for i in range(a + 1, b):
            body = _split_eol(lines[i])[0]
            if _NAME_RE.match(body):
                try:
                    names.append(tomllib.loads(body).get("name"))
                except tomllib.TOMLDecodeError:
                    names.append(None)  # a multi-line name: cannot be matched safely
        if isinstance(names[0] if len(names) == 1 else None, str) and names[0].strip() == name:
            matched.append((a, b))
    if not matched:
        raise ValueError("ファイルにこの項目が見つからない")
    if len(matched) > 1:
        raise ValueError("同じ名前の項目が 2 つ以上ある")
    a, b = matched[0]
    hits = [i for i in range(a + 1, b) if _DONE_RE.match(_split_eol(lines[i])[0])]
    if len(hits) != 1:
        raise ValueError("項目に done = true/false の行が 1 つだけある形ではない")
    i = hits[0]
    body, eol = _split_eol(lines[i])
    m = _DONE_RE.match(body)
    if m.group(2) == ("true" if done else "false"):
        raise ValueError("ファイルではもう" + ("完了" if done else "未完了") + "になっている")
    lines[i] = m.group(1) + ("true" if done else "false") + m.group(3) + eol
    return "".join(lines)


def _same_except(before, after, name, done):
    """Does the new file read as the old one with only that item's done changed?"""
    if len(before) != len(after):
        return False
    for x, y in zip(before, after):
        if x["name"] == name:
            if y["done"] is not done or {**x, "done": done} != y:
                return False
        elif x != y:
            return False
    return True


def write_back(task, status, con):
    """Called by db.update_task when a read-only task is to be completed or reopened.
    False: its source does not allow writing back (the caller refuses as before). True: the file now
    says so and linked_items agrees, so the task may change. Raises WritebackFailed otherwise."""
    cfg = _config()
    src, row = _source_for(con, task["id"], cfg)
    if not src:
        return False
    done = status == "done"
    path = src["file"]
    try:
        before_stat = os.stat(path)
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise WritebackFailed(task, f"ファイルを読めない: {e.__class__.__name__}")
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw[3 if bom else 0:].decode("utf-8")
        old_items = _parse_items(text)
        new_text = set_done_in_text(text, row["item"], done)
        new_items = _parse_items(new_text)
    except SourceError as e:
        raise WritebackFailed(task, str(e))
    except (UnicodeDecodeError, ValueError) as e:
        raise WritebackFailed(task, str(e))
    if not _same_except(old_items, new_items, row["item"], done):
        raise WritebackFailed(task, "書き換えるとほかの項目まで変わってしまう")
    data = (b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8")
    # The reading loop holds this lock while it writes tasks; the caller may hold a DB transaction
    # (the agent hub's release), so never wait for it without end.
    if not _lock.acquire(timeout=LOCK_SECONDS):
        raise WritebackFailed(task, "ファイルの読み込み中で書けない。少し待ってからもう一度")
    try:
        try:
            now_stat = os.stat(path)
            if (now_stat.st_mtime_ns, now_stat.st_size) != (before_stat.st_mtime_ns, before_stat.st_size):
                raise WritebackFailed(task, "書き込む直前にファイルが変わった")
            tmp = f"{path}.es-agent-{os.getpid()}.tmp"
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            st = os.stat(path)
        except OSError as e:
            raise WritebackFailed(task, f"ファイルに書けない: {e.__class__.__name__}")
        # The next read of the file must find nothing to do: not undo the change, not add a task again.
        con.execute("UPDATE linked_items SET done = ? WHERE source = ? AND item = ?",
                    (int(done), row["source"], row["item"]))
        _seen[(src["name"], path)] = (st.st_mtime_ns, st.st_size)
    finally:
        _lock.release()
    log.info("linked todo %s: wrote done=%s for %s", src["name"], done, row["item"])
    return True


# ---- README in the source's directory (#184) --------------------------------
# An agent working in the other repository cannot see from there that E.S. Agent reads the file,
# nor how to complete a task. Only a directory named .es-agent gets one: it is E.S. Agent's own,
# kept out of git; other directories (WarframeDocument's TODO/data) belong to the repository.

README = "README.md"
README_DIR = ".es-agent"
BEGIN = "<!-- es-agent:begin -->"
END = "<!-- es-agent:end -->"
README_BODY = """\
> この印の間は E.S. Agent が自動で書き換えます。書き足すときは印の外に書いてください。

# .es-agent: E.S. Agent が読み取る TODO

このディレクトリの TOML ファイルは、E.S. Agent が約 60 秒ごとに読み取り、タスクとして取り込んでいます。
{intro}

| ファイル | ソース名 | 取り込み先のプロジェクト | E.S. Agent での完了 |
|---|---|---|---|
{rows}

## 完了のつけ方

- 該当する `[[items]]` の `done` を `true` に書き換えて保存する。約 60 秒でタスクが完了になる（E.S. Agent の `/sync` ならすぐ）。
- `false` に戻すとタスクは再開する。
{complete}
## 項目の形式

```toml
[[items]]
name = "設計を決める"  # 必須。ファイルの中で一意。タスクとの対応に使うので、変えると別の項目になる
done = false           # 完了なら true
note = "補足"          # 任意。タスクのメモに入る
source = "入手場所"    # 任意。タスクのメモに入る
parts = [{{ name = "設計図", done = false, source = "入手場所" }}]  # 任意。部品ごとの進み具合
```

- ファイルが TOML として壊れている、`[[items]]` がない、`name` がない・重複している、知らない形のときは、**タスクを何も変えず**、E.S. Agent の画面に理由を出す。
- ファイルから消した項目のタスクは消えない（完了にもならない）。

## 注意

- このディレクトリは E.S. Agent 用のローカルな資料。**コミットしない**（`.git/info/exclude` などで追跡外にする）。
"""


def _cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


READ_ONLY_INTRO = "**ファイルが正本**で、E.S. Agent からは書き換えません。"
WRITEBACK_INTRO = ("**ファイルが正本**です。E.S. Agent からは、表で「ファイルに書き戻す」になっているファイルの"
                   "項目の `done` の行だけを書き換えます。")
READ_ONLY_RULE = "- E.S. Agent の画面・チャット・MCP の `update_task`・Google ToDo からは完了にできない（読み取り専用のタスク）。\n"
WRITEBACK_RULE = (
    "- 「ファイルに書き戻す」のファイルは、E.S. Agent の画面のチェック・MCP の `update_task`・エージェントハブの完了"
    "（`release`、引き継ぎの完了）でも完了・再開できる。そのとき E.S. Agent が、該当する `[[items]]` の"
    " `done = true/false` の行だけを書き換える（コメント・並び・改行コードはそのまま）。"
    "項目が見つからない・同じ名前が 2 つある・`done` の行がない・直前にファイルが変わったときは、書かずに失敗を返し、タスクも変えない。\n"
    "- チャット・Google ToDo からは、どのファイルのタスクも完了にできない。\n"
    "- 「読み取りのみ」のファイルは、E.S. Agent の画面・MCP の `update_task` からも完了にできない。\n")


def readme_block(srcs):
    rows = "\n".join(f"| `{_cell(os.path.basename(s['file']))}` | {_cell(s.get('label') or s['name'])} "
                     f"| {_cell(s['project'])} | {'ファイルに書き戻す' if s.get('writeback') is True else '読み取りのみ'} |"
                     for s in srcs)
    wb = any(s.get("writeback") is True for s in srcs)
    return BEGIN + "\n" + README_BODY.format(rows=rows, intro=WRITEBACK_INTRO if wb else READ_ONLY_INTRO,
                                             complete=WRITEBACK_RULE if wb else READ_ONLY_RULE) + END


def merged_readme(old, block):
    """The README with our block replaced; what the user wrote outside the marks stays as it is."""
    if old is None:
        return block + "\n"
    i = old.find(BEGIN)
    j = old.find(END, i) if i >= 0 else -1
    if j >= 0:
        return old[:i] + block + old[j + len(END):]
    return block + "\n\n" + old  # a README of the user's own: ours goes on top


def update_readmes(cfg):
    """Write the README of each .es-agent directory with sources, only when its text changes. Returns paths written."""
    dirs = {}
    for s in sources(cfg):
        d = os.path.dirname(os.path.abspath(s["file"]))
        if os.path.basename(d).lower() == README_DIR:
            dirs.setdefault(d, []).append(s)
    written = []
    for d, srcs in dirs.items():
        if not os.path.isdir(d):
            continue
        path = os.path.join(d, README)
        try:
            try:
                with open(path, encoding="utf-8", newline="") as f:
                    old = f.read()
            except FileNotFoundError:
                old = None
            new = merged_readme(old, readme_block(srcs))
            if new != old:
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(new)
                written.append(path)
        except (OSError, UnicodeDecodeError) as e:  # never let the README stop the tasks
            log.warning("linked todo README %s: %s", path, e)
    return written


# ---- running ----------------------------------------------------------------

def _set_status(name, **kw):
    db.set_setting("linked:" + name, json.dumps(kw, ensure_ascii=False))


def status(cfg):
    out = []
    for s in sources(cfg):
        try:
            st = json.loads(db.get_setting("linked:" + s["name"]) or "{}")
        except ValueError:
            st = {}
        out.append({"name": s["name"], "label": s.get("label") or s["name"], "project": s["project"],
                    "file": s["file"], "state": st.get("state", "waiting"), "checked_at": st.get("checked_at"),
                    "error": st.get("error", ""), "open": st.get("open"), "total": st.get("total")})
    return out


def sync_source(src, force=False):
    """Read one source and apply it. Returns its stats, or None when the file was unchanged."""
    path = src["file"]
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    key = (src["name"], path)
    if not force and stamp is not None and _seen.get(key) == stamp:
        return None
    failed = _failed.get(key)
    if not force and stamp is not None and failed is not None and failed[0] == stamp and failed[2] in ("broken", "format"):
        return None  # the same broken file as last time: nothing new to read, log or show (#354)
    # A file that could not be read (permissions, a lock) is tried again every time: that can pass
    # without the file changing. Only the warning is not repeated.
    checked = dt.datetime.now().isoformat(timespec="seconds")
    try:
        items = read_items(path)
    except SourceError as e:
        _seen.pop(key, None)
        _failed[key] = (stamp, str(e), e.state)
        if failed is not None and failed[1] == str(e):
            return None if not force else {"state": e.state, "error": str(e)}  # e.g. still missing: said once
        _set_status(src["name"], state=e.state, checked_at=checked, error=str(e))
        log.warning("linked todo %s: %s", src["name"], e)
        return {"state": e.state, "error": str(e)}
    if _failed.pop(key, None) is not None:
        log.info("linked todo %s: readable again", src["name"])
    stats = _apply(src, items)
    _seen[key] = stamp
    _set_status(src["name"], state="ok", checked_at=checked, error="",
                open=sum(1 for i in items if not i["done"]), total=len(items))
    if any(stats.values()):
        log.info("linked todo %s: %s", src["name"], stats)
    return {"state": "ok", **stats}


def run_once(cfg, force=False):
    """{source name: stats} for the sources that were read. Any task change asks Google to sync."""
    results = {}
    with _lock:
        for src in sources(cfg):
            try:
                r = sync_source(src, force)
            except Exception as e:  # one broken source must not stop the others or the loop
                log.exception("linked todo %s failed", src["name"])
                _set_status(src["name"], state="error", checked_at=dt.datetime.now().isoformat(timespec="seconds"),
                            error=str(e))
                r = {"state": "error", "error": str(e)}
            if r is not None:
                results[src["name"]] = r
        update_readmes(cfg)
    if any(r.get(k) for r in results.values() for k in ("added", "done", "reopened", "updated")):
        import gsync
        gsync.request()
    return results


def describe(results):
    """One line per source for /sync."""
    lines = []
    for name, r in results.items():
        if r["state"] != "ok":
            lines.append(f"{name}: 取り込めませんでした（{r['error']}）")
            continue
        changes = [f"{label}{r[k]}" for k, label in (("added", "追加"), ("done", "完了"), ("reopened", "再開"),
                                                     ("updated", "メモ更新")) if r[k]]
        lines.append(f"{name}: " + ("、".join(changes) if changes else "変更なし"))
    return "\n".join(lines)


def _loop(cfg):
    while True:
        try:
            run_once(cfg)
        except Exception:
            log.exception("linked todo loop failed")
        time.sleep(INTERVAL_SECONDS)


def start(cfg):
    if sources(cfg):
        threading.Thread(target=_loop, args=(cfg,), name="linked-todos", daemon=True).start()
