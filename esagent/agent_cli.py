"""The agent hub from the shell, with no MCP connection: no schema in the prompt at all (#355).

    python C:\\ESAgent\\esagent\\agent_cli.py claim --project SymphonyKillChord --agent claude --task 42 --paths Assets/Scripts/Audio/
    python C:\\ESAgent\\esagent\\agent_cli.py peers --project SymphonyKillChord [--agent claude]
    python C:\\ESAgent\\esagent\\agent_cli.py memo --project SymphonyKillChord --agent claude "IBeatSyncにGetPhase追加"
    python C:\\ESAgent\\esagent\\agent_cli.py heartbeat --session <id> [--waiting]
    python C:\\ESAgent\\esagent\\agent_cli.py done --session <id> --summary "同期修正完了・テスト通過"
    python C:\\ESAgent\\esagent\\agent_cli.py setup [--project SymphonyKillChord]
    python C:\\ESAgent\\esagent\\agent_cli.py notify --agent claude --event waiting
    python C:\\ESAgent\\esagent\\agent_cli.py lock --resource unity-editor --agent claude --wait 180
    python C:\\ESAgent\\esagent\\agent_cli.py run unity-editor -- dotnet test
    python C:\\ESAgent\\esagent\\agent_cli.py hook --phase pre

--project may be left out when the working directory is inside a registered project's folder.
Prints one line of compact JSON. Exit code: 0 done, 3 refused by a conflict, 1 error.
"""
import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import threading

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

DEFAULT_RESOURCE_HOOKS = [
    {
        "tool": "mcp__unity__*",
        "resource": "unity-editor",
        "scope": "project",
        "ttl_min": agent_hub.RESOURCE_DEFAULT_TTL_MIN,
        "wait_sec": agent_hub.RESOURCE_DEFAULT_WAIT_SEC,
    },
    {
        "tool": "*",
        "command_contains": "npm run dev",
        "resource": "port:3000",
        "scope": "global",
        "ttl_min": agent_hub.RESOURCE_DEFAULT_TTL_MIN,
        "wait_sec": agent_hub.RESOURCE_DEFAULT_WAIT_SEC,
    },
]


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
    ap = argparse.ArgumentParser(prog="agent_cli", description="EsAgent の並列エージェント管制（claim / peers / memo / done / notify / lock / run / hook）")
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

    lk = sub.add_parser("lock", help="共有リソースの排他ロックを取得する（--wait で FIFO 順番待ち）")
    lk.add_argument("--resource", required=True)
    lk.add_argument("--agent", required=True)
    lk.add_argument("--scope", choices=list(agent_hub.RESOURCE_SCOPES), default="project")
    lk.add_argument("--project")
    lk.add_argument("--owner", default=None)
    lk.add_argument("--ttl", type=int, default=agent_hub.RESOURCE_DEFAULT_TTL_MIN)
    lk.add_argument("--wait", nargs="?", const=agent_hub.RESOURCE_DEFAULT_WAIT_SEC, default=0, type=float)
    lk.add_argument("--note", default="")
    lk.add_argument("--cwd", default=None)

    ul = sub.add_parser("unlock", help="共有リソースのロックを解放する")
    ul.add_argument("--resource", required=True)
    ul.add_argument("--scope", choices=list(agent_hub.RESOURCE_SCOPES), default="project")
    ul.add_argument("--project")
    ul.add_argument("--owner", default=None)
    ul.add_argument("--force", action="store_true")
    ul.add_argument("--cwd", default=None)

    ls = sub.add_parser("locks", help="使用中・待機中の共有リソース一覧")
    ls.add_argument("--project")
    ls.add_argument("--cwd", default=None)

    rn = sub.add_parser("run", help="順番待ちして共有リソースを確保し、コマンド終了後に確実解放する")
    rn.add_argument("resource", help="リソースキー（例: unity-editor, port:3000）")
    rn.add_argument("--agent", default=os.environ.get("ESAGENT_AGENT") or "cli")
    rn.add_argument("--scope", choices=list(agent_hub.RESOURCE_SCOPES), default="project")
    rn.add_argument("--project")
    rn.add_argument("--ttl", type=int, default=agent_hub.RESOURCE_DEFAULT_TTL_MIN)
    rn.add_argument("--wait", type=float, default=agent_hub.RESOURCE_DEFAULT_WAIT_SEC)
    rn.add_argument("--note", default="")
    rn.add_argument("--cwd", default=None)
    rn.add_argument("command", nargs="*", help="実行するコマンド（-- の後ろに記述）")

    hk = sub.add_parser("hook", help="4エージェント共通 Hook 受け口（stdin JSON を解釈して自動ロック/解放）")
    hk.add_argument("--phase", choices=["pre", "post", "stop"], required=True)
    hk.add_argument("--agent", default="")
    hk.add_argument("--cwd", default=None)
    return ap


