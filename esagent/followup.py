"""A short answer first, one fuller note afterwards, for advice that asked for depth (#90).

Only for 「進め方の相談」 (advise) when the user asked for depth (「詳しく」「じっくり考えて」「あとで補足して」…)
or wrote a long question (LONG_CHARS or more), and only once. Small talk gets none.

The note does not ask the model to think the first answer over again: without new information that
does not help and can make it worse (Huang et al., ICLR 2024). It gives the model what the first
answer did not read — the recommended task's stored memo, due date, project note and the tasks
finished lately — as the new material (Self-Refine / Reflexion work when there is outside signal).

The note never changes a task. It goes through the same checks as the first step (no operation
claims, no names that are not in the material); it is dropped, and the first answer stays as it
was, when it fails them, takes longer than TIMEOUT seconds, or a new message or a cleared chat
came meanwhile. Only its first sentence is read aloud.
"""
import contextvars
import logging
import re
import threading
import time

import conversation_jobs as jobs
import conversation_state
import db
import llm
import projects

log = logging.getLogger("esagent.followup")

LONG_CHARS = 80
TIMEOUT = 60
DEPTH_RE = re.compile(r"詳しく|くわしく|詳細|じっくり|しっかり考え|深く考え|よく考え|あとで補足|後で補足|補足して|掘り下げ")
_SENTENCE_RE = re.compile(r"^.*?[。！!？?](?=\s|$|[^」』）)])", re.S)


def wanted(text, intent):
    return intent == "advise" and bool(DEPTH_RE.search(text or "") or len((text or "").strip()) >= LONG_CHARS)


def _last_user_id():
    with db.connect() as con:
        row = con.execute("SELECT MAX(id) FROM messages WHERE role = 'user'").fetchone()
    return row[0] if row else None


def material(task):
    """What the first answer did not read, from the saved values only."""
    lines = [f"タスク: 「{task['title']}」", f"プロジェクト: {task['project'] or '未分類'}",
             f"締切: {task['due'] or 'なし'}", f"メモ: {task['notes'].strip()[-600:] or '(なし)'}"]
    about = projects.context_lines([task["project"]]) if task.get("project") else ""
    if about:
        lines.append(f"プロジェクトの説明: {about[2:]}")
    done = [t["title"] for t in db.recently_done(3)]
    if done:
        lines.append("最近終えたタスク: " + "、".join(f"「{t}」" for t in done))
    return "\n".join(lines)


def compose(cfg, text, first, task):
    """The note, or None when it does not pass the checks."""
    import brain  # brain imports this module
    info = material(task)
    system = f"""You add ONE short follow-up to an earlier answer, in friendly Japanese (2-4 short lines).
Use only the saved information below as new material: point out something in the memo, the due date,
the project note or the recently finished tasks that helps with the recommended task.
Do not repeat the earlier answer. Do not say that you added, changed, completed or recorded anything.
Do not mention tasks, companies or tools that are not in the saved information or the question.
If the saved information adds nothing useful, reply exactly: なし

Earlier answer:
{first}

Saved information:
{info}"""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
    note = llm.chat(cfg, messages, options={"temperature": 0.3, "num_predict": 200}, timeout=TIMEOUT).strip()
    if not note or note.strip("。 ") == "なし":
        return None
    source = f"{text} {first} {info}".lower()
    errors = [e for e in brain._step_errors("最初の20分で" + note, source) if "最初の20分で" not in e]
    quoted = re.findall(r"「([^「」]{1,80})」", note)  # only names the model was given
    if errors or any(q.lower() not in source for q in quoted):
        log.info("followup dropped: %s", "; ".join(errors) or "unknown name")
        return None
    return note


def start(cfg, text, first, task_id, after_id):
    """Write the note in the background. after_id: the last user message it belongs to."""
    deadline = time.monotonic() + TIMEOUT

    def run():
        try:
            task = db.get_task(task_id)
            if not task:
                return
            note = compose(cfg, text, first, task)
            if note is None or time.monotonic() > deadline:
                return
            # The conversation lock is held while a message is taken in or answered, so the check and the
            # write cannot be split by a new message.
            if not conversation_state.lock.acquire(timeout=max(0.1, deadline - time.monotonic())):
                return
            try:
                if _last_user_id() != after_id:
                    return  # a new message, or the chat was cleared: the note is no longer wanted
                db.add_message("assistant", f"（さっきの「{text[:24]}」への補足）\n{note}")
            finally:
                conversation_state.lock.release()
            m = _SENTENCE_RE.match(note)
            import voice
            voice.say(cfg, (m.group(0) if m else note)[:120], key=f"followup:{after_id}")
        except (llm.LLMError, jobs.Stopped) as e:  # the request was corrected or cancelled meanwhile
            log.info("followup skipped: %s", e.__class__.__name__)
        except Exception:
            log.exception("followup failed")
    ctx = contextvars.copy_context()  # the request's job: a cancel stops the note and its reading too
    t = threading.Thread(target=ctx.run, args=(run,), name="followup", daemon=True)
    t.start()
    return t
