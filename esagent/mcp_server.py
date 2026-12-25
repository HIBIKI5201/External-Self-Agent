"""MCP server (stdio) that exposes E.S. Agent as a shared External Self hub (#324).

Registered as `esagent` for Claude Code, Codex, Antigravity, and Gemini CLI.
Speaks newline-delimited JSON-RPC 2.0 over stdio.

Modes (#355): `--mode full` (default) lists every tool; `--mode worker` lists only the six a coding
agent needs, with short descriptions, so the schema it pays for on every turn is about half.
Answers are compact JSON (no indentation), and list_tasks returns summaries without notes.
"""
import datetime as dt
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_hub  # noqa: E402
import db  # noqa: E402
import local_api  # noqa: E402

PROTOCOL_VERSION = "2025-06-18"

TOOLS = [
    {
        "name": "list_tasks",
        "description": "EsAgent のタスク一覧（id・タイトル・状態・締切・プロジェクトだけ）を返す。メモは get_task で。project で絞り込み可能。",
        "inputSchema": {"type": "object", "properties": {
            "include_done": {"type": "boolean", "description": "完了済みも含める"},
            "project": {"type": "string", "description": "プロジェクト名（部分一致）"},
        }},
    },
    {
        "name": "get_task",
        "description": "タスク1件の詳細（メモを含む）を返す。読み取り専用のタスクは source_file に完了をつける元のファイルが入る。",
        "inputSchema": {"type": "object", "properties": {"task_id": {"type": "integer"}},
                        "required": ["task_id"]},
    },
    {
        "name": "add_task",
        "description": "タスクを追加する。作業中に見つけたフォローアップなどに使う。",
        "inputSchema": {"type": "object", "properties": {
            "title": {"type": "string"},
            "project": {"type": "string", "description": "既存のプロジェクト名。見つからなければエラーになる（候補が返る）"},
            "due": {"type": "string", "description": "YYYY-MM-DD"},
            "notes": {"type": "string"},
            "source_ai": {"type": "string", "description": "呼び出し元 AI 名（任意）"},
        }, "required": ["title"]},
    },
    {
        "name": "update_task",
        "description": "タスクを更新する。notes_append は日付付きの経過メモ（進み具合・決めたこと）に1件足す。メモ本文は変えない。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "integer"},
            "status": {"type": "string", "enum": list(db.STATUSES)},
            "title": {"type": "string"},
            "due": {"type": "string", "description": "YYYY-MM-DD、空文字で締切を消す"},
            "notes_append": {"type": "string"},
        }, "required": ["task_id"]},
    },
    {
        "name": "complete_handoff",
        "description": "EsAgent から引き継いだ作業の結果を記録する。引き継ぎ文に書かれた handoff_id を使う。",
        "inputSchema": {"type": "object", "properties": {
            "handoff_id": {"type": "integer"},
            "summary": {"type": "string", "description": "何をしたか、残っている課題"},
            "task_done": {"type": "boolean", "description": "タスク自体が完了したか（既定 true）"},
        }, "required": ["handoff_id", "summary"]},
    },
    {
        "name": "get_memories",
        "description": "Es が覚えているユーザーについての記憶（好み・方針・前提）の一覧を返す。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "最大件数（既定 30）"},
        }},
    },
    {
        "name": "add_memory",
        "description": "ユーザーについて長期的に覚えておくべき一文を Es の記憶に追加する。",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "記憶する一文"},
        }, "required": ["text"]},
    },
    {
        "name": "get_project_context",
        "description": "登録済みプロジェクトの一覧（説明・作業フォルダ・種別）を返す。project で部分一致絞り込み可能。",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string", "description": "プロジェクト名（部分一致、省略時は全件）"},
        }},
    },
    {
        "name": "get_recent_chat",
        "description": "E.S. Agent の直近の会話履歴を返す。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "件数（既定 10、最大 30）"},
        }},
    },
    {
        "name": "get_calendar_events",
        "description": "ローカルキャッシュ済みの Google カレンダー予定を返す（今日から days 日先まで）。",
        "inputSchema": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "何日先まで取得するか（既定 7、最大 90）"},
        }},
    },
    {
        "name": "notify_es",
        "description": "外部 AI の進捗や完了をデスクトップの黒猫 Es の吹き出しと発言ログに知らせる。",
        "inputSchema": {"type": "object", "properties": {
            "message": {"type": "string", "description": "ユーザーへ知らせる短いメッセージ（200字以内）"},
            "source_ai": {"type": "string", "description": "呼び出し元 AI 名（例: claude, codex, antigravity, gemini）"},
            "event": {"type": "string", "enum": ["task_added", "claim", "conflict", "waiting", "error", "done", "info"], "description": "イベント種別（既定 info）"},
            "speak": {"type": "boolean", "description": "TTS 読み上げを行うか（既定 true）"},
        }, "required": ["message"]},
    },
    {
        "name": "hub_sync",
        "description": ("並列作業の管制。action=claim: 編集前に1回（task_id・paths の衝突があれば ok:false で止まる。"
                        "なければ session・peers・notices が返る）。memo: 他のエージェントへの200字以内の連絡。"
                        "heartbeat: 延長・status=waiting_user。peers: 稼働状況。release: 完了時に1回（タスク更新・ロック解放・Es へ通知）。"),
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["claim", "memo", "heartbeat", "peers", "release"]},
            "agent": {"type": "string", "description": "エージェント名（例: claude-unity）"},
            "project": {"type": "string", "description": "EsAgent のプロジェクト名（省略時は cwd から推定）"},
            "task_id": {"type": "integer"},
            "handoff_id": {"type": "integer"},
            "paths": {"type": "array", "items": {"type": "string"}, "description": "編集するパス（ディレクトリは前方一致）"},
            "cwd": {"type": "string", "description": "作業ディレクトリ（worktree の絶対パス。Unity では必須）"},
            "git_branch": {"type": "string"},
            "ttl_min": {"type": "integer", "description": "ロックの有効分数（既定 30）"},
            "session": {"type": "string", "description": "claim が返した session"},
            "status": {"type": "string", "enum": ["working", "waiting_user"]},
            "message": {"type": "string", "description": "memo の本文（200字以内）"},
            "summary": {"type": "string", "description": "release の作業要約"},
            "task_done": {"type": "boolean", "description": "release でタスクを完了にするか（既定 true）"},
            "notify": {"type": "boolean", "description": "release で黒猫 Es に知らせるか（既定 true）"},
        }, "required": ["action"]},
    },
]

