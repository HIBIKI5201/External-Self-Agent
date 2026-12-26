"""Fixed actions that skills can run (a skill with `action: tasks` in its frontmatter).

They run in code, without the model, so they are instant and always do exactly
what they say.
"""
import datetime as dt
import re

import brain
import conversation_state
import db
import gsync
import linked_todos
import recurring
import task_targets

_DATE_TAG_RE = re.compile(r"\(=(\d{4}-\d{2}-\d{2})\)$")


def _parse_date(token, today):
    """A whole token that means a date (金曜, 来週の火曜, 10/20, 2026-10-20, 明日), else None."""
    if db.valid_date(token):
        return token
    tagged = brain.annotate_dates(token, today)
    m = _DATE_TAG_RE.search(tagged)
    if m and tagged == f"{token}(={m.group(1)})":
        return m.group(1)
    return None


ADD_USAGE = ("使い方: /add タイトル [日付] [#プロジェクト]（[ ] は省略できる）\n"
             "例: /add A社のES提出 金曜 #就活\n"
             "例: /add 牛乳を買う（プロジェクトなし＝未分類）")
NO_PROJECT = {"未分類", "なし", "無し"}


def _unknown_project_reply(project, title, due):
    """#22: an unknown #project stops /add before anything is saved."""
    names = [p["name"] for p in db.list_projects()]
    close = [n for n in names if n.lower() in title.lower() or project.lower() in n.lower() or n.lower() in project.lower()]
    lines = [f"プロジェクト「{project}」が見つからないので、まだ登録していないよ。",
             "# はプロジェクト名の前だけに付けてね。"]
    if close:
        # The #word was most likely meant as the title, the bare project name as the project.
        rest = " ".join([project] + [w for w in title.split() if w.lower() != close[0].lower()])
        example = " ".join(x for x in (rest, due or "", f"#{close[0]}") if x)
        lines.append(f"もしかして: /add {example}")
    lines.append("プロジェクト: " + "、".join(names[:20]))
    lines.append("プロジェクトなしで登録するなら #未分類 を付けるか、# を書かずに送ってね。")
    return "\n".join(lines)


def _split_args(args, today):
    """Pull a date and a #project out of free text; the rest is the title."""
    due, project, words = None, None, []
    for tok in args.split():
        if tok.startswith("#") and len(tok) > 1:
            project = tok[1:]
        elif due is None and _parse_date(tok, today):
            due = _parse_date(tok, today)
        else:
            words.append(tok)
    return " ".join(words), due, project


def _find_task(ref):
    """A task by number ("12", "#12") or by a unique name match."""
    ref = ref.strip().lstrip("#")
    if ref.isdigit():
        return db.get_task(int(ref)), []
    scored = sorted(((task_targets._similarity(ref, t["title"]), t) for t in db.list_tasks()),
                    key=lambda x: -x[0])
    if scored and scored[0][0] >= 0.5 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.15):
        return scored[0][1], []
    return None, [t for score, t in scored[:5] if score > 0.2]


def _not_found(ref, candidates):
    if candidates:
        return f"「{ref}」が1つに絞れませんでした。番号で指定してください:\n" + \
            "\n".join(f"#{t['id']} {t['title']}" for t in candidates)
    return f"「{ref}」に当たるタスクが見つかりませんでした。/tasks で番号を確認できます。"


def _task_list(project=None):
    tasks = db.list_tasks(project=project, children=True)
    if not tasks:
        return "未完了のタスクはありません。" if not project else f"「{project}」の未完了タスクはありません。"
    # Groups in the project tree's order, a child named with its parent (「就活 / ES」, #397).
    order = {p["id"]: (i, p["path"]) for i, p in enumerate(db.list_projects(include_stale=True, include_archived=True))}
    tasks.sort(key=lambda t: order.get(t["project_id"], (-1, ""))[0])
    groups = {}
    for t in tasks:
        groups.setdefault(order.get(t["project_id"], (0, t["project"]))[1] or "未分類", []).append(t)
    lines = []
    for name, ts in groups.items():
        lines.append(f"【{name}】")
        for t in ts[:15]:
            due = f" 〆{t['due'][5:]}" if t["due"] else ""
            mark = " (Claude)" if t["status"] == "delegated" else ""
            lines.append(f"  #{t['id']} {t['title']}{due}{mark}")
        if len(ts) > 15:
            lines.append(f"  …ほか {len(ts) - 15} 件")
    return "\n".join(lines)


