// App Shell (UI-2) structure and controller tests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const layout = require('../esagent/static/layout.js');

const html = fs.readFileSync('esagent/static/index.html', 'utf8');

// 1. Structural assertions: 3-column app shell, 4-tab inspector, popovers, independent BGM layer.
assert.match(html, /<main class="app-shell">/);
assert.match(html, /id="left-rail"/);
assert.match(html, /id="inspector"/);
assert.match(html, /id="bgm-layer"/);
assert.match(html, /id="status-popover"/);
assert.match(html, /id="voice-popover"/);
assert.match(html, /<script src="\/static\/layout\.js"><\/script>/);

for (const tab of ['tasks', 'calendar', 'timer', 'agents']) {
  assert.match(html, new RegExp(`data-tab="${tab}"`), `missing tab button: ${tab}`);
  assert.match(html, new RegExp(`data-tab-panel="${tab}"`), `missing tab panel: ${tab}`);
}

// Legacy DOM IDs must all remain intact for existing scripts.
for (const id of [
  'status', 'gstatus', 'lstatus', 'modesw', 'gconnect', 'gsync', 'gkeep', 'gdrop',
  'sideBtn', 'barBtn', 'bgmBtn', 'adminBtn', 'bgm-drop', 'bgm', 'chat', 'scene',
  'log', 'listen-line', 'send', 'cmdpop', 'input', 'speech-backend', 'speech-mic',
  'wake', 'listen', 'request-relation', 'request-cancel', 'sendBtn', 'cal',
  'sidescroll', 'agents-head', 'agents', 'handoffs', 'tasks', 'done', 'add',
]) {
  assert.match(html, new RegExp(`id="${id}"`), `missing legacy id: #${id}`);
}

// 2. Controller unit tests: tab persistence, DOM sync, and popovers.
function makeEl(dataset = {}, hidden = false) {
  const classes = new Set();
  const attrs = {};
  return {
    dataset,
    hidden,
    classes,
    attrs,
    classList: { toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } },
    setAttribute: (k, v) => { attrs[k] = v; },
  };
}

const stored = {};
const storage = {
  getItem: (k) => stored[k] ?? null,
  setItem: (k, v) => { stored[k] = v; },
};

const tabBtns = layout.TABS.map((t) => makeEl({ tab: t }));
const panels = layout.TABS.map((t) => makeEl({ tabPanel: t }, t !== 'tasks'));
const popBtn = makeEl();
const popEl = makeEl({}, true);

const doc = {
  querySelectorAll: (sel) => {
    if (sel.includes('inspector-tab-btn')) return tabBtns;
    if (sel.includes('inspector-panel')) return panels;
    return [];
  },
  querySelector: (sel) => {
    if (sel === '#status-pill-btn') return popBtn;
    if (sel === '#status-popover') return popEl;
    return null;
  },
};

assert.equal(layout.readTab(storage), 'tasks', 'default tab is tasks');
assert.equal(layout.setInspectorTab('timer', doc, storage), 'timer');
assert.equal(stored[layout.TAB_KEY], 'timer');
assert.equal(panels.find((p) => p.dataset.tabPanel === 'timer').hidden, false);
assert.equal(panels.find((p) => p.dataset.tabPanel === 'tasks').hidden, true);
assert.equal(tabBtns.find((b) => b.dataset.tab === 'timer').attrs['aria-selected'], 'true');

// Unknown tab falls back to tasks.
assert.equal(layout.setInspectorTab('invalid', doc, storage), 'tasks');
assert.equal(layout.readTab(storage), 'tasks');

// Popover toggle open / close.
assert.equal(layout.togglePopover('#status-pill-btn', '#status-popover', undefined, doc), true);
assert.equal(popEl.hidden, false);
assert.equal(popBtn.attrs['aria-expanded'], 'true');
assert.equal(layout.togglePopover('#status-pill-btn', '#status-popover', false, doc), false);
assert.equal(popEl.hidden, true);
assert.equal(popBtn.attrs['aria-expanded'], 'false');

// 3. UI-3 responsive breakpoints, drawer, drag-resize width clamp, and /usage rail link.
assert.equal(layout.layoutMode(1280), 'wide');
assert.equal(layout.layoutMode(1099), 'medium');
assert.equal(layout.layoutMode(760), 'medium');
assert.equal(layout.layoutMode(759), 'narrow');
assert.equal(layout.clampInspectorWidth(100), layout.MIN_WIDTH);
assert.equal(layout.clampInspectorWidth(900), layout.MAX_WIDTH);
assert.equal(layout.clampInspectorWidth(420), 420);

const props = {};
const rootDoc = {
  documentElement: { style: { setProperty: (k, v) => { props[k] = v; } } },
  body: { classList: { toggle: (c, on) => { props[c] = on; } } },
  querySelector: (s) => (s === '#drawer-backdrop' ? { hidden: true } : null),
};
assert.equal(layout.applyInspectorWidth(440, rootDoc, storage), 440);
assert.equal(props['--inspector-w'], '440px');
assert.equal(layout.readWidth(storage), 440);
assert.equal(layout.setDrawerOpen(true, rootDoc), true);
assert.equal(props['drawer-open'], true);
assert.match(html, /@container inspector \(max-width: 320px\)/);
assert.match(html, /id="inspector-resizer"/);
assert.match(html, /id="mobile-tabs"/);
assert.match(html, /id="rail-usage" href="\/usage"/);

console.log('layout shell tests passed');
