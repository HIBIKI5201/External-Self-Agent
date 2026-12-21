// 会話モード (#89): telling Es's own voice (heard through the mic) from the user's words.
const assert = require('node:assert/strict');
const { isEcho, words, silenceFor, fixHeard, makeVad, sureness, unsure, isWakeCall, splitWakeOneshot, pickWakeCandidate } = require('../esagent/static/listen.js');

const es = ['今は手をつけるべきタスクがありません。新しくやりたいことがあれば教えてください。'];

// Es's line coming back through the mic, written a little differently by the recogniser.
assert.equal(isEcho('今は手を付けるべきタスクがありません 新しくやりたいことがあれば教えてください', es), true);
assert.equal(isEcho('今は手を', es), true);                       // a partial result while she speaks
assert.equal(isEcho('タスクがありません', es), true);
// The user's own words, even when they share a few with Es's line.
assert.equal(isEcho('明日の予定を教えて', es), false);
assert.equal(isEcho('洗濯をタスクに追加して', es), false);
// Short answers to a question are the user's, unless they are the whole line.
assert.equal(isEcho('いく', ['休憩おわり。次、いく？']), false);
assert.equal(isEcho('うん', ['うん。']), true);
assert.equal(isEcho('はい', []), false);
assert.equal(isEcho('', es), true);                                 // nothing heard: nothing to send

// Final and still-changing words of a result list, from the first result not yet used.
const r = (t, f) => Object.assign([{ transcript: t }], { isFinal: f });
assert.deepEqual(words([r('洗濯を', true), r('追加', false)], 0), { final: '洗濯を', interim: '追加' });
assert.deepEqual(words([r('洗濯を', true), r('追加して', true)], 1), { final: '追加して', interim: '' });

// A pause in the middle of a sentence waits longer before sending (#116).
const t = { silence: 1200, incomplete: 3000 };
for (const s of ['君が言ってくれた。', '明日の予定を教えて', 'ちょっと見て', 'それってなんなの？', '']) assert.equal(silenceFor(s, t), 1200, s);
for (const s of ['をたとき、とかの。', 'チャット。と。', 'ゲームの話をするときに', '資料を', '思ったんだけど', '言ってくれたから、']) assert.equal(silenceFor(s, t), 3000, s);

// Known words the recogniser hears wrong are fixed before sending; ordinary words are not (#118).
const table = { Warframe: ['ウォーフレーム', '四フレーム', '五フレーム'] };
for (const [heard, sent] of [['五フレームの週課やる', 'Warframeの週課やる'], ['ウォーフレームしよう', 'Warframeしよう'],
  ['おいS聞こえる？', 'おいEs聞こえる？'], ['Sが考えてる時', 'Esが考えてる時'], ['ねえS、今日どう？', 'ねえEs、今日どう？']]) {
  assert.equal(fixHeard(heard, table), sent, heard);
}
for (const s of ['四つ買った', '五個ある', 'Sサイズの服', 'Sランクとった', 'ESの提出', 'これはS', 'MよりSがいい', '5フレームずれる']) {
  assert.equal(fixHeard(s, table), s, s);
}

// #168: speech in the microphone level, the signal that the recogniser should have heard something.
const vad = makeVad(); const found = []; let ms = 0;
const feed = (db, n) => { for (let i = 0; i < n; i++) { ms += 50; const out = vad.feed(db, ms); if (out) found.push(out); } };
feed(-56, 60);            // 3 s of room noise
feed(-36, 20);            // 1 s of speech
feed(-56, 20);            // quiet again
feed(-50, 40);            // a little louder noise: not speech
assert.equal(found.length, 1, JSON.stringify(found));
assert.ok(found[0].from >= 2900 && found[0].from <= 3100 && found[0].to >= 3900 && found[0].to <= 4100, JSON.stringify(found));
feed(-38, 2); feed(-56, 20);  // a click shorter than 150 ms
assert.equal(found.length, 1, 'a short click is not speech');
// Music playing for minutes is background, not one endless stretch; speech over it is still found.
const music = makeVad(); const heardOver = []; let mt = 0;
const play = (db, n) => { for (let i = 0; i < n; i++) { mt += 50; const out = music.feed(db, mt); if (out) heardOver.push(out); } };
play(-56, 60); play(-30, 600);   // 30 s of BGM
assert.equal(heardOver.length, 0, 'BGM is not speech');
play(-12, 20); play(-30, 20);    // a sentence over the music
assert.equal(heardOver.length, 1, JSON.stringify(heardOver));