PROJECT_USAGE = ("使い方:\n"
                 "/project — プロジェクトの一覧（子は親の下に字下げ）\n"
                 "/project new 名前 [#親] — プロジェクトを作る（例: /project new ポートフォリオ #就活）\n"
                 "/project parent 名前 #親 — 親を決める（#なし で外す）\n"
                 "/project rename 今の名前 => 新しい名前 — 名前を変える\n"
                 "/project archive 名前 ／ /project restore 名前 — 一覧から外す・戻す")


def _project_row(name):
    with db.connect() as con:
        row = db.find_project(con, name.strip().lstrip("#"))
    return dict(row) if row else None


def _project_action(args, cfg):
    """/project (#397): see and arrange the projects in code, without the model."""
    import projects
    verb, _, rest = args.partition(" ")
    rest = rest.strip()
    try:
        if not verb or verb in ("list", "一覧"):
            return projects.tree_text() + "\n\n" + PROJECT_USAGE.split("\n", 2)[2]
        if verb in ("all", "全部"):
            return projects.tree_text(include_archived=True)
        if verb in ("new", "作る", "add"):
            words = rest.split()
            parent = next((w[1:] for w in words if w.startswith("#") and len(w) > 1), None)
            name = " ".join(w for w in words if not (w.startswith("#") and len(w) > 1))
            if not name:
                return PROJECT_USAGE
            p = projects.create(name, parent=parent)
            return f"プロジェクト「{p['path']}」を作ったよ。"
        if verb in ("parent", "親"):
            words = rest.split()
            parent = next((w[1:] for w in words if w.startswith("#") and len(w) > 1), None)
            name = " ".join(w for w in words if not (w.startswith("#") and len(w) > 1))
            if not name or parent is None:
                return PROJECT_USAGE
            row = _project_row(name)
            if not row:
                return f"プロジェクト「{name}」が見つからないよ。"
            p = projects.update(row["id"], parent=parent, cfg=cfg)
            return f"「{p['name']}」を「{p['parent']}」の下に入れたよ。" if p["parent"] else f"「{p['name']}」の親を外したよ。"
        if verb in ("rename", "名前"):
            old, sep, new = rest.partition("=>")
            if not sep:
                old, _, new = rest.rpartition(" ")
            if not old.strip() or not new.strip():
                return PROJECT_USAGE
            row = _project_row(old)
            if not row:
                return f"プロジェクト「{old.strip()}」が見つからないよ。"
            p = projects.update(row["id"], name=new, cfg=cfg)
            return f"「{row['name']}」を「{p['name']}」に変えたよ。Google ToDo のリスト名も次の同期で変わるよ。"
        if verb in ("archive", "restore", "しまう", "戻す"):
            row = _project_row(rest) if rest else None
            if not row:
                return f"プロジェクト「{rest}」が見つからないよ。" if rest else PROJECT_USAGE
            archive = verb in ("archive", "しまう")
            p = projects.update(row["id"], archived=archive, cfg=cfg)
            return f"「{p['name']}」をアーカイブしたよ（タスクと Google のリストは残っていて、/project restore {p['name']} で戻せるよ）。" \
                if archive else f"「{p['name']}」を一覧に戻したよ。"
    except ValueError as e:
        return str(e)
    return PROJECT_USAGE


