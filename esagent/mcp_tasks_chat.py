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
_WRITE_RE = re.compile(r"(?:追加|登録|作成|削除|変更|完了に|再開)して|消して|戻して|戻す|直して|修正|実装|作って"
                       r"|つないで|設定して|再起動|開始して|始めて")
_DOING_RE = re.compile(r"進行中|着手(?:中|済み)|やってる|作業中|取りかかって|取り掛かって")
_DONE_RE = re.compile(r"(?<!未)完了(?!に)|終わった|done", re.I)
_OPEN_RE = re.compile(r"未完了|残り|残って|終わってない")
# Where the task came from, said outright (not just the letters MCP, which a project name may share).
_SOURCE_RE = re.compile(r"登録|経由|から入|Es\s*の\s*(?:MCP|ＭＣＰ)|エスの\s*(?:MCP|ＭＣＰ)", re.I)
# An answer that picks the source: 「Es の MCP に登録された方」「登録元の方」, not 「ユーザー登録の方法は？」.
_ANSWER_SOURCE_RE = re.compile(r"(?:MCP|ＭＣＰ|Es|エス)[^。？?]*(?:登録|経由)|登録(?:された|元|したもの)|経由(?:の|で)", re.I)
_NEW_QUESTION_RE = re.compile(r"[？?]|何|なに|誰|だれ|どう|いつ|どこ|方法|教えて|ある[？?]?$")
_POLITE = r"(?:の方|のほう)?(?:で)?(?:お願い(?:します|いたします)?|いいです|いいよ|頼む)?[。！!]?$"
_PICK_SOURCE_RE = re.compile(r"^(?:前者|最初|1つ目|一つ目|1番|MCP|ＭＣＰ)" + _POLITE, re.I)
_PICK_PROJECT_RE = re.compile(r"^(?:後者|2つ目|二つ目|2番|プロジェクト)" + _POLITE)
_NOT_TASKS_RE = re.compile(r"分|秒|時間|タイマー|ポモドーロ|休憩")  # 「残り何分？」 is the timer's
_CONTINUE_RE = re.compile(r"^(?:じゃあ|では|なら|で)?[、,\s]*(?:それの|その中の|そのうち)?(?:進行中|着手中|完了|終わった|未完了|全部|残り)")
PENDING = "pending_mcp_tasks"  # the question asked back, as JSON (SCRATCH: conversation_jobs; cleared by /clear)
LIMIT = 20
_LABELS = {"todo": "未着手", "doing": "進行中", "delegated": "AI に引き継ぎ中", "done": "完了"}
_STATUSES = {"doing": ("doing",), "open": ("todo", "doing", "delegated"), "done": ("done",)}
_WHAT = {"doing": "進行中の", "open": "未完了の", "done": "完了した"}
_SOURCE_HEAD = "MCP で登録された"


def _state(text, default="open"):
    if _DONE_RE.search(text):
        return "done"
    if _DOING_RE.search(text):  # 「進行中のを全部」 is still the ones in progress
        return "doing"
    if _OPEN_RE.search(text):
        return "open"
    return default


def _said_state(text):
    return bool(_DONE_RE.search(text) or _DOING_RE.search(text) or _OPEN_RE.search(text))


def _line(t):
    extra = [_LABELS.get(t["status"], t["status"])]
    if t.get("due"):
        extra.append(f"〆 {t['due']}")
    if t.get("source_ai"):
        extra.append(f"登録: {t['source_ai']}")
    if t.get("project"):
        extra.append(t["project"])
    return f"・#{t['id']} {t['title']}（{' / '.join(extra)}）"


def _listed(tasks, total, head):
    more = f"\nほかに {total - len(tasks)} 件あるよ。" if total > len(tasks) else ""
    return head + "\n".join(_line(t) for t in tasks) + more


def listing(state):
    """The MCP-registered tasks in `state` ('doing', 'open' or 'done') as a reply."""
    try:
        picked, total = db.mcp_tasks_page(_STATUSES[state], LIMIT)
        if not picked and state == "doing":
            # 「進行中」 often means "not finished yet": say so and show those instead of a bare zero.
            open_, n = db.mcp_tasks_page(_STATUSES["open"], LIMIT)
            if open_:
                return _listed(open_, n, f"{_SOURCE_HEAD}タスクで、進行中（着手済み）のものはないよ。未完了のものは {n} 件:\n")
    except Exception as e:  # a real failure is said as one, never as "I cannot see it" (#400)
        return f"{_SOURCE_HEAD}タスクを読み出せなかったよ（{type(e).__name__}: {e}）。"
    if not picked:
        return f"{_SOURCE_HEAD}{_WHAT[state]}タスクはないよ。"
    return _listed(picked, total, f"{_SOURCE_HEAD}{_WHAT[state]}タスクは {total} 件:\n")