def _resource_hooks(cfg=None):
    if cfg is None:
        try:
            cfg = db.load_config()
        except Exception:
            cfg = {}
    raw = (cfg or {}).get("resource_hooks")
    if raw is None:
        return list(DEFAULT_RESOURCE_HOOKS)
    if isinstance(raw, dict):
        return [{"tool": k, "resource": v} if isinstance(v, str) else {"tool": k, **v}
                for k, v in raw.items() if isinstance(v, (str, dict))]
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict) and r.get("resource")]
    return list(DEFAULT_RESOURCE_HOOKS)


def _extract_command_text(tool_input):
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        parts = []
        for k in ("command", "CommandLine", "cmd", "script", "input"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v)
        if parts:
            return " ".join(parts)
        return json.dumps(tool_input, ensure_ascii=False)
    return ""


def _parse_hook_payload(raw_text, default_agent="", default_cwd=None):
    """Normalize stdin JSON across Claude Code, Codex CLI, Antigravity, and Gemini CLI."""
    try:
        data = json.loads(raw_text) if (raw_text or "").strip() else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    tool_name = str(data.get("tool_name") or tool_call.get("name") or data.get("tool") or "").strip()
    tool_input = data.get("tool_input") if "tool_input" in data else tool_call.get("args")
    cmd_text = _extract_command_text(tool_input)

    agent = str(default_agent or data.get("agent") or "").strip()
    if not agent:
        if "toolCall" in data:
            agent = "antigravity"
        elif data.get("hook_event_name") in ("BeforeTool", "AfterTool"):
            agent = "gemini"
        else:
            agent = "hook"

    sid = str(data.get("session_id") or data.get("sessionId") or "").strip()
    owner = f"hook:{sid}"[:80] if sid else f"hook:{agent}:{os.getppid()}"[:80]
    cwd = default_cwd or data.get("cwd") or os.getcwd()
    return {
        "tool": tool_name,
        "command": cmd_text,
        "agent": agent[:40],
        "owner": owner,
        "cwd": cwd,
    }


def _match_resource_hook(payload, hooks):
    tool = payload.get("tool") or ""
    cmd = (payload.get("command") or "").lower()
    for rule in hooks:
        pat = str(rule.get("tool") or "*").strip() or "*"
        if not fnmatch.fnmatchcase(tool, pat):
            continue
        needle = str(rule.get("command_contains") or "").strip().lower()
        if needle and needle not in cmd:
            continue
        return {
            "resource": rule["resource"],
            "scope": rule.get("scope", "project"),
            "project": rule.get("project"),
            "ttl_min": int(rule.get("ttl_min") or agent_hub.RESOURCE_DEFAULT_TTL_MIN),
            "wait_sec": float(rule.get("wait_sec") if rule.get("wait_sec") is not None else agent_hub.RESOURCE_DEFAULT_WAIT_SEC),
        }
    return None


def _run_hook(a, stdin_text=None):
    if stdin_text is None:
        try:
            stdin_text = sys.stdin.read() if not sys.stdin.isatty() else ""
        except Exception:
            stdin_text = ""
    payload = _parse_hook_payload(stdin_text, default_agent=a.agent, default_cwd=a.cwd)
    if a.phase == "stop":
        try:
            db.init()
            return agent_hub.release_owner_resources(payload["owner"])
        except Exception as e:
            return {"ok": False, "warning": str(e)}

    rule = _match_resource_hook(payload, _resource_hooks())
    if not rule:
        return {"ok": True, "matched": False, "tool": payload["tool"]}

    db.init()
    if a.phase == "pre":
        note = (payload["command"] or payload["tool"])[:120]
        return agent_hub.acquire_resource(
            rule["resource"],
            payload["agent"],
            scope=rule["scope"],
            project=rule["project"],
            owner_id=payload["owner"],
            ttl_min=rule["ttl_min"],
            wait_sec=rule["wait_sec"],
            note=note,
            cwd=payload["cwd"],
        )
    try:
        return agent_hub.release_resource(
            rule["resource"],
            owner_id=payload["owner"],
            scope=rule["scope"],
            project=rule["project"],
            cwd=payload["cwd"],
        )
    except Exception as e:
        return {"ok": False, "warning": str(e)}