def run_action(action, args, cfg):
    """Run one fixed action. Returns (reply, handoffs); reply None means the chat was cleared."""
    name = "/" + action
    args = (args or "").strip()
    today = dt.date.today()
    handoffs = []

    if name == "/help":
        import skills
        reply = skills.help_text()
    elif name == "/tasks":
        reply = _task_list(args or None)
    elif name == "/project":
        reply = _project_action(args, cfg)
    elif name == "/summary":
        reply = brain._summary_reply(today)
    elif name == "/profile":
        import profile
        reply = profile.describe(args)
    elif name == "/usage":
        import claude_usage
        reply = claude_usage.describe()
    elif name == "/inbox":
        import contacts_inbox
        reply = contacts_inbox.run_inbox_skill(args)
    elif name == "/contacts":
        import contacts_inbox
        reply = contacts_inbox.run_contacts_skill(args)
    elif name == "/drive":
        import gdrive_view
        reply = gdrive_view.run_skill(args)
    elif name == "/mail":
        import gmail_view
        reply = gmail_view.run_skill(args)
    elif name == "/free":
        import calendar_view
        reply = calendar_view.run_free_skill(args, today=today)
    elif name == "/remind":
        import reminders
        reply = reminders.run_skill(args)
    elif name == "/brief":
        import daily_os
        reply = daily_os.run_skill(args, today=today)
    elif name == "/next":
        with conversation_state.running("次にやることを考え中"):
            reply = brain._advice_reply(cfg, "何からやればいい？", today, args)
    elif name == "/add":
        title, due, project = _split_args(args, today)
        if project in NO_PROJECT:
            project = None
        known = True
        if project:
            with db.connect() as con:
                known = db.find_project(con, project) is not None
        if not title:
            reply = ADD_USAGE
        elif not known:
            reply = _unknown_project_reply(project, title, due)
        else:
            t = db.add_task(title, project=project, due=due)
            proj = t["project"] or "未分類"
            reply = f"＋ #{t['id']} {t['title']}（{proj}{' / 〆' + t['due'] if t['due'] else ''}）"
    elif name == "/done":
        task, cands = _find_task(args) if args else (None, [])
        if not args:
            reply = "使い方: /done 番号 または /done タスク名"
        elif not task:
            reply = _not_found(args, cands)
        elif task["status"] == "done":  # nothing to change: do not claim it was done now (#200)
            reply = f"#{task['id']} {task['title']} はもう完了になってるよ。"
        elif task["read_only"]:
            reply = db.read_only_reply(task)
        else:
            db.update_task(task["id"], status="done")
            nxt = brain._next_suggestion(task["project_id"], task["id"])
            reply = f"✔ #{task['id']} {task['title']} を完了にしました。" + \
                (f"\n次は「{nxt['title']}」はどうですか？" if nxt else "")
    elif name == "/due":
        ref, _, when = args.rpartition(" ")
        task, cands = _find_task(ref) if ref else (None, [])
        if not ref or not when:
            reply = "使い方: /due 番号 日付（例: /due 12 金曜、/due 12 なし）"
        elif not task:
            reply = _not_found(ref, cands)
        elif when in ("なし", "消す", "-", "none"):
            db.update_task(task["id"], due="")
            reply = f"#{task['id']} {task['title']} の締切を外しました。"
        else:
            due = _parse_date(when, today)
            if not due:
                reply = f"「{when}」を日付として読めませんでした。金曜、来週の火曜、10/20 のように書いてください。"
            else:
                db.update_task(task["id"], due=due)
                reply = f"#{task['id']} {task['title']} の締切を {due} にしました。"
    elif name in ("/claude", "/codex", "/agy", "/gemini"):
        import ai_hub
        provider = ai_hub.normalize_provider(name[1:])
        pname = ai_hub.PROVIDERS[provider]["name"]
        if not args:
            reply = f"使い方: {name} 番号 または {name} 依頼文"
        else:
            task = db.get_task(int(args.lstrip("#"))) if args.lstrip("#").isdigit() else None
            if not task:
                title, due, project = _split_args(args, today)
                task = db.add_task(title[:60], project=project or "全般", due=due, notes=args)
            h = brain.delegate(task["id"], cfg, provider=provider)
            handoffs.append(h)
            reply = (f"→ #{task['id']} {task['title']} を {pname} に引き継ぐ準備ができたよ。\n"
                     f"右の「{pname}で開く」から始められるよ。")
    elif name == "/ai":
        import ai_hub
        if args:
            rec = ai_hub.recommend_provider(args)
            cmd = "/agy" if rec["provider"] == "antigravity" else "/" + rec["provider"]
            reply = (f"おすすめは **{rec['name']}** だよ（{rec['reason']}）。\n"
                     f"引き継ぐなら `{cmd} {args}` と送ってね。")
        else:
            lines = ["利用できる AI プロバイダ:"]
            for p in ai_hub.providers_status():
                mark = "OK" if p["installed"] else "未導入"
                cmd = "/agy" if p["id"] == "antigravity" else "/" + p["id"]
                lines.append(f"  - {p['name']} (`{cmd}`) [{mark}] — {p['summary']}")
            active = db.list_handoffs()
            if active:
                lines.append("\n進行中の AI 引き継ぎ:")
                for h in active[:10]:
                    pid = ai_hub.provider_of(h["id"])
                    pname = ai_hub.PROVIDERS.get(pid, {}).get("name", pid)
                    st = "開いた（結果待ち）" if h["status"] == "opened" else "未オープン"
                    lines.append(f"  - #{h['task_id']} {h['task_title']} → {pname}（{st}）")
            else:
                lines.append("\n進行中の AI 引き継ぎ: なし")
            reply = "\n".join(lines)
    elif name == "/repeat":
        ref, _, rule_text = args.partition(" ")
        task, cands = _find_task(ref) if ref else (None, [])
        if not ref or not rule_text.strip():
            reply = "使い方: /repeat 番号 毎週月曜9時（毎日5時、なし）"
        elif not task:
            reply = _not_found(ref, cands)
        elif rule_text.strip() in ("なし", "解除", "none"):
            recurring.set_rule(task["id"], None)
            reply = f"#{task['id']} {task['title']} の繰り返しをやめました。"
        else:
            rule, problem = recurring.read(rule_text)
            if problem:
                reply = f"{problem}繰り返しは変えていません。"
            elif not rule:
                reply = f"「{rule_text}」を読めませんでした。「毎週月曜9時」「毎日5時」のように書いてください。"
            else:
                t = recurring.set_rule(task["id"], rule)
                reply = (f"🔁 #{t['id']} {t['title']} を{recurring.describe(rule)}にリセットするようにしました（次の締切 {t['due']}）。\n"
                         f"※ {recurring.GOOGLE_NOTE}")
    elif name == "/note":
        ref, _, memo = args.partition(" ")
        task, cands = _find_task(ref) if ref else (None, [])
        if not ref or not memo.strip():
            reply = "使い方: /note 番号 内容"
        elif not task:
            reply = _not_found(ref, cands)
        else:
            db.update_task(task["id"], notes_append=memo)
            reply = f"#{task['id']} {task['title']} の経過メモに追記しました。"
    elif name == "/remember":
        if not args:
            reply = "使い方: /remember 覚えておいてほしいこと"
        else:
            mid = db.add_memory(args)
            reply = f"覚えました（#{mid}）：「{args}」"
    elif name == "/memory":
        mems = db.list_memories()
        reply = ("覚えていること:\n" + "\n".join(f"#{m['id']} {m['content']}" for m in mems)) if mems \
            else "まだ何も覚えていません。/remember や「覚えておいて」で保存できます。"
    elif name == "/forget":
        ok = args.lstrip("#").isdigit() and db.delete_memory(int(args.lstrip("#")))
        reply = f"#{args.lstrip('#')} を忘れました。" if ok else "使い方: /forget 番号（/memory で番号を確認）"
    elif name == "/sync":
        linked = linked_todos.describe(linked_todos.run_once(cfg, force=True))  # before Google, so new tasks go too
        result = gsync.run_once()
        reply = {"online": "同期しました。", "offline": "オフラインなので、つながったら同期します。",
                 "disconnected": "Google に接続されていません。", "busy": "ちょうど同期中です。",
                 "held": f"同期を止めています（#194）。{db.get_setting('google_last_error', '')} 画面上の Google のボタンで選べます。"}.get(
            result, f"同期でエラーが出ました: {db.get_setting('google_last_error', '')}")
        if linked:
            reply += "\n" + linked
    elif name == "/clear":
        db.clear_messages()
        return None, []
    elif name == "/feedback":  # ratings of replies (#144)
        import feedback
        words = args.split()
        if words[:1] == ["delete"] and len(words) == 2 and words[1].lstrip("#").isdigit():
            ok = feedback.delete(int(words[1].lstrip("#")))
            reply = f"評価 #{words[1].lstrip('#')} を消しました。" if ok else "その番号の評価はありません。"
        elif words[:1] == ["export"]:
            out = feedback.export(include_templates="all" in words[1:])
            reply = (f"書き出しました（この PC の中だけ）:\nSFT {out['sft'][1]} 件 {out['sft'][0]}\n"
                     f"DPO {out['dpo'][1]} 件 {out['dpo'][0]}")
        else:
            rows = feedback.listing()
            mark = {1: "👍", -1: "👎", 0: "・"}
            reply = ("返事への評価（新しい順）:\n" + "\n".join(
                f"#{r['id']} {mark[r['rating']]}{' ✎' if r['rewrite'] else ''} 「{r['reply'][:30]}」"
                + (f" → 「{r['rewrite'][:30]}」" if r['rewrite'] else "") for r in rows)
                + "\n消す: /feedback delete 番号　書き出し: /feedback export（決まった返事も含める: /feedback export all）"
                if rows else "まだ評価はありません。返事にマウスを乗せると 👍・👎・書き直しのボタンが出ます。")
    elif name == "/model":
        reply = f"モデル: {cfg['model']}（思考モード: {'オン' if cfg.get('think_router') else 'オフ'}）"
    else:
        reply = f"アクション「{action}」はありません。スキルの action: を確認してください。"

    return reply, handoffs
