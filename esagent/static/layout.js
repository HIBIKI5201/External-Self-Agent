// App Shell layout controller (UI-2 + UI-3):
// 4-tab right inspector, left rail sync, popovers, responsive drawer/bottom tabs, and drag resize.
(() => {
  const TABS = ["tasks", "calendar", "timer", "agents"];
  const TAB_KEY = "es.inspector.tab";
  const WIDTH_KEY = "es.inspector.width";
  const MIN_WIDTH = 280;
  const MAX_WIDTH = 560;
  const DEFAULT_WIDTH = 380;

  function layoutMode(width) {
    const w = Number(width) || 1280;
    if (w < 760) return "narrow";
    if (w < 1100) return "medium";
    return "wide";
  }

  function clampInspectorWidth(w) {
    const n = Math.round(Number(w));
    if (!Number.isFinite(n)) return DEFAULT_WIDTH;
    return Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, n));
  }

  function readWidth(storage) {
    try {
      const v = storage?.getItem?.(WIDTH_KEY);
      return v ? clampInspectorWidth(v) : DEFAULT_WIDTH;
    } catch {
      return DEFAULT_WIDTH;
    }
  }

  function applyInspectorWidth(w, doc = document, storage = typeof localStorage !== "undefined" ? localStorage : null) {
    const clamped = clampInspectorWidth(w);
    doc.documentElement?.style?.setProperty?.("--inspector-w", `${clamped}px`);
    try {
      storage?.setItem?.(WIDTH_KEY, String(clamped));
    } catch {}
    return clamped;
  }

  function readTab(storage) {
    try {
      const v = storage?.getItem?.(TAB_KEY);
      return TABS.includes(v) ? v : "tasks";
    } catch {
      return "tasks";
    }
  }

  function saveTab(tab, storage) {
    try {
      storage?.setItem?.(TAB_KEY, tab);
    } catch {}
  }

  function setDrawerOpen(open, doc = document) {
    const on = Boolean(open);
    doc.body?.classList?.toggle?.("drawer-open", on);
    const bd = doc.querySelector?.("#drawer-backdrop");
    if (bd) bd.hidden = !on;
    return on;
  }

  function setInspectorTab(tab, doc = document, storage = typeof localStorage !== "undefined" ? localStorage : null) {
    const next = TABS.includes(tab) ? tab : "tasks";
    saveTab(next, storage);
    doc.querySelectorAll?.(".inspector-tab-btn, #left-rail [data-tab], #mobile-tabs [data-tab]").forEach((btn) => {
      const active = btn.dataset?.tab === next;
      btn.classList?.toggle?.("active", active);
      btn.setAttribute?.("aria-selected", active ? "true" : "false");
      btn.setAttribute?.("aria-pressed", active ? "true" : "false");
    });
    doc.querySelectorAll?.(".inspector-panel[data-tab-panel]").forEach((panel) => {
      const active = panel.dataset?.tabPanel === next;
      panel.classList?.toggle?.("active", active);
      panel.hidden = !active;
    });
    return next;
  }

  function togglePopover(btnId, popId, force, doc = document) {
    const btn = doc.querySelector?.(btnId);
    const pop = doc.querySelector?.(popId);
    if (!pop) return false;
    const open = typeof force === "boolean" ? force : pop.hidden;
    pop.hidden = !open;
    btn?.setAttribute?.("aria-expanded", open ? "true" : "false");
    btn?.classList?.toggle?.("on", open);
    return open;
  }

  if (typeof module !== "undefined") {
    module.exports = {
      TABS, TAB_KEY, WIDTH_KEY, MIN_WIDTH, MAX_WIDTH, DEFAULT_WIDTH,
      layoutMode, clampInspectorWidth, readWidth, applyInspectorWidth,
      readTab, setInspectorTab, setDrawerOpen, togglePopover,
    };
    return;
  }

  function syncViewport() {
    const mode = layoutMode(window.innerWidth);
    document.body.dataset.layoutMode = mode;
    if (mode === "wide") {
      setDrawerOpen(false, document);
      document.body.classList.remove("narrow-inspector");
    }
  }

  function init() {
    applyInspectorWidth(readWidth(localStorage), document, localStorage);
    setInspectorTab(readTab(localStorage), document, localStorage);
    syncViewport();
    window.addEventListener("resize", syncViewport);

    document.querySelectorAll(".inspector-tab-btn, #left-rail [data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = layoutMode(window.innerWidth);
        if (mode === "medium") {
          setDrawerOpen(true, document);
        } else if (document.body.classList.contains("hide-side")) {
          document.querySelector("#sideBtn")?.click();
        }
        setInspectorTab(btn.dataset.tab, document, localStorage);
      });
    });

    document.querySelectorAll("#mobile-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.dataset.mobileView === "chat") {
          document.body.classList.remove("narrow-inspector");
          document.querySelectorAll("#mobile-tabs button").forEach((b) => b.classList.toggle("active", b === btn));
          return;
        }
        if (btn.dataset.tab) {
          document.body.classList.add("narrow-inspector");
          setInspectorTab(btn.dataset.tab, document, localStorage);
          document.querySelector("#mobile-tabs [data-mobile-view='chat']")?.classList.remove("active");
        }
      });
    });

    document.querySelector("#drawer-backdrop")?.addEventListener("click", () => {
      setDrawerOpen(false, document);
    });

    const resizer = document.querySelector("#inspector-resizer");
    if (resizer) {
      resizer.addEventListener("mousedown", (e) => {
        if (layoutMode(window.innerWidth) !== "wide") return;
        e.preventDefault();
        resizer.classList.add("dragging");
        const onMove = (ev) => {
          const next = window.innerWidth - ev.clientX;
          applyInspectorWidth(next, document, localStorage);
        };
        const onUp = () => {
          resizer.classList.remove("dragging");
          window.removeEventListener("mousemove", onMove);
          window.removeEventListener("mouseup", onUp);
        };
        window.addEventListener("mousemove", onMove);
        window.addEventListener("mouseup", onUp);
      });
    }

    const statusBtn = document.querySelector("#status-pill-btn");
    if (statusBtn) {
      statusBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePopover("#voice-menu-btn", "#voice-popover", false);
        togglePopover("#status-pill-btn", "#status-popover");
      });
    }

    const voiceBtn = document.querySelector("#voice-menu-btn");
    if (voiceBtn) {
      voiceBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePopover("#status-pill-btn", "#status-popover", false);
        togglePopover("#voice-menu-btn", "#voice-popover");
      });
    }

    document.querySelector("#rail-bgm")?.addEventListener("click", () => {
      document.querySelector("#bgmBtn")?.click();
    });
    document.querySelector("#rail-admin")?.addEventListener("click", () => {
      document.querySelector("#adminBtn")?.click();
    });

    document.addEventListener("click", (e) => {
      const sp = document.querySelector("#status-popover");
      if (sp && !sp.hidden && !sp.contains(e.target) && e.target !== statusBtn) {
        togglePopover("#status-pill-btn", "#status-popover", false);
      }
      const vp = document.querySelector("#voice-popover");
      if (vp && !vp.hidden && !vp.contains(e.target) && e.target !== voiceBtn) {
        togglePopover("#voice-menu-btn", "#voice-popover", false);
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        togglePopover("#status-pill-btn", "#status-popover", false);
        togglePopover("#voice-menu-btn", "#voice-popover", false);
        setDrawerOpen(false, document);
      }
    });
  }

  window.EsLayout = { init, layoutMode, setInspectorTab, setDrawerOpen, applyInspectorWidth, togglePopover };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
