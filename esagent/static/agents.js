// The control panel of coding agents working in parallel (#355): who works on which project, branch,
// task and paths, for how long, and the notes they left. Live through Server-Sent Events
// (/api/agents/stream); falls back to polling /api/agents when the stream cannot be opened.
(function () {
  const escA = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const STATUS = { working: "作業中", waiting_user: "確認待ち" };

  function elapsed(fromIso, nowMs) {
    const t = Date.parse(fromIso);
    if (Number.isNaN(t)) return "";
    const min = Math.max(0, Math.floor((nowMs - t) / 60000));
    if (min < 1) return "たった今";
    if (min < 60) return `${min}分`;
    return `${Math.floor(min / 60)}時間${min % 60 ? `${min % 60}分` : ""}`;
  }

  // Pure: the panel's HTML for a snapshot ({agents, notices}); tests/test_agents_panel.js runs it.
  function renderAgents(snap, nowMs) {
    const agents = (snap && snap.agents) || [];
    const notices = (snap && snap.notices) || [];
    if (!agents.length && !notices.length) return "";
    const rows = agents.map((a) => {
      const paths = (a.locked_paths || []).map((p) => `<code>${escA(p === "*" ? "（全体）" : p)}</code>`).join(" ");
      const bits = [escA(a.project), a.git_branch ? `⎇ ${escA(a.git_branch)}` : "", a.task_id ? `#${escA(a.task_id)}` : "",
        `${elapsed(a.started_at, nowMs)}`].filter(Boolean).join(" ・ ");
      return `<div class="agent ${escA(a.status)}">
        <div class="t">${escA(a.agent_name)} <span class="st">${escA(STATUS[a.status] || a.status)}</span></div>
        <div class="m">${bits}</div>
        ${paths ? `<div class="m">🔒 ${paths}</div>` : ""}
        ${a.cwd ? `<div class="m cwd" title="${escA(a.cwd)}">📁 ${escA(a.cwd)}</div>` : ""}
        <div class="row"><button class="ghost" data-agent-release="${escA(a.session_id)}" title="異常終了したセッションのロックを外す">強制解放</button></div>
      </div>`;
    }).join("");
    const notes = notices.length ? `<details class="agent-notes"><summary>連絡（${notices.length}）</summary>` +
      notices.map((n) => `<div class="m"><b>${escA(n.from_agent)}</b>（${escA(n.project)}）${escA(n.message)}</div>`).join("") +
      `</details>` : "";
    return rows + notes;
  }

  let last = null;
  let source = null;
  let poll = null;

  function paint() {
    const box = document.getElementById("agents");
    const head = document.getElementById("agents-head");
    if (!box) return;
    const html = renderAgents(last, Date.now());
    box.innerHTML = html;
    box.hidden = !html;
    if (head) head.hidden = !html;
  }

  async function fetchOnce() {
    try { const r = await fetch("/api/agents"); if (r.ok) { last = await r.json(); paint(); } } catch (e) { /* server down */ }
  }

  function start() {
    if (typeof EventSource === "function") {
      source = new EventSource("/api/agents/stream");
      source.onmessage = (e) => { try { last = JSON.parse(e.data); paint(); } catch (err) { /* ignore a broken line */ } };
      source.onerror = () => {
        // The browser reconnects by itself; meanwhile, keep the panel fresh by polling.
        if (!poll) poll = setInterval(fetchOnce, 10000);
      };
      source.onopen = () => { if (poll) { clearInterval(poll); poll = null; } };
    } else {
      fetchOnce();
      poll = setInterval(fetchOnce, 10000);
    }
    setInterval(paint, 30000); // elapsed times move on even when nothing changes
  }

  async function release(sessionId) {
    if (!confirm(`${sessionId} のロックを外しますか？（タスクはそのまま残ります）`)) return;
    await fetch(`/api/agents/${encodeURIComponent(sessionId)}/release`, {
      method: "POST", headers: { "Content-Type": "application/json", "X-EsAgent": "1" }, body: "{}",
    });
    fetchOnce();
  }

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("click", (e) => {
      const b = e.target.closest && e.target.closest("[data-agent-release]");
      if (b) release(b.dataset.agentRelease);
    });
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
    else start();
  }
  if (typeof window !== "undefined") window.EsAgents = { renderAgents, elapsed };
})();
