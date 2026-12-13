"""Put `.es-agent/` into each registered project folder, so coding agents find the hub (#355).

- `.es-agent/PROTOCOL.md`: 10-15 lines. The project's name, the commands, and when to call them.
- `.es-agent/skills/esagent-workflow/SKILL.md`: the details (handoffs, splitting tasks, conflicts),
  read only when an agent needs them.
- `.es-agent/` is added to the repository's own `.git/info/exclude` (never to .gitignore), so the
  team's repository shows no change.

Agents in parallel work in Git worktrees (design §4.3). Untracked files do not appear in a new
worktree, so the same files are written into every worktree of the repository as well.
Files are rewritten only when their text changes; running this again changes nothing.
"""
import logging
import os
import re

import db

log = logging.getLogger("esagent")
DIR = ".es-agent"
HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "agent_cli.py")
MCP = os.path.join(HERE, "mcp_server.py")

PROTOCOL = """# EsAgent 連携プロトコル（自動生成・編集しない）
プロジェクト: {name}
CLI: python "{cli}" <claim|peers|memo|done> --project "{name}"
MCP（任意）: python "{mcp}" --mode worker → ツール hub_sync
- 雑談・調査・単発の質問では EsAgent を呼ばない。
- コードの編集・実装に着手する直前に 1 回だけ claim する:
  claim --agent <名前> [--task <EsAgentタスクID>] --paths <編集するパス…>
- ok:false（衝突）なら作業を止めて人に確認する。ok:true なら peers と notices を読んでから始める。
- 並列作業は必ず別の Git worktree で行う（Unity は同じフォルダで同時に触らない）。
- 共通インターフェースの変更など影響の広い修正だけ memo する（200字以内）。
- 30 分を超える作業は heartbeat --session <id>、人の返事待ちは --waiting を付ける。
- 完了したら 1 回だけ done --session <id> --summary "<何をしたか>"（タスク更新・ロック解放・Es への通知）。
- 共有資源を使うコマンドは `es-lock <資源名> -- <コマンド>` で実行（自動待機・解放）。対象: unity-editor, port:3000
  （--project 自動推定・待機既定 180 秒・TTL 既定 5 分。緊急解放: unlock --resource <資源名> --force）
- 詳しい手順: .es-agent/skills/esagent-workflow/SKILL.md
"""

SKILL = """---
name: esagent-workflow
description: EsAgent のタスク・引き継ぎ・並列作業ロックの詳しい手順。衝突したとき、タスクを分けるとき、引き継ぎを完了するときに読む。
---
# EsAgent ワークフロー（プロジェクト: {name}）

## 着手と完了
1. 編集の前に `python "{cli}" claim --project "{name}" --agent <名前> --task <ID> --paths <パス…>`。
   - `--paths` はディレクトリなら前方一致でロックされる。`.` はプロジェクト全体。
   - `--cwd` と `--branch` は省略すると今のフォルダと Git のブランチが入る。
2. 返事の `session` を覚えておく。`peers` は同じプロジェクトで動いている他のエージェント、`notices` は未読の連絡。
3. 終わったら `python "{cli}" done --session <session> --summary "<何をしたか・残り>"`。
   - タスクを完了にしないときは `--keep-open`、黒猫 Es に知らせないときは `--no-notify`。
4. ロックは最後の更新から 30 分（`--ttl` で変更）で自動的に切れる。長い作業は `heartbeat --session <session>`。

## 衝突したとき（`ok:false`）
- `reason: task` … 同じタスクを別のエージェントが担当中。重ねて着手しない。
- `reason: paths` … 編集範囲が重なっている。範囲を分けられるなら `--paths` を絞ってやり直す。
- `reason: same_worktree` … Unity プロジェクトで同じ作業フォルダを使っている。`git worktree add` で別のフォルダを作る。
- 相手が止まっているように見えても、自分でロックを外さない。人に伝える（EsAgent の画面の「稼働中のエージェント」から人が解放できる）。

## 引き継ぎから始めた作業
- EsAgent の引き継ぎ文に `handoff_id` があるときは `claim --handoff <id>` で着手すると、`done` が引き継ぎの結果として記録される。

## タスクを分ける
- 作業中に見つけた別の作業は、MCP の `add_task`（または人に頼む）で EsAgent のタスクにする。1 タスク = 1 つの完了条件。

## 他のエージェントへの連絡
- `memo --project "{name}" --agent <名前> "<200字以内>"`。共通インターフェース・データ形式の変更、作業を止めている原因など、他者が知らないと壊れることだけ。

## 共有リソースの排他ロック（es-lock）
- Unity Editor（`unity-editor`）や開発サーバー（`port:3000`）など同時に 1 つしか使えない資源は、`es-lock <資源名> -- <コマンド>`（または `python "{cli}" run <資源名> -- <コマンド>`）で実行すると、FIFO 順番待ち後に取得し終了時に自動解放する。
- 異常終了等でロックが残ったときは `python "{cli}" unlock --resource <資源名> --force` で強制解放できる。
"""


