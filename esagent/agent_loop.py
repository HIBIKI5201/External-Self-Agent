"""Read-only ReAct autonomous investigation loop for /deep (SPD-3).

Runs up to `max_steps` (default 5) within `total_timeout` (default 90s) using the `deep`
LLM tier and 8 strictly read-only local/Google harness tools. Irreversible writes are never
permitted inside this loop (enforced by READ_ONLY_TOOLS allowlist).
"""
import datetime as dt
import json
import logging
import time

import db
import llm

log = logging.getLogger("esagent.agent_loop")

DEFAULT_MAX_STEPS = 5
DEFAULT_TOTAL_TIMEOUT = 90.0

SYSTEM_PROMPT = (
    "あなたは E.S. Agent の深い調査モード（/deep）です。"
    "提供された読み取り専用ツールだけを必要に応じて呼び出し、根拠に基づいて日本語で簡潔かつ正確に回答してください。"
    "書き込み・削除・送信などの変更操作は行わず、必要な変更がある場合はユーザーへ提案として提示してください。"
)


def _tool_spec(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
            },
        },
    }


TOOL_SPECS: list[dict] = [
    _tool_spec("list_tasks", "現在の未完了・進行中タスク一覧を取得する（読み取り専用）", {
        "include_done": {"type": "boolean", "description": "完了タスクも含めるか"},
    }),
    _tool_spec("search_memories", "保存済みメモ・記憶をキーワードで検索する（読み取り専用）", {
        "query": {"type": "string", "description": "検索キーワード（空なら最新件）"},
    }),
    _tool_spec("calendar_events", "指定日のGoogleカレンダー予定を取得する（読み取り専用）", {
        "date": {"type": "string", "description": "YYYY-MM-DD（省略時は今日）"},
    }),
    _tool_spec("calendar_free_slots", "指定日のGoogleカレンダー空き時間枠を取得する（読み取り専用）", {
        "date": {"type": "string", "description": "YYYY-MM-DD（省略時は今日）"},
    }),
    _tool_spec("gmail_search", "Gmailメッセージを検索・一覧取得する（読み取り専用）", {
        "query": {"type": "string", "description": "検索クエリ"},
        "unread_only": {"type": "boolean", "description": "未読のみ"},
    }),
    _tool_spec("drive_search", "Google Driveのファイルをキーワード検索する（読み取り専用）", {
        "query": {"type": "string", "description": "ファイル名・キーワード"},
    }),
    _tool_spec("contacts_search", "Google連絡先を名前やメールで検索する（読み取り専用）", {
        "query": {"type": "string", "description": "検索語"},
    }),
    _tool_spec("daily_brief", "今日のブリーフィング（予定・締切・優先事項）を取得する（読み取り専用）"),
]

READ_ONLY_TOOLS: frozenset[str] = frozenset(t["function"]["name"] for t in TOOL_SPECS)


def run_readonly_tool(name: str, args: dict | None = None) -> dict:
    """Execute one allowlisted read-only tool and return a JSON-serializable dict."""
    if name not in READ_ONLY_TOOLS:
        return {"ok": False, "error": f"tool '{name}' is not allowed in read-only ReAct loop"}
    a = args if isinstance(args, dict) else {}
    try:
        if name == "list_tasks":
            rows = db.list_tasks(include_done=bool(a.get("include_done", False)))
            return {"ok": True, "tasks": [dict(r) for r in rows[:40]]}
        if name == "search_memories":
            q = str(a.get("query") or "").strip().lower()
            mems = [dict(m) for m in db.list_memories()]
            if q:
                mems = [m for m in mems if q in str(m.get("content", "")).lower()]
            return {"ok": True, "memories": mems[:20]}
        if name == "calendar_events":
            import calendar_view
            day = str(a.get("date") or dt.date.today().isoformat())
            fn = getattr(calendar_view, "events_for_date", None) or getattr(calendar_view, "day_events", None)
            if fn:
                return {"ok": True, "date": day, "events": fn(day)}
            return {"ok": True, "date": day, "events": calendar_view.free_slots(day)}
        if name == "calendar_free_slots":
            import calendar_view
            day = str(a.get("date") or dt.date.today().isoformat())
            return {"ok": True, "date": day, "slots": calendar_view.free_slots(day)}
        if name == "gmail_search":
            import gmail_view
            return {
                "ok": True,
                "messages": gmail_view.list_messages(
                    unread_only=bool(a.get("unread_only", False)),
                    query=str(a.get("query") or ""),
                    limit=15,
                ),
            }
        if name == "drive_search":
            import gdrive_view
            if not gdrive_view.ready():
                return {"ok": False, "error": "Google Drive is not connected"}
            return {"ok": True, "files": gdrive_view.search(str(a.get("query") or ""), limit=15)}
        if name == "contacts_search":
            import contacts_inbox
            return {"ok": True, "contacts": contacts_inbox.search_contacts(str(a.get("query") or ""), limit=20)}
        if name == "daily_brief":
            import daily_os
            return {"ok": True, "brief": daily_os.morning_brief()}
    except Exception as e:
        log.warning("agent_loop tool %s failed: %s", name, e)
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unhandled tool"}