def _run_wrapped(a, cwd):
    cmd = list(a.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return {"ok": False, "error": "command is required after --"}

    owner = agent_hub.new_owner_id(a.agent)
    note = " ".join(cmd)[:120]
    acq = agent_hub.acquire_resource(
        a.resource,
        a.agent,
        scope=a.scope,
        project=a.project,
        owner_id=owner,
        ttl_min=a.ttl,
        wait_sec=a.wait,
        note=note,
        cwd=cwd,
    )
    if not acq.get("ok"):
        return acq

    stop_renew = threading.Event()
    renew_sec = max(10.0, min(60.0, (int(a.ttl or agent_hub.RESOURCE_DEFAULT_TTL_MIN) * 60) * 0.5))

    def _keepalive():
        while not stop_renew.wait(renew_sec):
            try:
                agent_hub.extend_resource(a.resource, owner, scope=a.scope, project=a.project, ttl_min=a.ttl, cwd=cwd)
            except Exception:
                pass

    th = threading.Thread(target=_keepalive, daemon=True)
    th.start()
    resolved = shutil.which(cmd[0])
    exec_cmd = [resolved, *cmd[1:]] if resolved else cmd
    exit_code = 1
    try:
        proc = subprocess.run(exec_cmd, cwd=cwd)
        exit_code = proc.returncode
    except FileNotFoundError:
        sys.stderr.write(f"es-lock: command not found: {cmd[0]}\n")
        exit_code = 127
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        stop_renew.set()
        try:
            agent_hub.release_resource(a.resource, owner_id=owner, scope=a.scope, project=a.project, cwd=cwd)
        except Exception:
            pass
    return {"_raw_exit": exit_code}


def _parse_args(argv):
    argv = list(argv)
    if argv and argv[0] == "run" and "--" in argv:
        idx = argv.index("--")
        a = _parser().parse_args(argv[:idx])
        a.command = argv[idx + 1:]
        return a
    return _parser().parse_args(argv)


def run(argv):
    a = _parse_args(argv)
    if a.cmd == "notify":
        msg = (a.message or "").strip() or NOTIFY_TEMPLATES.get(a.event, NOTIFY_TEMPLATES["info"])
        try:
            db.init()
            return local_api.notify_es(msg, source_ai=a.agent or "AI", event=a.event, speak=not a.no_speak)
        except Exception as e:
            return {"ok": False, "delivered_live": False, "warning": str(e)}
    if a.cmd == "hook":
        return _run_hook(a)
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
    if a.cmd == "lock":
        return agent_hub.acquire_resource(a.resource, a.agent, scope=a.scope, project=a.project,
                                          owner_id=a.owner, ttl_min=a.ttl, wait_sec=a.wait,
                                          note=a.note, cwd=cwd)
    if a.cmd == "unlock":
        return agent_hub.release_resource(a.resource, owner_id=a.owner, scope=a.scope,
                                          project=a.project, force=a.force, cwd=cwd)
    if a.cmd == "locks":
        return agent_hub.list_resources(project=a.project, cwd=cwd)
    if a.cmd == "run":
        return _run_wrapped(a, cwd)
    raise SystemExit(2)


def main(argv=None):
    try:
        result = run(sys.argv[1:] if argv is None else argv)
    except agent_hub.HubError as e:
        result = {"ok": False, "error": str(e)}
    if isinstance(result, dict) and "_raw_exit" in result:
        return int(result["_raw_exit"])
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    if result.get("conflict"):
        return CONFLICT
    failed = "error" in result or any("error" in p for p in result.get("projects") or [])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # a Windows console is cp932
    sys.exit(main())
