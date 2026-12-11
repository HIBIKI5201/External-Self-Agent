// The control panel of parallel coding agents (#355). Runs the real renderAgents from agents.js.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const code = fs.readFileSync('esagent/static/agents.js', 'utf8');
const ctx = vm.createContext({ window: {} });
vm.runInContext(code, ctx);
const { renderAgents, elapsed } = ctx.window.EsAgents;

const now = Date.parse('2026-12-09T12:00:00');
assert.equal(renderAgents({ agents: [], notices: [] }, now), '', 'nothing live: the panel stays hidden');
assert.equal(elapsed('2026-12-09T11:59:40', now), 'たった今');
assert.equal(elapsed('2026-12-09T11:35:00', now), '25分');
assert.equal(elapsed('2026-12-09T10:00:00', now), '2時間');
assert.equal(elapsed('2026-12-09T10:15:00', now), '1時間45分');

const html = renderAgents({
  agents: [{ session_id: 'claude-20261209-a1b2', agent_name: 'claude-unity', project: 'SymphonyKillChord',
    git_branch: 'feat/sync', task_id: 42, locked_paths: ['assets/scripts/audio', '*'], status: 'waiting_user',
    cwd: 'C:\\wt\\a', started_at: '2026-12-09T11:30:00' }],
  notices: [{ from_agent: 'codex-2', project: 'SymphonyKillChord', message: '<b>IBeatSync</b> に GetPhase 追加' }],
}, now);
for (const part of ['claude-unity', '確認待ち', 'SymphonyKillChord', '⎇ feat/sync', '#42', '30分',
  '<code>assets/scripts/audio</code>', '（全体）', 'data-agent-release="claude-20261209-a1b2"', '連絡（1）'])
  assert(html.includes(part), `missing ${part}`);
assert(!html.includes('<b>IBeatSync'), 'notes from agents are escaped');
assert(html.includes('&lt;b&gt;IBeatSync'));
console.log('agents panel tests passed');
// The notes stay open across a repaint (#355 review).
const snap = { agents: [], notices: [{ from_agent: 'a', project: 'P', message: 'm' }] };
assert(renderAgents(snap, now, true).includes('<details class="agent-notes" open>'));
assert(!renderAgents(snap, now, false).includes(' open>'));
console.log('agents panel notes state tests passed');