def _project_listing(name, state):
    tasks = [t for t in db.list_tasks(include_done=state == "done", project=name, children=True)
             if t["status"] in _STATUSES[state]]
    if not tasks:
        return f"「{name}」プロジェクトの{_WHAT[state]}タスクはないよ。"
    lines = [f"・#{t['id']} {t['title']}（{_LABELS.get(t['status'], t['status'])}）" for t in tasks[:LIMIT]]
    more = f"\nほかに {len(tasks) - LIMIT} 件あるよ。" if len(tasks) > LIMIT else ""
    return f"「{name}」プロジェクトの{_WHAT[state]}タスクは {len(tasks)} 件:\n" + "\n".join(lines) + more


def _mcp_projects():
    return [p["name"] for p in db.list_projects() if _MCP_RE.search(p["name"] or "")]


def _names_project(text, name):
    """The project is named by more than the letters MCP it shares with the source (「MCP連携」 vs 「MCP」)."""
    rest = _MCP_RE.sub("", name).strip()
    return bool(rest) and name in text


_STATE_WORDS_RE = re.compile(r"進行中|着手中|着手済み|未完了|完了した|完了|終わった|残り|全部|すべて|のもの|もの|タスク|やること")
_PICK_TAIL_RE = re.compile(r"^[\s、,]*(?:Es|エス)?\s*(?:の|に)?\s*(?:MCP|ＭＣＰ)?\s*(?:に|で|から)?(?:された|されてる|した|元)?(?:の)?(?:方|ほう)?(?:で|です|だよ|かな)?"
                           r"(?:お願い(?:します|いたします)?|いいです|いいよ|頼む)?[。！!\s]*$", re.I)


def _only_pick(rest):
    """What is left after the picked name is only 「の方」「でお願いします」 and state words."""
    return bool(_PICK_TAIL_RE.match(_STATE_WORDS_RE.sub("", rest)))


def _answer_pending(text):
    """The answer to 「MCP で登録された方？ それとも〇〇プロジェクト？」, or None: anything else ends the question."""
    raw = db.get_setting(PENDING) or ""
    if not raw:
        return None
    db.set_setting(PENDING, "")
    try:
        asked = json.loads(raw)
    except ValueError:
        return None
    if _WRITE_RE.search(text) or len(text) > 30:
        return None
    if _NEW_QUESTION_RE.search(text):
        return None  # 「登録されたユーザーは何人？」「MCP連携のユーザーは何人？」 asks something else; an answer picks, it does not ask
    state = _state(text) if _said_state(text) else asked["state"]
    # A named project first (「MCP登録テストの方」 says 登録 too), the longest name that fits.
    named = sorted((p for p in asked["projects"] if _names_project(text, p)), key=len, reverse=True)
    if named:
        # Only a pick: 「MCP連携の方」「MCP連携の完了したの」, not 「MCP連携の説明をして」.
        return _project_listing(named[0], state) if _only_pick(text.replace(named[0], "", 1)) else None
    found = _ANSWER_SOURCE_RE.search(text)
    if (found and _only_pick(text[:found.start()] + text[found.end():])) or _PICK_SOURCE_RE.search(text):
        return listing(state)
    picks_project = _PICK_PROJECT_RE.search(text) or ("プロジェクト" in text and _only_pick(text.replace("プロジェクト", "", 1)))
    if picks_project and len(asked["projects"]) == 1:  # 「プロジェクトの方」, not 「プロジェクトの方針を説明して」
        return _project_listing(asked["projects"][0], state)
    return None  # talk moved on


def _last_target(history):
    """What the last reply was a listing of: ("source", None), ("project", name), or None."""
    for m in reversed(history[-4:]):
        if m["role"] != "assistant":
            continue
        content = m["content"] or ""
        if content.startswith(_SOURCE_HEAD):
            return ("source", None)
        found = re.match(r"「(.+?)」プロジェクトの", content)
        if found and _MCP_RE.search(found.group(1)):
            return ("project", found.group(1))
        return None
    return None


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
        explicit = _SOURCE_RE.search(text)
        try:
            projects = _mcp_projects()
        except Exception as e:  # said as a failure, like listing()
            return f"{_SOURCE_HEAD}タスクを読み出せなかったよ（{type(e).__name__}: {e}）。"
        if not explicit and any(_names_project(text, p) for p in projects):
            return None  # 「MCP連携プロジェクトのタスクは？」: a project question, answered as before
        if projects and not explicit:
            db.set_setting(PENDING, json.dumps({"state": state, "projects": projects}, ensure_ascii=False))
            names = "」「".join(projects)
            return (f"Es の MCP で登録されたタスクのこと？ それとも「{names}」プロジェクトのタスク？"
                    "どちらか教えてくれたら、その条件で一覧にするよ。")
        return listing(state)
    # 「じゃあ完了したのは？」 right after a listing keeps what it was about.
    if len(text) <= 30 and _CONTINUE_RE.search(text) and _ASK_RE.search(text) and not _NOT_TASKS_RE.search(text):
        target = _last_target(history)
        if target and target[0] == "source":
            return listing(_state(text))
        if target:
            return _project_listing(target[1], _state(text))
    return None
