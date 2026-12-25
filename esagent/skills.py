"""Skills: what "/name" runs, defined as files like Claude's skills.

Each skill is <folder>/<name>/SKILL.md with a small frontmatter. The built-in skills are skills/
(tracked by git, updated with the app); the user's own skills go in data/skills/ (not tracked, so
`git pull` never touches them) and replace a built-in skill of the same name (#240):

    ---
    name: morning
    description: 朝の作戦会議。今日やる3つを決める
    argument-hint: (optional) what to type after the name
    action: tasks        # optional: run a fixed built-in action instead of the model
    save-args: memory    # optional: first save what was typed after the name as a memory
    tools: list_tasks, add_task   # optional: the tools the steps may use (see below)
    max-adds: 6          # optional: add_task runs at most this many times in one call (#254)
    split-goal: yes      # optional: the arguments are "goal [deadline]": no task named as the whole
                         # goal, and no due date after the deadline (#254)
    ---
    Steps written in plain language...

Skills without `action:` are procedures: Qwen3 follows the steps and reads or
changes tasks through the tools below. Files are read on every call, so editing
or adding a skill takes effect immediately.

What a procedure may change is decided here, not by the model or the steps (#94): only the
tools in `tools:` are offered and run (without it: reading, plus offering a focus timer), every
write goes through the same write_guard as the chat (「実行しないで」 or 「締切は変えないで」 in
the arguments), and an existing task is changed only when the arguments name it.
"""
import datetime as dt
import json
import logging
import os
import re
import unicodedata

import actions
import brain
import conversation_state
import dates
import db
import conversation_jobs as jobs
import llm
import projects
import choices
import task_context
import task_targets
import write_guard

SKILLS_DIR = os.path.join(db.ROOT, "skills")
log = logging.getLogger("esagent.skills")
MAX_STEPS = 8


# ---- loading ------------------------------------------------------------------

def _parse(path):
    text = open(path, encoding="utf-8").read()
    meta, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep:
                meta[key.strip()] = value.strip()
        body = m.group(2)
    meta.setdefault("name", os.path.basename(os.path.dirname(path)))
    meta["body"] = body.strip()
    return meta


def _load_dir(folder):
    """{name: skill} of one folder. A skill is known by its `name:`; a folder whose name differs, or a
    second folder with the same `name:`, is reported in the log (the first one in name order is kept)."""
    found = {}
    if not os.path.isdir(folder):
        return found
    for entry in sorted(os.listdir(folder)):
        path = os.path.join(folder, entry, "SKILL.md")
        if not os.path.isfile(path):
            continue
        try:
            skill = _parse(path)
        except (OSError, UnicodeDecodeError):
            log.warning("skill not readable: %s", path)
            continue
        key = skill["name"].lower()
        if key != entry.lower():
            log.warning("skill %s: folder %s has name: %s", path, entry, skill["name"])
        if key in found:
            log.warning("skill %s: name %s is already used by %s; ignored", path, skill["name"], found[key]["path"])
            continue
        skill["path"] = path
        found[key] = skill
    return found


def user_dir():
    """data/skills/, read from db.DATA_DIR on each call so a test's sandbox has its own."""
    return os.path.join(db.DATA_DIR, "skills")


def load():
    """Built-in skills, then the user's own; the user's replace a built-in one of the same name."""
    found = _load_dir(SKILLS_DIR)
    found.update(_load_dir(user_dir()))
    return found


def catalog():
    """For the input box's autocomplete."""
    return [{"name": "/" + s["name"], "args": s.get("argument-hint", ""), "desc": s.get("description", ""),
             "kind": "action" if s.get("action") else "procedure"} for s in load().values()]


