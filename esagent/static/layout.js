// App Shell layout controller (UI-2): 4-tab right inspector, left rail sync, and header/voice popovers.
(() => {
  const TABS = ["tasks", "calendar", "timer", "agents"];
  const TAB_KEY = "es.inspector.tab";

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

  function setInspectorTab(tab, doc = document, storage = typeof localStorage !== "undefined" ? localStorage : null) {
    const next = TABS.includes(tab) ? tab : "tasks";
    saveTab(next, storage);
    doc.querySelectorAll?.(".inspector-tab-btn, #left-rail [data-tab]").forEach((btn) => {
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
    module.exports = { TABS, TAB_KEY, readTab, setInspectorTab, togglePopover };
    return;
  }

  function init() {
    const initial = readTab(localStorage);
    setInspectorTab(initial, document, localStorage);

    document.querySelectorAll(".inspector-tab-btn, #left-rail [data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (document.body.classList.contains("hide-side")) {
          document.querySelector("#sideBtn")?.click();
        }
        setInspectorTab(btn.dataset.tab, document, localStorage);
      });
    });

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
      }
    });
  }

  window.EsLayout = { init, setInspectorTab, togglePopover };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
