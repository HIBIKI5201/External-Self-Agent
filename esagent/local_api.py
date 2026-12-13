"""Calls from helper processes (MCP server, agent CLI) to the running EsAgent server (#324, #355).

The server may not be running; every call here is best effort and reports whether it was delivered.
"""
import json
import urllib.request

import db
import utterances


def post(path, payload):
    """POST to the running EsAgent server; returns True if delivered."""
    try:
        port = db.load_config()["port"]
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=raw,
            method="POST",
            headers={"X-EsAgent": "1", "Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=1.5).close()
        return True
    except Exception:
        return False


def poke():
    """Tell the running server something changed (it syncs to Google); harmless if it is not running."""
    return post("/api/poke", {})


def notify_es(message, source_ai="AI", send=None, event="info", speak=True):
    """Show a line from an external AI on the cat's bubble and in Es's log. When the server is down
    only the log gets it. `send` replaces post (the MCP server's tests patch their own name)."""
    msg = str(message or "").strip()[:200]
    if not msg:
        return {"error": "message is required"}
    src = str(source_ai or "AI").strip()[:30] or "AI"
    ev = str(event or "info").strip().lower()[:30] or "info"
    line = f"[{src}] {msg}"
    payload = {"message": line, "source_ai": src, "event": ev, "speak": bool(speak)}
    delivered = (send or post)("/api/es/notify", payload)
    if not delivered:
        utterances.record(line, source="system", kind="notice")
    return {"ok": True, "delivered_live": delivered, "message": line, "event": ev, "speak": bool(speak)}