# The worker mode's tools, with descriptions cut to what a coding agent needs (#355).
WORKER_DESCRIPTIONS = {
    "list_tasks": "タスク一覧（要約のみ）。project で絞り込み。",
    "get_task": "タスク1件の詳細・メモ・最近の経過メモ。",
    "update_task": "タスク更新。notes_append は経過メモに1件追加。",
    "complete_handoff": "引き継ぎ（handoff_id）の結果を記録。",
    "hub_sync": ("並列作業の管制。claim=編集前に1回（衝突なら ok:false で止まる）、memo=他者への200字連絡、"
                 "heartbeat=延長、peers=稼働状況、release=完了時に1回。"),
    "notify_es": "黒猫 Es に進捗・完了を知らせる（200字以内）。",
}
MODES = ("full", "worker")
MODE = "full"


def _strip_descriptions(schema):
    """The worker mode keeps property names and types; per-property descriptions go."""
    out = {k: v for k, v in schema.items() if k != "properties"}
    if "properties" in schema:
        out["properties"] = {name: {k: v for k, v in prop.items() if k != "description"}
                             for name, prop in schema["properties"].items()}
    return out


def tools(mode=None):
    mode = mode or MODE
    if mode == "worker":
        by_name = {t["name"]: t for t in TOOLS}
        return [{"name": n, "description": d, "inputSchema": _strip_descriptions(by_name[n]["inputSchema"])}
                for n, d in WORKER_DESCRIPTIONS.items()]
    return TOOLS