// Run the actual page code with browser events and a deterministic clock.
// #174: a game or a video near the mic comes out as an odd sentence with a low confidence.
assert.equal(sureness([]), null);
assert.equal(sureness([['こんにちは', 0], ['', 0.9]]), null, 'no value (0) is unknown, not low');
assert.ok(Math.abs(sureness([['あいう', 0.9], ['え', 0.1]]) - 0.7) < 1e-9, 'weighted by length');
assert.equal(unsure([['お客様どうぞご紹介', 0.31]], 0.5), true);
assert.equal(unsure([['洗濯をタスクに追加して', 0.88]], 0.5), false);
assert.equal(unsure([['洗濯を', 0]], 0.5), false, 'an engine without confidence still sends');
assert.equal(unsure([['お客様', 0.2]], 0), false, 'threshold 0 turns the check off');

const vm = require('node:vm');
const fs = require('node:fs');
function page(startErrors = 0) {
  let time = 0, id = 0;
  const jobs = new Map(), sessions = [], sent = [], posts = [];
  const button = { classList: { toggle() {} }, setAttribute() {} };
  const wakeButton = { classList: { toggle() {} }, setAttribute() {} };
  const line = {};
  class Recognition {
    constructor() { sessions.push(this); }
    start() { if (startErrors-- > 0) throw new Error('start failed'); }
    abort() { this.aborted = true; }
    result(text) { this.onresult?.({ results: [r(text, true)] }); }
  }
  const window = { SpeechRecognition: Recognition, EsHooks: { send: text => sent.push(text) } };
  const docEvents = {};
  const context = { window, navigator: {}, document: { querySelector: s => s === '#listen' ? button : s === '#wake' ? wakeButton : line,
      visibilityState: 'visible', addEventListener: (name, fn) => { docEvents[name] = fn; } },
    fetch: async (path, options) => { if (options) posts.push(path); return { ok: true, json: async () => ({ recent: [] }) }; },
    setTimeout: (fn, delay) => { jobs.set(++id, { fn, at: time + delay }); return id; },
    clearTimeout: key => jobs.delete(key) };
  vm.runInNewContext(fs.readFileSync(require.resolve('../esagent/static/listen.js'), 'utf8'), context);
  window.EsListen.init();
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
  const tick = async ms => {
    const end = time + ms;
    while (true) {
      const next = [...jobs].filter(([, job]) => job.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      jobs.delete(next[0]); time = next[1].at; next[1].fn(); await flush();
    }
    time = end; await flush();
  };
  return { sessions, sent, posts, line, button, wakeButton, context, flush, tick, docEvents,
    toggle: () => button.onclick(), toggleWake: () => wakeButton.onclick() };
}
async function lifecycle() {
  const p = page(); await p.toggle();
  p.sessions[0].result('最初の発言'); await p.tick(1200);
  assert.deepEqual(p.sent, ['最初の発言']);
  p.sessions[0].onend(); await p.tick(250);
  p.sessions.at(-1).result('再開後の発言'); await p.tick(1200);
  assert.deepEqual(p.sent, ['最初の発言', '再開後の発言'], 'first result of a new session must be consumed');

  const old = p.sessions.at(-1), stale = old.onresult;
  old.onend(); await p.toggle(); await p.toggle();
  const count = p.sessions.length;
  stale({ results: [r('古い発言', true)] });
  await p.tick(1500);
  assert.equal(p.sessions.length, count, 'old restart must not create another listener');
  assert.equal(p.sent.includes('古い発言'), false);

  const failing = page(3); await failing.toggle(); await failing.tick(10000);
  assert.equal(failing.button.textContent, '会話モード');
  assert.match(failing.line.textContent, /開始できません/);
  const recover = page(1); await recover.toggle(); await recover.tick(1000);
  recover.sessions.at(-1).result('回復した発言'); await recover.tick(1200);
  assert.deepEqual(recover.sent, ['回復した発言']);

  // Permission and echo checks can complete after the user turns the mode off.
  const q = page(); let permission;
  q.context.navigator.mediaDevices = { getUserMedia: () => new Promise(resolve => { permission = resolve; }) };
  const pending = q.toggle(); await q.toggle();
  permission({ getTracks: () => [] }); await pending;
  assert.equal(q.sessions.length, 0);
  const race = page(), permits = [];
  race.context.navigator.mediaDevices = { getUserMedia: () => new Promise(resolve => permits.push(resolve)) };
  const first = race.toggle(); await race.toggle(); const second = race.toggle();
  permits[0]({ getTracks: () => [] }); await first;
  assert.equal(race.sessions.length, 0, 'old permission must not start the new mode');
  permits[1]({ getTracks: () => [] }); await second;
  assert.equal(race.sessions.length, 1);
  const asyncPage = page(); await asyncPage.toggle(); const voices = [];
  asyncPage.context.fetch = (path, options) => {
    if (options) { asyncPage.posts.push(path); return Promise.resolve({ ok: true, json: async () => ({}) }); }
    return new Promise(resolve => voices.push(() => resolve({ json: async () => ({ recent: [] }) })));
  };
  asyncPage.sessions[0].result('送らない発言'); await asyncPage.tick(1200);
  await asyncPage.toggle(); voices.forEach(resolve => resolve()); await asyncPage.flush();
  assert.deepEqual(asyncPage.sent, []);
  assert.deepEqual(asyncPage.posts.filter(p => p === '/api/voice/stop'), [], 'stopped mode must not interrupt Es after a delayed echo check');
  // Thinking aloud: a sentence that stops midway is not sent after the usual pause (#116).
  const slow = page(); await slow.toggle();
  slow.sessions[0].result('君が言ってくれたことを'); await slow.tick(1500);
  assert.deepEqual(slow.sent, [], 'a midway pause must not send yet');
  slow.sessions[0].onresult({ results: [r('君が言ってくれたことを', true), r('覚えておきたい', true)] }); await slow.tick(1200);
  assert.deepEqual(slow.sent, ['君が言ってくれたことを覚えておきたい']);
  // The microphone in use is named on the status line, and a long silence points at Windows (#93).
  const m = page(); let now = 0;
  m.context.Date = { now: () => now };
  m.context.navigator.mediaDevices = { getUserMedia: async () => ({
    getAudioTracks: () => [{ label: 'HyperX QuadCast' }], getTracks: () => [{ stop() {} }] }) };
  await m.toggle();
  assert.match(m.line.textContent, /聞いています…（マイク：HyperX QuadCast）/);
  now = 25000; await m.tick(20000);
  assert.match(m.line.textContent, /既定の入力デバイス/);
  const unnamed = page();
  unnamed.context.navigator.mediaDevices = { getUserMedia: async () => ({ getAudioTracks: () => [{ label: '' }], getTracks: () => [] }) };
  await unnamed.toggle();
  assert.match(unnamed.line.textContent, /マイク：不明/);
  // #168: a session that goes silent without ending is reopened; words being put together are not cut.
  const stuck = page(); let clock = 0;
  stuck.context.Date = { now: () => clock };
  await stuck.toggle();
  assert.equal(stuck.sessions.length, 1);
  clock = 21000; await stuck.tick(20000);
  assert.equal(stuck.sessions.length, 2, 'a silent session must be reopened');
  assert.equal(stuck.sessions[0].aborted, true);
  assert.ok(stuck.posts.includes('/api/listen/log'), 'the stall is reported to the server log');
  stuck.sessions[1].result('今話して'); clock += 1000;
  stuck.sessions[1].onresult({ results: [{ 0: { transcript: 'いる途中' }, isFinal: false, length: 1 }] });
  clock += 25000; await stuck.tick(1000);
  assert.equal(stuck.sessions.length, 2, 'not while words are being put together');
  // A session that ended while the window was hidden starts again when it comes back.
  const hidden = page(); await hidden.toggle();
  hidden.context.setTimeout = () => 0;  // the restart is held back while hidden
  hidden.sessions[0].onend();
  assert.equal(hidden.sessions.length, 1);
  hidden.docEvents.visibilitychange();
  assert.equal(hidden.sessions.length, 2, 'back in front: listening again');
  // #174: a low-confidence line is not sent and says so; a sure one is sent as usual.
  const noisy = page(); await noisy.toggle();
  const sure = (t, c) => Object.assign([{ transcript: t, confidence: c }], { isFinal: true });
  noisy.sessions[0].onresult({ results: [sure('旅行したいんだお客様どうぞご紹介', 0.3)] }); await noisy.tick(1500);
  assert.deepEqual(noisy.sent, [], 'a low-confidence line must not be sent');
  assert.match(noisy.line.textContent, /聞き取れなかったので送っていません/);
  assert.ok(noisy.posts.includes('/api/listen/log'), 'the drop is noted in the server log');
  noisy.sessions[0].onresult({ results: [sure('旅行したいんだお客様どうぞご紹介', 0.3), sure('洗濯をタスクに追加して', 0.9)] });
  await noisy.tick(1500);
  assert.deepEqual(noisy.sent, ['洗濯をタスクに追加して'], 'the next sentence starts fresh');

  // #338: wake word ("Es") waits for delay before activating, cancels if another word follows, and returns to wake on idle.
  for (const ok of ['Es', 'Es。', 'エス', 'えす', 'ねえEs', 'おいエス', 'ちょっとEs', 'ねえS']) {
    assert.equal(isWakeCall(ok), true, ok);
  }
  for (const ng of ['ESの提出', 'エスプレッソ', 'Sサイズ', 'ですね', 'Es 今日の予定は？', '']) {
    assert.equal(isWakeCall(ng), false, ng);
  }
  const w = page();
  await w.toggleWake();
  assert.match(w.line.textContent, /「Es」待機中/);
  // False wake cancelled when another word follows within 1.5s
  w.sessions[0].onresult({ results: [r('エス', false)] });
  assert.match(w.line.textContent, /「Es」を検知/);
  await w.tick(500);
  w.sessions[0].onresult({ results: [r('エスプレッソ飲みたい', true)] });
  await w.tick(2000);
  assert.equal(w.button.textContent, '会話モード', 'must stay in wake standby when another word follows');
  assert.deepEqual(w.sent, [], 'standby must never send');
  // Standalone "Es" + 1.5s pause activates conversation mode, then sends speech, then returns to wake after idle
  w.sessions[0].onresult({ results: [r('エスプレッソ飲みたい', true), r('Es', true)] });
  await w.tick(1000);
  assert.equal(w.button.textContent, '会話モード', 'not active before delay');
  await w.tick(600);
  assert.equal(w.button.textContent, '会話モード：オン', 'active after 1.5s delay');
  w.sessions[0].onresult({ results: [r('エスプレッソ飲みたい', true), r('Es', true), r('今日の予定を教えて', true)] });
  await w.tick(1300);
  assert.deepEqual(w.sent, ['今日の予定を教えて']);
  await w.tick(60000);
  assert.equal(w.button.textContent, '会話モード', 'returns to wake standby after 60s idle');
  assert.match(w.line.textContent, /「Es」待機中/);

  // MIC-2: 2-stage wake correction, one-shot separation, and maxAlternatives=3 rescue
  for (const ok of ['イーエス', 'えっす', 'エース', 'ねえです', 'おいイエス', 'ねえ明日']) {
    assert.equal(isWakeCall(ok), true, ok);
  }
  for (const ng of ['です', '明日', 'イエス', 'ESの提出', 'エスプレッソ']) {
    assert.equal(isWakeCall(ng), false, ng);
  }
  assert.equal(splitWakeOneshot('Es、今日の予定は？'), '今日の予定は？');
  assert.equal(splitWakeOneshot('ねえです、タスク見せて'), 'タスク見せて');
  assert.equal(splitWakeOneshot('エスプレッソ飲みたい'), '');
  const altResult = Object.assign([{ transcript: 'です' }, { transcript: 'エス' }, { transcript: 'S' }], { isFinal: true });
  const picked = pickWakeCandidate([altResult], 0);
  assert.equal(picked.wake, true);
  assert.equal(picked.text, 'エス');
  assert.equal(w.sessions[0].maxAlternatives, 3, 'SpeechRecognition must set maxAlternatives=3');

  // MIC-3: dB meter formatting
  const { formatMeter } = require('../esagent/static/listen.js');
  assert.equal(formatMeter(-34.2, -52.4, true), '🎙 -34dB (床 -52dB) ●');
  assert.equal(formatMeter(-60, -58, false), '🎙 -60dB (床 -58dB)');
  assert.equal(formatMeter(null, null, false), '');

  console.log('test_listen.js ok (echo + lifecycle + midway pause + microphone + stall + confidence + wake + mic2 + mic3)');
}
lifecycle().catch(error => { console.error(error); process.exitCode = 1; });