def _git_top(folder):
    """The top of the working copy that contains folder (nearest parent with .git), or None."""
    probe = os.path.normpath(os.path.abspath(folder))
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent


def _git_common_dir(top):
    """The repository's shared .git folder (where info/exclude lives) for a working copy's top."""
    dot = os.path.join(top, ".git")
    if os.path.isdir(dot):
        return dot
    try:  # a linked worktree: "gitdir: <main>/.git/worktrees/<name>"
        with open(dot, encoding="utf-8", errors="replace") as f:
            line = f.read().strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.normpath(os.path.join(top, line[len("gitdir:"):].strip()))
    try:
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8", errors="replace") as f:
            return os.path.normpath(os.path.join(gitdir, f.read().strip()))
    except OSError:
        return gitdir


def worktrees(common):
    """Every working copy of the repository: the main one (the folder holding .git), then the linked
    ones (from .git/worktrees/*/gitdir)."""
    out = []
    if os.path.basename(common) == ".git" and os.path.isdir(os.path.dirname(common)):
        out.append(os.path.dirname(common))
    base = os.path.join(common, "worktrees")
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            try:
                with open(os.path.join(base, name, "gitdir"), encoding="utf-8", errors="replace") as f:
                    dotgit = f.read().strip()
            except OSError:
                continue
            folder = os.path.dirname(os.path.normpath(dotgit))
            if os.path.isdir(folder):
                out.append(folder)
    return out


def _write(path, text):
    """Write only when the text differs. True if written."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except (OSError, UnicodeDecodeError):
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db.write_atomic(path, text)
    return True


def exclude(common, rel="."):
    """Add `/<rel>/.es-agent/` to info/exclude once. True if added. The file's existing bytes are kept
    as they are (it may hold comments in any encoding); the rule itself is ASCII or UTF-8."""
    # Folder names are literal: escape what Git reads as a pattern (Game[1] is not a character class).
    prefix = "" if rel in ("", ".") else re.sub(r"([\\*?\[\]!#])", r"\\\1",
                                                 rel.replace(os.sep, "/").strip("/")) + "/"
    rule = f"/{prefix}{DIR}/"
    path = os.path.join(common, "info", "exclude")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        raw = b""
    lines = {line.strip() for line in raw.splitlines()}
    want = {rule, rule.rstrip("/"), rule.lstrip("/"), rule.strip("/")}
    if {w.encode("utf-8") for w in want} & lines:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sep = b"" if not raw or raw.endswith(b"\n") else b"\n"
    with open(path, "ab") as f:
        f.write(sep + b"# EsAgent local files (added automatically)\n" + rule.encode("utf-8") + b"\n")
    return True


def files(name):
    return {
        os.path.join(DIR, "PROTOCOL.md"): PROTOCOL.format(name=name, cli=CLI, mcp=MCP),
        os.path.join(DIR, "skills", "esagent-workflow", "SKILL.md"): SKILL.format(name=name, cli=CLI),
    }


def setup(name, folder):
    """Write `.es-agent/` into the project folder (and its worktrees). Returns what changed.
    A Unity project in a subfolder of the repository gets the same files: agents started there must
    find the hub, under the repository's project name (#359)."""
    if not folder or not os.path.isdir(folder):
        return {"project": name, "skipped": "no folder"}
    out = _setup_one(name, folder)
    for sub in db.nested_unity(folder):
        more = _setup_one(name, sub)
        out["written"] += more["written"]
        out["excluded"] = out.get("excluded", False) or more.get("excluded", False)
    return out


def _setup_one(name, folder):
    top = _git_top(folder)
    common = _git_common_dir(top) if top else None
    rel = os.path.relpath(os.path.abspath(folder), top) if common else "."
    # The same place in every working copy (the folder may be a subfolder of the repository).
    targets, seen = [], set()
    for root in [folder] + ([os.path.normpath(os.path.join(w, rel)) for w in worktrees(common)] if common else []):
        key = os.path.normcase(os.path.normpath(os.path.abspath(root)))
        if key not in seen and os.path.isdir(root):
            seen.add(key)
            targets.append(root)
    written = []
    for target in targets:
        for inner, text in files(name).items():
            if _write(os.path.join(target, inner), text):
                written.append(os.path.join(target, inner))
    out = {"project": name, "folder": folder, "written": written}
    if common:
        out["excluded"] = exclude(common, rel)
    return out


def setup_all(only=None):
    """Every registered project with a folder (or the one named). Failures are logged, not raised."""
    results = []
    with db.connect() as con:
        if only:
            p = db.find_project(con, only)
            if not p:
                return {"ok": False, "error": f"project not found: {only}"}
            rows = [dict(p)]
        else:
            rows = [dict(r) for r in con.execute(
                "SELECT name, folder FROM projects WHERE folder IS NOT NULL AND folder != ''")]
    for p in rows:
        try:
            results.append(setup(p["name"], p.get("folder")))
        except (OSError, ValueError) as e:
            log.warning("es-agent setup failed for %s: %s", p["name"], e)
            results.append({"project": p["name"], "error": str(e)})
    return {"ok": True, "projects": results}