MUTATING_TOOLS = {"add_task", "update_task", "complete_handoff", "add_memory"}
TASK_SUMMARY = ("id", "title", "status", "due", "project")


def _post_local(path, payload):
    """POST to the running EsAgent server; returns True if delivered."""
    return local_api.post(path, payload)


def dumps(result):
    """Compact JSON: indentation and spaces after separators cost tokens on every answer (#355)."""
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def _hub(args):
    action = args.get("action")
    if action == "claim":
        return agent_hub.claim(args.get("agent"), project=args.get("project"), task_id=args.get("task_id"),
                               paths=args.get("paths"), cwd=args.get("cwd"), git_branch=args.get("git_branch"),
                               ttl_min=args.get("ttl_min") or agent_hub.DEFAULT_TTL_MIN,
                               session_id=args.get("session"), handoff_id=args.get("handoff_id"),
                               notify=args.get("notify", True) is not False)
    if action == "memo":
        return agent_hub.memo(args.get("project"), args.get("agent"), args.get("message"),
                              session_id=args.get("session"), cwd=args.get("cwd"))
    if action == "heartbeat":
        return agent_hub.heartbeat(args["session"], status=args.get("status"),
                                   ttl_min=args.get("ttl_min") or agent_hub.DEFAULT_TTL_MIN,
                                   notify=args.get("notify", True) is not False)
    if action == "peers":
        return agent_hub.peers(args.get("project"), cwd=args.get("cwd"), agent=args.get("agent"))
    if action == "release":
        return agent_hub.release(args["session"], args.get("summary", ""),
                                 task_done=args.get("task_done", True) is not False,
                                 notify=args.get("notify", True) is not False)
    raise ValueError("action must be claim, memo, heartbeat, peers or release")


def poke_server():
    """Tell the running EsAgent server to sync to Google now; harmless if it is not running."""
    _post_local("/api/poke", {})