def _extract_tool_calls(msg: dict) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                parsed = {}
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        if name:
            out.append((name, parsed))
    return out


def run(
    cfg: dict,
    query: str,
    *,
    max_steps: int = DEFAULT_MAX_STEPS,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
    tools: list[dict] | None = None,
    tool_runner=None,
    on_step=None,
) -> dict:
    """Run a bounded read-only ReAct loop and return {reply, steps, truncated, reason, elapsed_ms}."""
    q = str(query or "").strip()
    if not q:
        return {
            "reply": "調査したい内容を `/deep <質問>` の形で教えてください。",
            "steps": [],
            "truncated": False,
            "reason": "empty",
            "elapsed_ms": 0,
        }

    started = time.monotonic()
    deadline = started + max(0.05, float(total_timeout))
    limit = max(1, int(max_steps))
    specs = tools if tools is not None else TOOL_SPECS
    runner = tool_runner if tool_runner is not None else run_readonly_tool

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": q},
    ]
    steps: list[dict] = []

    for step_idx in range(1, limit + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "reply": _fallback_reply(steps, "timeout"),
                "steps": steps,
                "truncated": True,
                "reason": "timeout",
                "elapsed_ms": elapsed_ms,
            }

        msg = llm.chat_tools(cfg, messages, specs, timeout=max(1.0, remaining), tier="deep")
        calls = _extract_tool_calls(msg if isinstance(msg, dict) else {})
        content = str((msg or {}).get("content") or "").strip()

        if not calls:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "reply": content or _fallback_reply(steps, "empty_reply"),
                "steps": steps,
                "truncated": False,
                "reason": "completed",
                "elapsed_ms": elapsed_ms,
            }

        messages.append({"role": "assistant", "content": content, "tool_calls": msg.get("tool_calls")})
        for name, args in calls:
            if name not in READ_ONLY_TOOLS:
                result = {"ok": False, "error": f"tool '{name}' is blocked (read-only mode)"}
            else:
                result = runner(name, args)
            rec = {"step": step_idx, "tool": name, "args": args, "ok": bool(result.get("ok", True))}
            steps.append(rec)
            if on_step:
                try:
                    on_step(rec)
                except Exception:
                    pass
            messages.append({
                "role": "tool",
                "name": name,
                "content": json.dumps(result, ensure_ascii=False)[:4000],
            })

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "reply": _fallback_reply(steps, "max_steps"),
        "steps": steps,
        "truncated": True,
        "reason": "max_steps",
        "elapsed_ms": elapsed_ms,
    }


def _fallback_reply(steps: list[dict], reason: str) -> str:
    used = ", ".join(s["tool"] for s in steps) if steps else "なし"
    if reason == "timeout":
        return f"調査の制限時間に達したため途中で終了しました（参照ツール: {used}）。条件を絞って再度お試しください。"
    if reason == "max_steps":
        return f"調査ステップ上限（{len(steps)}回）に達したため途中で終了しました（参照ツール: {used}）。条件を絞って再度お試しください。"
    return "調査結果を取得できませんでした。"
