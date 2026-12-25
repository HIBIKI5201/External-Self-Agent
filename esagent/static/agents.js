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
  function renderAgents(snap, nowMs, notesOpen = false) {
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
    const notes = notices.length ? `<details class="agent-notes"${notesOpen ? " open" : ""}><summary>連絡（${notices.length}）</summary>` +
      notices.map((n) => `<div class="m"><b>${escA(n.from_agent)}</b>（${escA(n.project)}）${escA(n.message)}</div>`).join("") +
      `</details>` : "";
    return rows + notes;
  }

  let last = null;
  let source = null;
  let poll = null;
  let notesOpen = false;
  let painted = "";

  function paint() {
    const box = document.getElementById("agents");
    const head = document.getElementById("agents-head");
    if (!box) return;
    const notes = box.querySelector(".agent-notes");
    if (notes) notesOpen = notes.open;
    const html = renderAgents(last, Date.now(), notesOpen);
    if (html === painted) return; // nothing moved: keep the DOM (and focus) as it is
    const focused = document.activeElement && box.contains(document.activeElement)
      ? document.activeElement.getAttribute("data-agent-release") : null;
    box.innerHTML = html;
    painted = html;
    box.hidden = !html;
    if (head) head.hidden = !html;
    if (focused) {
      const again = Array.from(box.querySelectorAll("[data-agent-release]")).find((b) => b.dataset.agentRelease === focused);
      if (again) again.focus();
    }
  }

  async function fetchOnce() {
    try { const r = await fetch("/api/agents"); if (r.ok) { last = await r.json(); paint(); } } catch (e) { /* server down */ }
  }

  function start() {
    if (typeof EventSource === "function") {
      source = new EventSource("/api/agents/stream");
      source.onmessage = (e) => {
        try { last = JSON.parse(e.data); paint(); } catch (err) { /* ignore a broken line */ }
        fetchResources(); // a lock taken or released with the session (#363)
      };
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

  function tell(msg) {
    if (window.Es && window.Es.say) window.Es.say(msg, { ms: 6000 });
    else alert(msg);
  }

  async function release(sessionId) {
    if (!confirm(`${sessionId} のロックを外しますか？（タスクはそのまま残ります）`)) return;
    let r;
    try {
      r = await fetch(`/api/agents/${encodeURIComponent(sessionId)}/release`, {
        method: "POST", headers: { "Content-Type": "application/json", "X-EsAgent": "1" }, body: "{}",
      });
    } catch (e) { return tell("E.S. Agent のサーバーに接続できず、ロックを外せませんでした。"); }
    if (!r.ok) {
      let why = `HTTP ${r.status}`;
      try { why = (await r.json()).error || why; } catch (e) { /* not JSON */ }
      return tell(`ロックを外せませんでした: ${why}`);
    }
    fetchOnce();
  }

  // Pure: HTML for live resource locks ({resource, scope, project, holder, waiting_count}).
  function renderResources(list) {
    const items = Array.isArray(list) ? list : [];
    if (!items.length) return "";
    return items.map((r) => {
      const h = r.holder || {};
      const holder = h.agent_name || h.owner_id || "（待機中のみ）";
      const rem = typeof h.remaining_sec === "number" ? ` ・ 残り${Math.ceil(h.remaining_sec / 60)}分` : "";
      const wait = r.waiting_count ? ` ・ 待機 ${r.waiting_count}件` : "";
      return `<div class="agent">
        <div class="t">🔒 ${escA(r.resource)} <span class="st">${escA(r.scope === "global" ? "全体" : r.project || "project")}</span></div>
        <div class="m">保持: ${escA(holder)}${rem}${wait}</div>
        <div class="row"><button class="ghost" data-resource-release="${escA(r.resource)}" data-resource-scope="${escA(r.scope || "project")}" data-resource-project="${escA(r.project || "")}">強制解放</button></div>
      </div>`;
    }).join("");
  }

  let resPainted = "";
  async function fetchResources() {
    const box = document.getElementById("resources");
    const head = document.getElementById("resources-head");
    if (!box) return;
    try {
      const r = await fetch("/api/resources");
      if (!r.ok) return;
      const data = await r.json();
      const html = renderResources(data.resources || []);
      if (html === resPainted) return;
      box.innerHTML = html;
      resPainted = html;
      box.hidden = !html;
      if (head) head.hidden = !html;
    } catch (e) { /* server down */ }
  }

  async function releaseResource(resource, scope, project) {
    if (!confirm(`リソースロック「${resource}」を強制解放しますか？`)) return;
    try {
      const r = await fetch("/api/resources/release", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-EsAgent": "1" },
        body: JSON.stringify({ resource, scope, project }),
      });
      if (!r.ok) return tell(`リソースロックを解放できませんでした (HTTP ${r.status})`);
      fetchResources();
    } catch (e) {
      tell("E.S. Agent のサーバーに接続できず、ロックを解放できませんでした。");
    }
  }

  const TASK_STATUS = { todo: "未着手", doing: "進行中", done: "完了" };

  // Pure: HTML for tasks registered via MCP ({id, title, project, status, due, source_ai}).
  function renderMcpTasks(list) {
    const items = Array.isArray(list) ? list : [];
    if (!items.length) return `<div class="m" style="color:var(--muted)">MCP 経由のタスクはありません</div>`;
    return items.map((t) => {
      const bits = [
        t.source_ai ? `🤖 ${escA(t.source_ai)}` : "🤖 MCP",
        t.project ? escA(t.project) : "",
        t.due ? `締切 ${escA(t.due)}` : "",
        `#${escA(t.id)}`,
      ].filter(Boolean).join(" ・ ");
      return `<div class="agent ${escA(t.status === "doing" ? "working" : "")}">
        <div class="t">${escA(t.title)} <span class="st">${escA(TASK_STATUS[t.status] || t.status || "未着手")}</span></div>
        <div class="m">${bits}</div>
      </div>`;
    }).join("");
  }

  let mcpPainted = "";
  async function fetchMcpTasks() {
    const box = document.getElementById("mcp-tasks");
    if (!box) return;
    try {
      const r = await fetch("/api/mcp/tasks");
      if (!r.ok) return;
      const data = await r.json();
      const html = renderMcpTasks(data.tasks || []);
      if (html === mcpPainted) return;
      box.innerHTML = html;
      mcpPainted = html;
    } catch (e) { /* server down */ }
  }

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("click", (e) => {
      const b = e.target.closest && e.target.closest("[data-agent-release]");
      if (b) release(b.dataset.agentRelease);
      const rb = e.target.closest && e.target.closest("[data-resource-release]");
      if (rb) releaseResource(rb.dataset.resourceRelease, rb.dataset.resourceScope, rb.dataset.resourceProject);
    });
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => { start(); fetchResources(); fetchMcpTasks(); });
    } else {
      start(); fetchResources(); fetchMcpTasks();
    }
    setInterval(fetchMcpTasks, 15000);
    // Locks and queues are changed by other processes (agent_cli, hooks) without a hub event (#363).
    setInterval(fetchResources, 10000);
  }
  if (typeof window !== "undefined") window.EsAgents = { renderAgents, renderResources, renderMcpTasks, elapsed };
})();
