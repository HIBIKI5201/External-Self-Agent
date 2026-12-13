"""The agent hub from the shell, with no MCP connection: no schema in the prompt at all (#355).

    python C:\\ESAgent\\esagent\\agent_cli.py claim --project SymphonyKillChord --agent claude --task 42 --paths Assets/Scripts/Audio/
    python C:\\ESAgent\\esagent\\agent_cli.py peers --project SymphonyKillChord [--agent claude]
    python C:\\ESAgent\\esagent\\agent_cli.py memo --project SymphonyKillChord --agent claude "IBeatSyncにGetPhase追加"
    python C:\\ESAgent\\esagent\\agent_cli.py heartbeat --session <id> [--waiting]
    python C:\\ESAgent\\esagent\\agent_cli.py done --session <id> --summary "同期修正完了・テスト通過"
    python C:\\ESAgent\\esagent\\agent_cli.py setup [--project SymphonyKillChord]
    python C:\\ESAgent\\esagent\\agent_cli.py notify --agent claude --event waiting

--project may be left out when the working directory is inside a registered project's folder.
Prints one line of compact JSON. Exit code: 0 done, 3 refused by a conflict, 1 error.
"""
import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_hub  # noqa: E402
import db  # noqa: E402
import local_api  # noqa: E402

CONFLICT = 3

NOTIFY_TEMPLATES = {
    "task_added": "タスクを登録したよ",
    "claim": "作業を始めたよ",
    "conflict": "ロックがぶつかって止まったよ",
    "waiting": "確認待ちで止まってるよ",
    "error": "エラーで止まっちゃったよ",
    "done": "作業が終わったよ",
    "info": "お知らせがあるよ",
}


# Set by a Git hook or a parent Git process, these would make `git -C cwd` answer for another repository.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES")


def _branch(cwd):
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARS}
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                             text=True, timeout=5, env=env)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _parser():
    ap = argparse.ArgumentParser(prog="agent_cli", description="EsAgent の並列エージェント管制（claim / peers / memo / done / notify）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("claim", help="編集の前に着手を宣言してロックを取る")
    c.add_argument("--agent", required=True)
    c.add_argument("--project")
    c.add_argument("--task", type=int)
    c.add_argument("--handoff", type=int)
    c.add_argument("--paths", nargs="*", default=[])
    c.add_argument("--cwd", default=None)
    c.add_argument("--branch", default=None)
    c.add_argument("--ttl", type=int, default=agent_hub.DEFAULT_TTL_MIN)
    c.add_argument("--session", help="既存のセッションを更新する")
    p = sub.add_parser("peers", help="同じプロジェクトで稼働中のエージェント")
    p.add_argument("--project")
    p.add_argument("--agent", help="自分の名前（未読の連絡も受け取る）")
    p.add_argument("--cwd", default=None)
    m = sub.add_parser("memo", help="他のエージェントへの連絡（200字以内）")
    m.add_argument("--project")
    m.add_argument("--agent", required=True)
    m.add_argument("--session")
    m.add_argument("message")
    h = sub.add_parser("heartbeat", help="ロックを延長する")
    h.add_argument("--session", required=True)
    h.add_argument("--waiting", action="store_true", help="人の確認待ちにする")
    h.add_argument("--ttl", type=int, default=agent_hub.DEFAULT_TTL_MIN)
    d = sub.add_parser("done", help="完了を報告してロックを解放する")
    d.add_argument("--session", required=True)
    d.add_argument("--summary", default="")
    d.add_argument("--keep-open", action="store_true", help="タスクは完了にしない")
    d.add_argument("--no-notify", action="store_true", help="黒猫 Es に知らせない")
    s = sub.add_parser("setup", help="プロジェクトに .es-agent/ を作る")
    s.add_argument("--project")
    n = sub.add_parser("notify", help="黒猫 Es の吹き出し・TTS に通知を送る（トークン消費ゼロ）")
    n.add_argument("--agent", default="AI", help="通知元のエージェント名")
    n.add_argument("--event", choices=list(NOTIFY_TEMPLATES.keys()), default="info", help="イベント種別")
    n.add_argument("--message", default="", help="通知メッセージ（省略時は --event の定型文を使用）")
    n.add_argument("--no-speak", action="store_true", help="TTS 読み上げをせず吹き出し・ログのみ通知")
    return ap


def run(argv):
    a = _parser().parse_args(argv)
    if a.cmd == "notify":
        msg = (a.message or "").strip() or NOTIFY_TEMPLATES.get(a.event, NOTIFY_TEMPLATES["info"])
        try:
            db.init()
            return local_api.notify_es(msg, source_ai=a.agent or "AI", event=a.event, speak=not a.no_speak)
        except Exception as e:
            return {"ok": False, "delivered_live": False, "warning": str(e)}
    db.init()  # after parsing: --help touches no database
    cwd = getattr(a, "cwd", None) or os.getcwd()
    if a.cmd == "claim":
        return agent_hub.claim(a.agent, project=a.project, task_id=a.task, paths=a.paths, cwd=cwd,
                               git_branch=a.branch or _branch(cwd), ttl_min=a.ttl, session_id=a.session,
                               handoff_id=a.handoff)
    if a.cmd == "peers":
        return agent_hub.peers(a.project, cwd=cwd, agent=a.agent)
    if a.cmd == "memo":
        return agent_hub.memo(a.project, a.agent, a.message, session_id=a.session, cwd=cwd)
    if a.cmd == "heartbeat":
        return agent_hub.heartbeat(a.session, status="waiting_user" if a.waiting else "working", ttl_min=a.ttl)
    if a.cmd == "done":
        return agent_hub.release(a.session, a.summary, task_done=not a.keep_open, notify=not a.no_notify)
    if a.cmd == "setup":
        import project_setup
        return project_setup.setup_all(only=a.project)
    raise SystemExit(2)


def main(argv=None):
    try:
        result = run(sys.argv[1:] if argv is None else argv)
    except agent_hub.HubError as e:
        result = {"ok": False, "error": str(e)}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    if result.get("conflict"):
        return CONFLICT
    failed = "error" in result or any("error" in p for p in result.get("projects") or [])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # a Windows console is cp932
    sys.exit(main())
