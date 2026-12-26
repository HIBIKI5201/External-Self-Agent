"""「MCP に登録された進行中のタスクは？」: answered from the DB by code (#400).

Tasks that other AIs (Claude Code and others) register through Es's MCP server carry
source='mcp' (db.list_mcp_tasks). The model only saw the task list without that column, so it
answered another project's count, and then said it could not read the list at all. This flow
filters by where a task came from and by its state, and lists them; a project whose name also
says MCP makes the question ambiguous, so it asks first and carries the condition to the answer.
"""
import json
import re

import db

_MCP_RE = re.compile(r"MCP|ＭＣＰ|エムシーピー", re.I)
_ASK_RE = re.compile(r"タスク|やること|もの|の[？?]?$|一覧|リスト|件|何|なに|どれ|ある|教えて|見せて|出して|知りたい|[？?]")
# A request to change something (or to work on the MCP server itself) is not this question.
_WRITE_RE = re.compile(r"(?:追加|登録|作成|削除|変更|完了に)して|消して|直して|修正|実装|作って|つないで|設定して|再起動")
_DOING_RE = re.compile(r"進行中|着手(?:中|済み)|やってる|作業中|取りかかって|取り掛かって")
_DONE_RE = re.compile(r"(?<!未)完了(?!に)|終わった|done", re.I)
_ALL_RE = re.compile(r"全部|すべて|全て|未完了|残り|残って")
_PICK_MCP_RE = re.compile(r"MCP|ＭＣＰ|登録|Es|エス|経由|から入|AI|Claude|クロード|前者|最初|1つ目|一つ目|1番", re.I)
_PICK_PROJECT_RE = re.compile(r"プロジェクト|後者|2つ目|二つ目|2番")
_CONTINUE_RE = re.compile(r"^(?:じゃあ|では|なら|で)?[、,\s]*(?:それの|その中の|そのうち)?(?:進行中|着手中|完了|終わった|未完了|全部|残り)")
PENDING = "pending_mcp_tasks"  # the question asked back, as JSON (SCRATCH: conversation_jobs)
LIMIT = 20
_LABELS = {"todo": "未着手", "doing": "進行中", "delegated": "AI に引き継ぎ中", "done": "完了"}


def _state(text):
    if _DONE_RE.search(text):
        return "done"
    if _DOING_RE.search(text) and not _ALL_RE.search(text):
        return "doing"
    return "open"


def _line(t):
    extra = [_LABELS.get(t["status"], t["status"])]
    if t.get("due"):
        extra.append(f"〆 {t['due']}")
    if t.get("source_ai"):
        extra.append(f"登録: {t['source_ai']}")
    if t.get("project"):
        extra.append(t["project"])
    return f"・#{t['id']} {t['title']}（{' / '.join(extra)}）"


def listing(state):
    """The MCP-registered tasks in `state` ('doing', 'open' or 'done') as a reply."""
    try:
        tasks = db.list_mcp_tasks(include_done=state == "done", limit=100)
    except Exception as e:  # a real failure is said as one, never as "I cannot see it" (#400)
        return f"MCP で登録されたタスクを読み出せなかったよ（{type(e).__name__}: {e}）。"
    open_ = [t for t in tasks if t["status"] != "done"]
    if state == "done":
        picked, what = [t for t in tasks if t["status"] == "done"], "完了した"
    elif state == "doing":
        picked, what = [t for t in open_ if t["status"] == "doing"], "進行中の"
    else:
        picked, what = open_, "未完了の"
    if not picked:
        if state == "doing" and open_:
            # 「進行中」 often means "not finished yet": say so and show those instead of a bare zero.
            lines = [_line(t) for t in open_[:LIMIT]]
            more = f"\nほかに {len(open_) - LIMIT} 件あるよ。" if len(open_) > LIMIT else ""
            return (f"MCP で登録されたタスクで、進行中（着手済み）のものはないよ。"
                    f"未完了のものは {len(open_)} 件:\n" + "\n".join(lines) + more)
        return f"MCP で登録された{what}タスクはないよ。"
    lines = [_line(t) for t in picked[:LIMIT]]
    more = f"\nほかに {len(picked) - LIMIT} 件あるよ。" if len(picked) > LIMIT else ""
    return f"MCP で登録された{what}タスクは {len(picked)} 件:\n" + "\n".join(lines) + more


def _project_listing(name, state):
    tasks = db.list_tasks(include_done=state == "done", project=name, children=True)
    if state == "done":
        tasks = [t for t in tasks if t["status"] == "done"]
    elif state == "doing":
        tasks = [t for t in tasks if t["status"] == "doing"] or tasks
    if not tasks:
        return f"「{name}」プロジェクトに該当するタスクはないよ。"
    lines = [f"・#{t['id']} {t['title']}（{_LABELS.get(t['status'], t['status'])}）" for t in tasks[:LIMIT]]
    return f"「{name}」プロジェクトのタスクは {len(tasks)} 件:\n" + "\n".join(lines)


def _mcp_projects():
    return [p["name"] for p in db.list_projects() if _MCP_RE.search(p["name"] or "")]


def _last_user_asked_mcp(history):
    users = [m for m in history if m["role"] == "user"]
    return bool(users) and bool(_MCP_RE.search(users[-1]["content"] or ""))


def _answer_pending(text):
    raw = db.get_setting(PENDING) or ""
    if not raw:
        return None
    db.set_setting(PENDING, "")
    try:
        asked = json.loads(raw)
    except ValueError:
        return None
    state = _state(text) if (_DONE_RE.search(text) or _DOING_RE.search(text) or _ALL_RE.search(text)) else asked["state"]
    named = [p for p in asked["projects"] if p in text]
    if named or (_PICK_PROJECT_RE.search(text) and len(asked["projects"]) == 1):
        return _project_listing((named or asked["projects"])[0], state)
    if _PICK_MCP_RE.search(text):
        return listing(state)
    return None  # talk moved on


def answer(text, history):
    """A reply for a question about MCP-registered tasks, or None."""
    text = (text or "").strip()
    pending = _answer_pending(text)
    if pending:
        return pending
    if _WRITE_RE.search(text):
        return None
    if _MCP_RE.search(text):
        if not _ASK_RE.search(text):
            return None
        state = _state(text)
        explicit = re.search(r"登録|経由|Es\s*の|エスの|から入", text)
        projects = _mcp_projects()
        if not explicit and any(p in text for p in projects):
            return None  # 「MCP連携プロジェクトのタスクは？」: a project question, answered as before
        if projects and not explicit:
            db.set_setting(PENDING, json.dumps({"state": state, "projects": projects}, ensure_ascii=False))
            names = "」「".join(projects)
            return (f"Es の MCP で登録されたタスクのこと？ それとも「{names}」プロジェクトのタスク？"
                    "どちらか教えてくれたら、その条件で一覧にするよ。")
        return listing(state)
    # 「じゃあ完了したのは？」 right after an MCP question keeps the MCP condition.
    if len(text) <= 30 and _CONTINUE_RE.search(text) and _ASK_RE.search(text) and _last_user_asked_mcp(history):
        return listing(_state(text))
    return None