def call_tool(name, args):
    if name == "list_tasks":
        # Summaries only: notes can be long and are fetched with get_task when needed (#355).
        return [{k: t[k] for k in TASK_SUMMARY if t.get(k) not in (None, "")}
                for t in db.list_tasks(include_done=bool(args.get("include_done")), project=args.get("project"))]
    if name == "get_task":
        t = db.get_task(args["task_id"])
        if t and t["read_only"]:
            t["source_file"] = db.source_file(t["id"])  # where it is completed (#184)
        if t:
            t["logs"] = [{"at": l["created_at"][:16], "body": l["body"]} for l in db.list_task_logs(t["id"], limit=20)]
        return t or {"error": "task not found"}
    if name == "add_task":
        if args.get("project"):
            with db.connect() as con:
                if not db.find_project(con, args["project"]):
                    names = "、".join(p["name"] for p in db.list_projects())
                    return {"error": f"project not found: {args['project']} (projects: {names})"}  # #197
        src_ai = (args.get("source_ai") or "MCP").strip()[:30] or "MCP"
        task = db.add_task(args["title"], project=args.get("project"), due=args.get("due"),
                           notes=args.get("notes", ""), source="mcp", source_ai=src_ai)
        try:
            title = str(task.get("title") or args["title"]).strip()[:120]
            local_api.notify_es(
                f"タスク「{title}」を登録したよ",
                source_ai=args.get("source_ai") or "MCP",
                send=lambda path, payload: _post_local(path, payload),
                event="task_added",
            )
        except Exception:
            pass
        return task
    if name == "update_task":
        return db.update_task(args["task_id"], title=args.get("title"), status=args.get("status"),
                              due=args.get("due"), notes_append=args.get("notes_append")) \
            or {"error": "task not found"}
    if name == "complete_handoff":
        return db.complete_handoff(args["handoff_id"], args["summary"],
                                   task_done=args.get("task_done", True)) \
            or {"error": "handoff not found"}
    if name == "get_memories":
        limit = max(1, min(100, int(args.get("limit") or 30)))
        return db.list_memories()[:limit]
    if name == "add_memory":
        text = str(args.get("text") or "").strip()[:300]
        if not text:
            return {"error": "text is required"}
        mid = db.add_memory(text)
        return {"id": mid, "content": text}
    if name == "get_project_context":
        q = (args.get("project") or "").strip().lower()
        items = db.list_projects()
        if q:
            items = [p for p in items if q in (p.get("name") or "").lower()]
        return items
    if name == "get_recent_chat":
        limit = max(1, min(30, int(args.get("limit") or 10)))
        rows = db.recent_messages(limit, roles=("user", "assistant", "es"))
        return [{"id": r["id"], "role": r["role"], "content": r["content"], "created_at": r["created_at"]} for r in rows]
    if name == "get_calendar_events":
        days = max(1, min(90, int(args.get("days") or 7)))
        start = dt.date.today().isoformat()
        end = (dt.date.today() + dt.timedelta(days=days)).isoformat()
        with db.connect() as con:
            rows = con.execute(
                "SELECT cal_name, title, start, end, all_day, location FROM calendar_events "
                "WHERE start >= ? AND start <= ? ORDER BY start ASC LIMIT 100",
                (start, end + "T23:59:59"),
            ).fetchall()
        return [dict(r) for r in rows]
    if name == "notify_es":
        return local_api.notify_es(args.get("message"), args.get("source_ai") or "AI",
                                   send=lambda path, payload: _post_local(path, payload),
                                   event=args.get("event") or "info",
                                   speak=args.get("speak", True) is not False)
    if name == "hub_sync":
        try:
            return _hub(args)
        except agent_hub.HubError as e:
            return {"error": str(e)}
    raise KeyError(name)


def handle(msg):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "esagent", "version": "0.2.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tools()}
    if method == "tools/call":
        try:
            if params["name"] not in {t["name"] for t in tools()}:
                raise KeyError(params["name"])
            result = call_tool(params["name"], params.get("arguments") or {})
            if params["name"] in MUTATING_TOOLS:
                poke_server()
            text = dumps(result)
            return {"content": [{"type": "text", "text": text}], "isError": False}
        except KeyError as e:
            return {"content": [{"type": "text", "text": f"unknown tool or missing argument: {e}"}],
                    "isError": True}
        except Exception as e:
            return {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    raise NotImplementedError(method)


def _mode(argv):
    """--mode worker / --mode=worker, else the ESAGENT_MCP_MODE environment variable, else full."""
    mode = os.environ.get("ESAGENT_MCP_MODE") or "full"
    for i, a in enumerate(argv):
        if a == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1]
        elif a.startswith("--mode="):
            mode = a.split("=", 1)[1]
    if mode not in MODES:
        raise SystemExit(f"unknown mode: {mode} (choices: {', '.join(MODES)})")
    return mode


def main():
    global MODE
    MODE = _mode(sys.argv[1:])
    stdin = open(sys.stdin.fileno(), encoding="utf-8", closefd=False)
    stdout = open(sys.stdout.fileno(), "w", encoding="utf-8", newline="\n", closefd=False)
    db.init()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:  # notification
            continue
        try:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg)}
        except NotImplementedError as e:
            reply = {"jsonrpc": "2.0", "id": msg["id"],
                     "error": {"code": -32601, "message": f"method not found: {e}"}}
        except Exception:
            reply = {"jsonrpc": "2.0", "id": msg["id"],
                     "error": {"code": -32603, "message": traceback.format_exc(limit=2)}}
        stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        stdout.flush()


if __name__ == "__main__":
    main()