def help_text():
    skills = load().values()
    procs = [s for s in skills if not s.get("action")]
    fixed = [s for s in skills if s.get("action")]
    line = lambda s: f"/{s['name']} {s.get('argument-hint', '')}".rstrip() + f" — {s.get('description', '')}"
    out = []
    if procs:
        out += ["Es が手順どおりに動くスキル:"] + [line(s) for s in procs] + [""]
    if fixed:
        out += ["すぐ動くスキル:"] + [line(s) for s in fixed] + [""]
    out.append(f"自分のスキルは {user_dir()} に <名前>/SKILL.md を置くと /名前 で呼べます"
               f"（{SKILLS_DIR} の組み込みと同じ名前なら、自分のものが使われます）。")
    return "\n".join(out)


# ---- tools for procedure skills ---------------------------------------------------

def _fn(name, desc, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


TOOLS = [
    _fn("list_tasks", "未完了タスクの一覧（番号・プロジェクト・締切・状態・メモの最後）",
        {"project": {"type": "string", "description": "絞り込むプロジェクト名（任意）"}}),
    _fn("recently_done", "最近完了したタスク", {"limit": {"type": "integer"}}),
    _fn("get_task", "タスク1件の詳細とメモ", {"task_id": {"type": "integer"}}, ["task_id"]),
    _fn("stale_tasks", "締切のない未完了タスクのうち、14 日以上動きがないもの（長い順に最大 3 件、日数つき）"),
    _fn("add_task", "タスクを追加する",
        {"title": {"type": "string"}, "project": {"type": "string"},
         "due": {"type": "string", "description": "YYYY-MM-DD。なければ空"},
         "notes": {"type": "string"}}, ["title"]),
    _fn("update_task", "タスクを変更する（変える項目だけ指定）",
        {"task_id": {"type": "integer"}, "title": {"type": "string"},
         "due": {"type": "string", "description": "YYYY-MM-DD、締切を消すなら none"},
         "notes_append": {"type": "string"}}, ["task_id"]),
    _fn("complete_task", "タスクを完了にする", {"task_id": {"type": "integer"}}, ["task_id"]),
    _fn("hand_to_claude", "タスクを Claude Code に引き継ぐ準備をする", {"task_id": {"type": "integer"}}, ["task_id"]),
    _fn("remember", "ユーザーについて覚えておく一文を保存する", {"text": {"type": "string"}}, ["text"]),
    _fn("start_focus", "画面の集中タイマーをそのタスクで始める（スキルの手順で指示されたときだけ）",
        {"task_id": {"type": "integer"}}, ["task_id"]),
    _fn("offer_focus", "そのタスクで集中タイマーを始めるか、ユーザーに提案する（「うん」で開始される）",
        {"task_id": {"type": "integer"}}, ["task_id"]),
]


TOOL_NAMES = {t["function"]["name"] for t in TOOLS}
READ_TOOLS = {"list_tasks", "recently_done", "get_task", "stale_tasks"}
DEFAULT_TOOLS = READ_TOOLS | {"offer_focus"}  # a skill without `tools:` only reads (#94)
# Tools that change something, and the write_guard field each argument touches.
WRITES = {"add_task": {}, "update_task": {"title": "title", "due": "due", "notes_append": "notes"},
          "complete_task": {}, "hand_to_claude": {}, "remember": {}, "start_focus": {}}
_EXISTING = {"update_task", "complete_task", "hand_to_claude", "start_focus"}  # act on a task that exists


def allowed_tools(skill):
    """The tools a skill's steps may use: its `tools:` line, or reading only."""
    raw = (skill.get("tools") or "").strip()
    if not raw:
        return set(DEFAULT_TOOLS)
    return {n for n in re.split(r"[,、\s]+", raw) if n in TOOL_NAMES}


def _count(value):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _yes(value):
    return str(value or "").strip().lower() in ("yes", "true", "1", "on")


def _norm(text):
    return re.sub(r"[\s　、。,.・!！?？「」『』()（）]+", "", unicodedata.normalize("NFKC", text or "")).lower()


_DEADLINE_RE = re.compile(r"\S*?\(=(\d{4}-\d{2}-\d{2})\)(?:まで(?:に)?)?|(\d{4}-\d{2}-\d{2})(?:まで(?:に)?)?")


_MONTH_END_RE = re.compile(r"(今月|来月|再来月|(\d{1,2})月)末(?:まで(?:に)?)?")


def _month_end(match, today):
    """The last day of the month in 「11月末」「来月末」 (a month already past means next year)."""
    word, number = match.group(1), match.group(2)
    if number:
        year, month = today.year, int(number)
        if not 1 <= month <= 12:
            return None
        if month < today.month:
            year += 1
    else:
        ahead = {"今月": 0, "来月": 1, "再来月": 2}[word]
        year, month = today.year + (today.month - 1 + ahead) // 12, (today.month - 1 + ahead) % 12 + 1
    first_next = dt.date(year + month // 12, month % 12 + 1, 1)
    return (first_next - dt.timedelta(days=1)).isoformat()


def _goal(args, today):
    """The goal and the last date written in "/plan goal [deadline]" (#254). 「11月末」「来月末」 are
    read as the month's last day; the goal is what is left after the dates."""
    tagged = brain.annotate_dates(args or "", today)
    dates = [a or b for a, b in _DEADLINE_RE.findall(tagged)]
    dates += [d for d in (_month_end(m, today) for m in _MONTH_END_RE.finditer(tagged)) if d]
    goal = _DEADLINE_RE.sub(" ", tagged)
    goal = _MONTH_END_RE.sub(" ", goal)
    return _norm(goal), max(dates) if dates else None


class _Run:
    """State of one procedure-skill run: what changed, for the chat and Es's reactions."""

    def __init__(self, cfg, allowed=None, args="", skill=None):
        self.cfg, self.events, self.handoffs, self.ui = cfg, [], [], {}
        skill = skill or {}
        self.max_adds = _count(skill.get("max-adds"))
        self.added = 0
        self.goal, self.deadline = _goal(args, dt.date.today()) if _yes(skill.get("split-goal")) else ("", None)
        self.seen = set()  # Qwen3 sometimes repeats the same call; answer repeats without re-running
        self.today = dt.date.today()
        self.error = None
        self.allowed = set(TOOL_NAMES if allowed is None else allowed)
        # Permission comes from what the user typed after /name, checked like any chat message.
        tasks = db.list_tasks(include_done=True)
        self.guard = write_guard.analyze(args, tasks)
        self.named = write_guard._named(args, tasks)  # tasks the arguments point at

    def _permission(self, name, args):
        """Why this call may not run, or None. The model's arguments never widen what is allowed."""
        if name not in self.allowed:
            return (f"このスキルでは {name} は使えません（使えるのは {', '.join(sorted(self.allowed))}）。"
                    "変更が必要なら、返事で提案だけしてください")
        if name not in WRITES:
            return None
        if self.guard.hold:
            return f"利用者が「{self.guard.hold}」と書いているので、変更は実行しません。案は返事で示してください"
        tid = args.get("task_id") if name in _EXISTING else None
        if name in _EXISTING and tid not in self.named:
            return "利用者が指定していないタスクは変更できません。対象を返事で確認してください"
        if name == "add_task" and not self.guard.allows(None, "add"):
            return "利用者が追加しないよう書いているので、追加しません"
        if name == "complete_task" and not self.guard.allows(tid, "complete"):
            return "利用者が完了にしないよう書いているので、完了にしません"
        kept = [f for k, f in WRITES[name].items() if args.get(k) and not self.guard.allows(tid, f)]
        if kept:
            return f"利用者が変えないよう書いている項目（{', '.join(kept)}）は変更しません"
        return None

    def _reject(self, reason):
        self.error = reason
        return reason

    def _due(self, value):
        if not value:
            return None, None
        if value.lower() in ("none", "なし"):
            return "", None
        due = actions._parse_date(value, self.today)
        if not due:
            return None, f"日付「{value}」が読めません。YYYY-MM-DD で指定してください。"
        if due < self.today.isoformat():
            return None, f"{due} は過去の日付です。今日以降にしてください。"
        return due, None

    def call(self, name, args):
        self.error = None
        spec = next((t['function']['parameters'] for t in TOOLS if t['function']['name'] == name), None)
        if spec is None:
            return self._reject(f'unknown tool {name}。定義されたツールから選んでください')
        if not isinstance(args, dict):
            return self._reject('引数はJSONオブジェクトにしてください')
        props = spec['properties']
        if any(k not in args for k in spec['required']) or any(k not in props for k in args):
            return self._reject('必須引数を指定し、未定義の引数を削除してください')
        for k, v in args.items():
            typ = props[k]['type']
            if (typ == 'integer' and (not isinstance(v, int) or isinstance(v, bool))) or (typ == 'string' and not isinstance(v, str)):
                return self._reject(f'{k} は {typ} 型で指定してください')
        denied = self._permission(name, args)
        if denied:
            return self._reject(denied)
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if key in self.seen:
            return "さっきと同じ呼び出しです。結果は上にあります。次の手順へ進むか、返事を書いてください。"
        try:
            with jobs.boundary():
                result = getattr(self, "t_" + name)(**args)
        except AttributeError:
            return self._reject(f"unknown tool {name}")
        except (TypeError, ValueError) as e:
            return self._reject(f"引数が正しくありません: {e}")
        if not self.error:
            self.seen.add(key)
        return result

    def t_list_tasks(self, project=""):
        tasks = db.list_tasks(project=project or None)
        return "\n".join(
            f"#{t['id']} [{t['project'] or '未分類'}] {t['title']}"
            + (f" 締切{t['due']}" if t["due"] else "") + (f" ({t['status']})" if t["status"] != "todo" else "")
            + (f" メモ:{t['notes'].splitlines()[-1][:60]}" if t["notes"].strip() else "")
            for t in tasks) or "(未完了タスクなし)"

    def t_recently_done(self, limit=10):
        # Code counts today's completions from done_at; the model only reads the line (#253).
        today = dt.date.today().isoformat()
        done = db.done_on(today)
        head = f"今日（{today}）完了したタスク: {len(done)} 件" + "".join(f"\n- #{t['id']} {t['title']}" for t in done)
        ids = {t["id"] for t in done}
        recent = [t for t in db.recently_done(int(limit)) if t["id"] not in ids]
        return head + ("\n最近の完了:\n" + "\n".join(
            f"#{t['id']} {t['title']} (完了 {(t['done_at'] or t['updated_at'])[:10]})" for t in recent) if recent else "")

    def t_stale_tasks(self):
        # Code picks the tasks and counts the days (#307); the model only mentions one.
        import daily_os
        stale = daily_os.stale_tasks()
        return "\n".join(f"#{t['id']} {t['title']}: {t['idle_days']} 日そのまま" for t in stale) \
            or "(14 日以上動きのないタスクはない)"

    def t_get_task(self, task_id):
        t = db.get_task(int(task_id))
        if t and t["read_only"]:
            t["source_file"] = db.source_file(t["id"])  # where it is completed (#184)
        return json.dumps(t, ensure_ascii=False) if t else self._reject("そのタスクはありません。一覧から番号を選んでください")

    def t_add_task(self, title, project="", due="", notes=""):
        due, err = self._due(due)
        if err:
            return self._reject(err)
        if not title.strip():
            return self._reject('タイトルが空です。具体的な内容を指定してください')
        # The goal itself, give or take a few characters (「〇〇をする」); 「〇〇の計画を立てる」 is a step.
        if self.goal and self.goal in _norm(title) and len(_norm(title)) - len(self.goal) <= 3:
            return self._reject("目標そのものは登録しません。目標を 1〜2 時間で終わる小さなタスクに分けてください")
        if self.deadline and due and due > self.deadline:
            return self._reject(f"締切 {due} は最終期限 {self.deadline} より後です。最終期限までに割り振ってください")
        dup = task_targets._duplicate_of(title)
        if dup:
            return f"#{dup['id']}「{dup['title']}」が既にあるので追加しませんでした"
        if self.max_adds is not None and self.added >= self.max_adds:
            # Not a mistake to retry: the run goes on to the reply with what was added (#254).
            self.events.append(f"⚠ 「{title}」は 1 回で追加できる {self.max_adds} 件を超えるため追加しませんでした")
            return f"1 回で追加できるのは {self.max_adds} 件までなので追加しませんでした。これ以上は追加せず、返事を書いてください"
        self.added += 1
        t = db.add_task(title, project=project or None, due=due, notes=notes)
        self.events.append(f"＋ #{t['id']} {t['title']}（{t['project'] or '未分類'}"
                           f"{' / ' + t['due'] if t['due'] else ''}）")
        return f"追加しました: #{t['id']}「{t['title']}」締切 {t['due'] or 'なし'}"

    def t_update_task(self, task_id, title="", due="", notes_append=""):
        if not db.get_task(int(task_id)):
            return self._reject("そのタスクはありません。一覧から番号を選んでください")
        new_due, err = self._due(due)
        if err:
            return self._reject(err)
        t = db.update_task(int(task_id), title=title or None, due=new_due, notes_append=notes_append or None)
        self.events.append(f"✎ #{t['id']} {t['title']} を更新しました" + (f"（締切 {t['due']}）" if new_due else ""))
        return f"更新しました: 「{t['title']}」締切 {t['due'] or 'なし'}"

    def t_complete_task(self, task_id):
        t = db.get_task(int(task_id))
        if not t:
            return self._reject("そのタスクはありません。一覧から番号を選んでください")
        if t["read_only"] and t["status"] != "done":
            path = db.source_file(t["id"])
            return self._reject("このタスクは読み取り専用です。完了にせず、元のファイル" + (f"（{path}）" if path else "")
                                + "で done にするよう利用者に伝えてください")
        db.update_task(t["id"], status="done")
        self.events.append(f"✔ #{t['id']} {t['title']} を完了にしました")
        return "完了にしました"

    def t_hand_to_claude(self, task_id):
        t = db.get_task(int(task_id))
        if not t:
            return self._reject("そのタスクはありません。一覧から番号を選んでください")
        h = brain.delegate(t["id"], self.cfg)
        self.handoffs.append(h)
        self.events.append(f"→ #{t['id']} {t['title']} を Claude Code 用に準備しました（handoff #{h['id']}）")
        return "準備しました。ユーザーは右の「Claude Codeで開く」から始められます"

    def t_remember(self, text):
        mid = db.add_memory(text)
        self.events.append(f"・ 覚えました（#{mid}）: {text}")
        return "保存しました"

    def t_offer_focus(self, task_id):
        if not db.get_task(int(task_id)):
            return self._reject("そのタスクはありません。一覧から番号を選んでください")
        db.set_setting("pending_focus", str(int(task_id)))
        return "提案を記録しました。返事の最後で、このタスクから集中タイマーを始めるか聞いてください"

    def t_start_focus(self, task_id):
        if not db.get_task(int(task_id)):
            return self._reject("そのタスクはありません。一覧から番号を選んでください")
        self.ui["focus"] = int(task_id)
        return "集中タイマーを開始します"


_TOOL_LABELS = {"stale_tasks": "止まっているタスクを確認中", "list_tasks": "タスクを確認中", "recently_done": "終わったことを確認中", "get_task": "タスクを読んでいる",
                "add_task": "タスクを追加中", "update_task": "タスクを更新中", "complete_task": "完了にしている",
                "hand_to_claude": "Claude Code への引き継ぎを準備中", "offer_focus": "提案を準備中", "remember": "覚えている", "start_focus": "タイマーを準備中"}


def _procedure(skill, args, cfg, message_id=None):
    today = dt.date.today()
    allowed = allowed_tools(skill)
    run = _Run(cfg, allowed, args, skill)
    tools = [t for t in TOOLS if t["function"]["name"] in allowed]
    memories = "\n".join(f"- {m['content']}" for m in db.list_memories()) or "(none)"
    system = f"""{brain.PERSONA}

You are now running the skill "/{skill['name']}" ({skill.get('description', '')}).
Follow its steps below exactly, in order. Use the tools to read and change tasks;
a change only happens through a tool call, so never say you changed something you did not.
When the steps are done, reply to the user in natural, friendly Japanese (at most 8 short lines).
In the reply, never show task ids, # numbers, [brackets] or memo text; just the task titles.

Today is {today.isoformat()} ({brain.WEEKDAYS[today.weekday()]}), now {dt.datetime.now():%H:%M}.
Calendar:
{dates._calendar(today)}

Things the user asked you to remember:
{memories}

What the projects are about:
{projects.context_lines() or "(no notes)"}

Arguments the user typed after /{skill['name']}: {args or "(none)"}

--- skill steps ---
{skill['body']}"""
    # Recent conversation, so "それを計画して" or "さっきの話" work inside a skill too.
    recent = brain.conversation(db.recent_messages(40, roles=("user", "assistant", "notice"), before=message_id),
                                cfg.get("history_tokens", 2000) // 2)
    messages = [{"role": "system", "content": system}, *recent,
                {"role": "user", "content": brain.annotate_dates(f"/{skill['name']} {args}".strip(), today)}]
    try:
        return _steps(cfg, messages, tools, run), run
    except llm.LLMError as e:
        e.run = run  # what already changed, so the caller does not run it all again (#95)
        raise


def _steps(cfg, messages, tools, run):
    """Let the model follow the steps through the tools; returns the reply."""
    reply = ""
    failures = 0
    for _ in range(MAX_STEPS):
        with llm.validation_attempt('procedure', failures):
            msg = llm.chat_tools(cfg, messages, tools, options={"temperature": 0.3})
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content", ""), "tool_calls": calls})
        if not calls:
            reply = msg.get("content", "")
            break
        rejected = []
        for c in calls:
            fn = c.get("function", {}) if isinstance(c, dict) else {}
            if not isinstance(fn, dict):
                fn = {}
            name = fn.get("name", "")
            a = fn.get("arguments") if fn.get("arguments") is not None else {}
            if isinstance(a, str):
                try:
                    a = json.loads(a)
                except json.JSONDecodeError:
                    a = {'invalid_json': True}
            conversation_state.set_detail(_TOOL_LABELS.get(name, name))
            result = run.call(name, a)
            if run.error:
                rejected.append(run.error)
                result = '検証で不合格。実行していません: ' + run.error + '。引数を直すか、対象不明なら利用者に確認してください。'
            messages.append({"role": "tool", "content": str(result), "tool_name": name})
        if rejected:
            failures += 1
            if failures > 2:
                reply = '一部の手順を実行できませんでした。' + ' / '.join(rejected)
                if run.events:
                    reply += '\n完了した操作は下の記録を確認してください。'
                break
            conversation_state.set_detail('確認して書き直し中')
    else:
        # Out of steps: write the reply from what has been gathered so far rather than failing.
        messages.append({"role": "user", "content": "ここまでの結果をもとに、ユーザーへの返事を書いてください。"})
        reply = llm.chat(cfg, [m for m in messages if m["role"] != "tool" or m.get("content")],
                         options={"temperature": 0.3, "num_predict": 400})
    return reply or "（終わりました）"


# ---- entry point ---------------------------------------------------------------

def run(text, cfg, message_id=None, queued_at=None):
    received = db.now()
    timing, result = {}, None
    try:
        with choices.lock:
            choices.invalidate()
            task_context.clear()
            result = _run(text, cfg, message_id, timing)
            choices.expose(result)
        return result
    finally:
        with jobs.detached():
            if timing.get("id"):
                db.set_message_timing(timing["id"], queued_at=db.normalize_datetime(queued_at),
                                      received_at=received, started_at=timing["started_at"],
                                      finished_at=db.now() if result is not None and not result.get("pending") else None)

def _run(text, cfg, message_id=None, timing=None):
    """Handle a "/name args" message. Returns the same shape as brain.chat().
    With message_id, run a stored skill call that was waiting for the model."""
    head, _, args = text.strip().partition(" ")
    name = head[1:].lower()
    skill = load().get(name)
    late = message_id is not None
    if message_id is None:
        message_id = db.add_message("user", text)
    else:
        db.set_message_status(message_id, None)
    timing.update(id=message_id, started_at=db.now())
    if not skill:
        reply = f"/{name} というスキルはありません。/help で一覧を出せます。"
        db.add_message("es", reply)
        return {"reply": reply, "events": [], "handoffs": [], "intent": "skill"}

    if skill.get("action"):
        if skill["action"] == "deep":
            import agent_loop
            with conversation_state.running("深い調査を実行中"):
                timing["started_at"] = db.now()
                try:
                    res = agent_loop.run(cfg, args.strip())
                    reply, handoffs = res["reply"], []
                except llm.LLMError:
                    db.set_message_status(message_id, "pending")
                    return {"reply": "", "events": [], "handoffs": [], "pending": True, "note": brain.PENDING_NOTE}
        elif skill["action"] == "usage":
            import llm_usage
            prov = args.strip() or None
            reply = llm_usage.describe(cfg, provider=prov)
            handoffs = []
        elif skill["action"] == "next":  # uses the model, so share the chat's lock and progress
            with conversation_state.running("次にやることを考え中"):
                timing["started_at"] = db.now()
                try:
                    reply, handoffs = actions.run_action(skill["action"], args, cfg)
                except llm.LLMError:
                    db.set_message_status(message_id, "pending")
                    return {"reply": "", "events": [], "handoffs": [], "pending": True, "note": brain.PENDING_NOTE}
        else:
            reply, handoffs = actions.run_action(skill["action"], args, cfg)
        if reply is None:
            return {"reply": "", "events": [], "handoffs": [], "cleared": True}
        db.add_message("es", reply)
        return {"reply": reply, "events": [], "handoffs": handoffs, "intent": "skill"}

    saved = []
    if skill.get("save-args") == "memory" and args.strip():
        memo = f"{dt.date.today().isoformat()}: {args.strip()}"
        saved.append(f"・ 覚えました（#{db.add_memory(memo)}）: {memo}")
    with conversation_state.running(f"/{skill['name']} を実行中"):
        timing["started_at"] = db.now()
        try:
            reply, r = _procedure(skill, args.strip(), cfg, message_id)
            r.events[:0] = saved
        except llm.LLMError as e:
            r = getattr(e, "run", None)
            done = saved + (r.events if r else [])
            if not brain.changed(done, r.handoffs if r else ()) and not (r and r.ui):
                db.set_message_status(message_id, "pending")  # nothing changed yet: safe to run later
                return {"reply": "", "events": [], "handoffs": [], "pending": True, "note": brain.PENDING_NOTE,
                        "error": str(e)}  # said as it is by a queued request (#190)
            # Part of the steps already changed tasks; running the skill again would repeat them (#95).
            note = brain.partial_note(e)
            db.add_message("assistant", note)
            db.add_message("notice", "\n".join(done))
            return {"reply": note, "events": done, "handoffs": r.handoffs if r else [],
                    "ui": r.ui if r else {}, "intent": "skill", "partial": True}
    reply = brain.clean_model_reply(reply, r.events)
    if "タイマー" in reply and not db.get_setting("pending_focus"):
        # The model often asks "集中タイマー始めよっか？" without calling offer_focus: register
        # the offer for the first task named in the reply so that "うん" really starts it.
        named = [t for t in db.list_tasks() if t["title"] in reply]
        if named:
            named.sort(key=lambda t: reply.index(t["title"]))
            db.set_setting("pending_focus", str(named[0]["id"]))
    reply = re.sub(r"#\d+\s*", "", reply)
    reply = re.sub(r"\[[^\]\n]{1,20}\]\s*", "", reply)
    if late:
        reply = f"（さっきの「{text[:24]}」への返事）\n" + reply
    db.add_message("assistant", reply)
    if r.events:
        db.add_message("notice", "\n".join(r.events))
    return {"reply": reply, "events": r.events, "handoffs": r.handoffs, "ui": r.ui, "intent": "skill"}
