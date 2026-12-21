// 会話モード (#89): while it is on, this window listens with Edge's built-in speech recognition
// (Web Speech API; the audio goes to Microsoft's speech service), and sends what you said as an
// ordinary chat message once you stop talking. Es's voice comes out of Windows, not this page, so
// the browser cannot cancel it: a recognised line that matches what Es is saying is dropped as an
// echo; anything else is you, and stops Es's reading (#44). Nothing is recorded or kept.
(() => {
  // How long a pause ends what you are saying (#116, config listen_silence_ms / listen_incomplete_ms):
  // longer when the words so far stop in the middle of a sentence (「〜を」「〜とかの」「〜けど」).
  let timing = { silence: 1200, incomplete: 3000, confidence: 0.5, wake_delay: 1500, wake_idle: 60000 };
  const ECHO_SECS = 8;       // Es's lines this recent can come back through the mic
  const MAX_FAILS = 3;       // give up after this many network errors in a row
  const STALL_MS = 20000;    // a session with no result, end or error for this long is reopened (#168)

  // ---- pure helpers (tests/test_listen.js) --------------------------------------------
  const norm = (s) => String(s || "").normalize("NFKC").toLowerCase()
    .replace(/[\s、。，．,.!！?？・「」『』（）()…ー〜~"'“”]/g, "");
  const grams = (s) => { const out = new Set(); for (let i = 0; i < s.length - 1; i++) out.add(s.slice(i, i + 2)); return out; };

  // Whether `heard` is Es's own voice picked up by the mic: most of its character pairs appear in
  // a line Es is speaking or has just spoken. Recognition may write words differently (kana or
  // kanji), so this is an overlap, not an exact match.
  function isEcho(heard, esLines) {
    const h = norm(heard);
    if (!h) return true;
    for (const line of esLines || []) {
      const l = norm(line);
      if (!l) continue;
      // A short answer ("いく" to "次、いく？") is yours unless it is the whole line.
      if (h.length < 4) { if (h === l) return true; continue; }
      if (l.includes(h)) return true;
      const hg = grams(h);
      if (!hg.size) continue;
      const lg = grams(l);
      let hit = 0;
      hg.forEach((g) => { if (lg.has(g)) hit++; });
      if (hit / hg.size >= 0.5) return true;
    }
    return false;
  }

  // The words of one recognition result list: what is final so far and what is still changing.
  function words(results, from) {
    let final = "", interim = "";
    for (let i = from; i < results.length; i++) {
      const t = results[i][0].transcript;
      if (results[i].isFinal) final += t; else interim += t;
    }
    return { final, interim };
  }

  // How sure the recogniser was of what it wrote (#174): the mean of the final results' confidence,
  // weighted by their length. Games and videos in the room come out as odd sentences with a low value.
  // A result with no value (0 or missing; some engines give none) does not count; none at all is null.
  function sureness(parts) {
    let sum = 0, chars = 0;
    for (const [text, conf] of parts || []) {
      const n = String(text || "").trim().length;
      if (!n || !(conf > 0)) continue;
      sum += conf * n; chars += n;
    }
    return chars ? sum / chars : null;
  }
  const unsure = (parts, min = timing.confidence) => { const c = sureness(parts); return c !== null && c < (min || 0); };

  // Particles and connectives a sentence does not end with. 「〜して」「〜なの」 can end a request or a
  // question, so て and a lone の are not on the list.
  const MIDWAY = /(?:[をがにはでとへもや]|って|から|けど|けれど|けども|とか|とかの|ので|のに|たら|ば|し|ながら|[、,])$/;
  function silenceFor(text, t = timing) {
    const s = String(text || "").trim().replace(/[。.．\s]+$/, "");
    return s && MIDWAY.test(s) ? t.incomplete : t.silence;
  }

  // Words the app knows that the recogniser hears wrong (#118). Fixed before sending, never by the model:
  // a table of exact mishearings (config listen_corrections, word -> what was heard), and 「S」 as Es's
  // name only when it stands alone as a name (「おいS」「Sが」), not in 「Sサイズ」「Sランク」.
  let corrections = {};
  // Called (「おいS」「ねえS、」) or the subject of what follows (「Sが」「Sって」「Sさん」).
  const ES_CALLED = /(^|[^A-Za-z0-9Ａ-Ｚａ-ｚ０-９])(おい|ねえ|ねぇ|ねー)\s*[SＳ](?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９])/g;
  const ES_NAME = /(^|[^A-Za-z0-9Ａ-Ｚａ-ｚ０-９])(?<!より|か|と|や|・|・)[SＳ](?=\s*(?:が|って|さん|ちゃん|に聞|は(?:どう|なんで|何|今))|、?聞こえ)/g;
  function fixHeard(text, table = corrections) {
    let out = String(text || "");
    for (const [word, heard] of Object.entries(table || {})) {
      for (const h of heard || []) {
        if (!h) continue;
        const at = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        out = out.replace(new RegExp(at(h) + "(?![0-9０-９])", "g"), word);
      }
    }
    out = out.replace(ES_CALLED, (m, before, call) => `${before}${call}Es`);
    return out.replace(ES_NAME, (m, before) => `${before}Es`);
  }

// Speech in the microphone's level (#168): above the room's noise for 150 ms starts a stretch, 600 ms
  // below ends it. feed(db, now) returns the stretch {from, to, peak, floor} when it ends, else null.
  const LONGEST = 12000;  // ms; speech stretches are shorter
  function makeVad() {
    let floor = -60, loud = 0, still = 0, from = 0, peak = -100;
    return {
      feed(db, now) {
        const speaking = db > floor + 12 && db > -55;
        if (!from) floor = Math.min(-20, 0.98 * floor + 0.02 * db);  // the room's level while nobody speaks
        if (speaking) { loud++; still = 0; peak = Math.max(peak, db); } else { still++; if (!from) loud = 0; }
        if (!from && loud >= 3) from = now - 150;
        // Music from the speakers (BGM) is not speech: a stretch longer than this becomes the room's level.
        if (from && now - from > LONGEST) { floor = Math.min(-20, db - 3); from = 0; loud = 0; still = 0; peak = -100; return null; }
        if (from && still >= 12) {
          const out = { from: Math.round(from), to: Math.round(now - 600), peak: Math.round(peak), floor: Math.round(floor) };
          from = 0; loud = 0; peak = -100;
          return out;
        }
        return null;
      },
    };
  }

  // Wake word (#338, MIC-2): 2-stage matching (strict alone, tolerant after callout prefix)
  // + one-shot separation ('Es、今日の予定は？') + maxAlternatives rescue.
  const WAKE_PREFIX = "(?:ねえねえ|ねぇねぇ|ねえ|ねぇ|ねー|おい|ちょっと|あの|もしもし|なあ|なぁ)";
  const WAKE_CORE_STRICT = "(?:es|えす|エス|s|いーえす|イーエス|えっす|エッス|えーす|エース)";
  const WAKE_CORE_CALLED = "(?:es|えす|エス|s|いーえす|イーエス|えっす|エッス|えーす|エース|です|デス|いえす|イエス|いぇす|イェス|あす|明日|あした|やす|ヤス)";
  const WAKE_RE = new RegExp(`^(?:${WAKE_PREFIX})?${WAKE_CORE_STRICT}(?:さん|ちゃん)?$`);
  const WAKE_CALLED_RE = new RegExp(`^${WAKE_PREFIX}${WAKE_CORE_CALLED}(?:さん|ちゃん)?$`);
  const WAKE_ONESHOT_RE = new RegExp(
    `^\\s*(?:(?:${WAKE_PREFIX}\\s*)?${WAKE_CORE_STRICT}|${WAKE_PREFIX}\\s*${WAKE_CORE_CALLED})(?:さん|ちゃん)?[\\s、,，。．!！?？:：]+(.+?)\\s*$`,
    "i"
  );
  const wakeNorm = (s) => String(s || "").normalize("NFKC").toLowerCase()
    .replace(/[\s、。，．,.!！?？・「」『』（）()…〜~"'“”]/g, "");
  function isWakeCall(text) {
    const n = wakeNorm(text);
    return !!n && (WAKE_RE.test(n) || WAKE_CALLED_RE.test(n));
  }
  function splitWakeOneshot(text) {
    const s = String(text || "").trim();
    const m = WAKE_ONESHOT_RE.exec(s);
    return m ? m[1].trim() : "";
  }
  function pickWakeCandidate(results, from) {
    // Inspect up to 3 alternatives per result segment to rescue 'Es'/'エス'/'S' when alt 0 misheard it.
    const segs = [];
    for (let i = from; i < results.length; i++) segs.push(results[i]);
    if (!segs.length) return { text: "", oneshot: "", wake: false };
    const primary = segs.map((s) => s[0]?.transcript || "").join("").trim();
    const primaryOneshot = splitWakeOneshot(primary);
    if (primaryOneshot) return { text: primary, oneshot: primaryOneshot, wake: true };
    if (isWakeCall(primary)) return { text: primary, oneshot: "", wake: true };
    const last = segs[segs.length - 1];
    const altCount = Math.min(3, last.length || 0);
    for (let a = 1; a < altCount; a++) {
      const alt = String(last[a]?.transcript || "").trim();
      if (!alt) continue;
      const os = splitWakeOneshot(alt);
      if (os) return { text: alt, oneshot: os, wake: true };
      if (isWakeCall(alt)) return { text: alt, oneshot: "", wake: true };
    }
    return { text: primary, oneshot: "", wake: false };
  }

  function formatMeter(inputDb, floorDb, vadActive) {
    if (typeof inputDb !== "number" || !Number.isFinite(inputDb)) return "";
    const f = typeof floorDb === "number" && Number.isFinite(floorDb) ? ` (床 ${Math.round(floorDb)}dB)` : "";
    return `🎙 ${Math.round(inputDb)}dB${f}${vadActive ? " ●" : ""}`;
  }

  if (typeof module !== "undefined") { module.exports = { isEcho, words, norm, silenceFor, fixHeard, makeVad, sureness, unsure, isWakeCall, splitWakeOneshot, pickWakeCandidate, formatMeter }; return; }

  // ---- the page -----------------------------------------------------------------------
  const $ = (s) => document.querySelector(s);
  const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  const channel = "BroadcastChannel" in window ? new BroadcastChannel("es-listen") : null;
  let rec = null, on = false, mode = "off", wakePref = false;
  let speechBackend = "edge", localPoll = null, localReady = false, micsKey = "";
  let heard = "", timer = null, restart = null, epoch = 0;
  let wakeTimer = null, wakeClear = null, idleTimer = null;
  let parts = [];  // [final text, confidence] of what is being said, for sureness (#174)
  let fails = 0, barged = false, checking = false;
  // The microphone Edge listens with (#93): the Windows default input device, named by the track the
  // permission check opened. Shown only on this screen; never stored or sent.
  let mic = "", lastHeard = 0, quiet = null;
  // Edge's recognition sometimes goes silent without ending (#168): the screen kept saying 「聞いています…」
  // and nothing was sent. lastSign is the last sign of life of the current session.
  let lastSign = 0, stallWatch = null;
  // While the user speaks, the cats listen (#279): the small one here, and the desktop one through the server
  // (it shows when this window is minimised). At most one report a second.
  let petPing = 0;
  function catsListen() {
    window.Es?.hearing?.();
    if (Date.now() - petPing < 1000) return;
    petPing = Date.now();
    post("/api/pet/hearing", {}).catch(() => {});
  }
  const QUIET_MS = 20000;  // nothing recognised for this long: point at the Windows input device

  async function post(path, body) {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", "X-EsAgent": "1" }, body: JSON.stringify(body || {}) });
    if (!r.ok) throw new Error(r.statusText);
    return r.json();
  }
  async function esLines() {
    try { return (await (await fetch("/api/voice")).json()).recent || []; } catch { return []; }
  }

  function show(state, text = "") {
    const btn = $("#listen");
    const active = on && mode === "active";
    btn.classList.toggle("on", active);
    btn.setAttribute("aria-pressed", active ? "true" : "false");
    btn.textContent = active ? "会話モード：オン" : "会話モード";
    const wbtn = $("#wake");
    if (wbtn && wbtn !== $("#listen-line") && wbtn !== btn) {
      wbtn.classList.toggle("on", wakePref);
      wbtn.setAttribute("aria-pressed", wakePref ? "true" : "false");
      wbtn.textContent = wakePref ? (mode === "wake" ? "Es 待機中" : "Es 待機：オン") : "Es 待機";
    }
    const bbtn = $("#speech-backend");
    if (bbtn && bbtn !== $("#listen-line") && bbtn !== btn && bbtn !== wbtn) {
      bbtn.classList.toggle("on", speechBackend === "local");
      bbtn.textContent = speechBackend === "local" ? "音声: ローカル" : "音声: Edge";
    }
    const line = $("#listen-line");
    line.hidden = !on && !state && !text;  // a reason the mode stopped stays visible
    const which = on && /^(?:聞いています|「Es」待機中)/.test(state) ? `（マイク：${mic || "不明"}）` : "";
    line.textContent = text ? `${state}${text}` : state + which;
  }

  function resetIdle() {
    clearTimeout(idleTimer);
    idleTimer = null;
    if (!on || mode !== "active" || !wakePref) return;
    const ms = Number(timing.wake_idle) || 0;
    if (ms <= 0) return;
    const turn = epoch;
    idleTimer = setTimeout(() => {
      if (!on || turn !== epoch || mode !== "active" || !wakePref || heard || timer) return;
      mode = "wake";
      playCue("/static/audio/sleep.wav");
      show("「Es」待機中…");
    }, ms);
  }

  const WAKE_CUES = [
    ["/static/audio/wake_1.wav", "なあに？"],
    ["/static/audio/wake_2.wav", "ん？"],
    ["/static/audio/wake_3.wav", "呼んだ？"],
  ];
  let inputMaskUntil = 0;
  const wakeEchoes = [];
  function playCue(url) {
    try {
      if (typeof Audio !== "undefined") { const a = new Audio(url); a.play?.().catch?.(() => {}); return true; }
    } catch {}
    return false;
  }
  function recentWakeEchoes() {
    const cutoff = Date.now() - 6000;
    return wakeEchoes.filter((x) => x.at >= cutoff).map((x) => x.text);
  }

  function cancelWakePending(reason = "") {
    if (!wakeTimer) return;
    clearTimeout(wakeTimer);
    wakeTimer = null;
    if (on && mode === "wake") show(reason ? `「Es」待機中…（${reason}）` : "「Es」待機中…");
  }

  async function confirmWake(turn) {
    wakeTimer = null;
    const text = heard.trim(), said = parts;
    heard = ""; parts = [];
    if (!on || turn !== epoch || mode !== "wake") return;
    if (!isWakeCall(text)) return show("「Es」待機中…");
    if (unsure(said)) return show("「Es」待機中…");
    if (isEcho(text, [...(await esLines()), ...recentWakeEchoes()])) return;
    if (!on || turn !== epoch || mode !== "wake") return;
    mode = "active";
    barged = false;
    const [cueUrl, cueText] = WAKE_CUES[Math.floor(Math.random() * WAKE_CUES.length)];
    if (playCue(cueUrl)) inputMaskUntil = Date.now() + 400;
    wakeEchoes.push({ at: Date.now(), text: cueText });
    note("wake", "es");
    window.Es?.say?.(cueText, { ms: 2500 });
    show("聞いています…");
    resetIdle();
  }

  function watchQuiet(turn) {
    clearTimeout(quiet);
    quiet = setTimeout(() => {
      if (!on || turn !== epoch) return;
      if (mode === "active" && Date.now() - lastHeard >= QUIET_MS && !heard) {
        show("聞いています…");
        $("#listen-line").textContent += " 何も聞き取れていません。Windows の既定の入力デバイス（設定 → システム → サウンド → 入力）が話しているマイクか確認してください。";
      }
      watchQuiet(turn);
    }, QUIET_MS);
  }

  // What the recogniser did (start, end, error kind, reopen), without any words, to the server log, so a
  // stop can be explained afterwards (#168).
  function note(event, detail = "") {
    post("/api/listen/log", { event, detail }).catch(() => {});
    dlog("note", { event: event + (detail ? ":" + detail : "") });
  }

  // The ear (#168): Edge's recogniser sometimes stops hearing without ending or reporting an error; in a
  // test 8 sentences in a row got no result. The page also reads the same microphone's level with Web
  // Audio, locally; when speech was heard and the recogniser gave nothing for it, the session is reopened.
  // No audio and no words are kept or sent. With ?listen-diag the times are logged (data/listen-diag.jsonl).
  const DIAG = typeof location !== "undefined" && /[?&]listen-diag\b/.test(location.search || "");
  const DEAF_MS = 2500;  // after a stretch of speech ends, this long without a result means a deaf session
  let ear = null;
  function dlog(kind, extra = {}) {
    if (!DIAG) return;
    post("/api/listen/diag", { kind, t: Math.round(performance.now()), ...extra }).catch(() => {});
  }
  async function startEar(turn) {
    if (ear || !window.AudioContext || !navigator.mediaDevices?.getUserMedia) return;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (!on || turn !== epoch) { stream.getTracks().forEach((t) => t.stop()); return; }
    const ctx = new AudioContext();
    const an = ctx.createAnalyser();
    an.fftSize = 2048;
    ctx.createMediaStreamSource(stream).connect(an);
    const buf = new Float32Array(an.fftSize), vad = makeVad();
    ear = { stream, ctx, timer: setInterval(() => {
      an.getFloatTimeDomainData(buf);
      let sum = 0;
      for (const v of buf) sum += v * v;
      const stretch = vad.feed(10 * Math.log10(sum / buf.length + 1e-12), performance.now());
      if (!stretch) return;
      dlog("voice", stretch);
      const since = Date.now() - (performance.now() - stretch.from);  // the stretch's start on Date's clock
      setTimeout(() => {
        if (!on || turn !== epoch || !rec || heard || timer || lastHeard >= since) return;
        note("deaf");
        const r = rec; rec = null;
        r.onend = r.onresult = r.onerror = null;
        try { r.abort(); } catch {}
        start(true);
      }, DEAF_MS);
    }, 50) };
  }
  function stopEar() {
    if (!ear) return;
    clearInterval(ear.timer);
    ear.stream.getTracks().forEach((t) => t.stop());
    ear.ctx.close?.().catch?.(() => {});
    ear = null;
  }

  function watchStall(turn) {
    clearTimeout(stallWatch);
    stallWatch = setTimeout(() => {
      if (!on || turn !== epoch) return;
      // Not while words are being put together: only an idle session that stopped answering.
      if (rec && !heard && !timer && Date.now() - lastSign >= STALL_MS) {
        note("stall");
        const r = rec; rec = null;
        r.onend = r.onresult = r.onerror = null;
        try { r.abort(); } catch {}
        start(true);
      }
      watchStall(turn);
    }, STALL_MS);
  }

  async function heardSome(text) {
    // The first non-echo words of what you are saying stop Es's reading (barge-in).
    if (barged || checking || !text.trim()) return;
    checking = true;  // results keep arriving while Es's lines are fetched
    const turn = epoch;
    try {
      if (isEcho(text, await esLines())) return;
    } finally {
      if (turn === epoch) checking = false;
    }
    if (!on || turn !== epoch) return;
    barged = true;
    post("/api/voice/stop").catch(() => {});
  }

  async function finish() {
    timer = null;
    const text = heard.trim(), said = parts;
    heard = ""; parts = []; barged = false;
    if (!on) return;
    if (!text) return show("聞いています…");
    if (unsure(said)) {  // probably not you: a game or a video near the mic (#174)
      const c = sureness(said);
      note("unsure", c.toFixed(2));
      dlog("unsure", { chars: text.length, confidence: Math.round(c * 100) / 100 });
      return show("聞き取れなかったので送っていません：", `「${text}」（もう一度話すか、入力欄に書いてね）`);
    }
    const turn = epoch;
    const echo = isEcho(text, await esLines());
    if (!on || turn !== epoch) return;
    if (echo) { dlog("echo", { chars: text.length }); return show("聞いています…（Es の声は送りません）"); }
    dlog("sent", { chars: text.length });
    const fixed = fixHeard(text);
    show("送信：", fixed === text ? text : `${fixed}（聞き取り「${text}」を直しました）`);
    window.EsHooks?.send?.(fixed, null, { via: "voice" });
    resetIdle();
    setTimeout(() => on && turn === epoch && mode === "active" && show("聞いています…"), 1500);
  }

  function retry() {
    if (!on || restart !== null) return;
    const turn = epoch;
    restart = setTimeout(() => {
      restart = null;
      if (on && turn === epoch) { note("restart", fails ? "after-errors" : ""); start(); }
    }, fails ? 1000 * fails : 250);
  }

  function start(quietly = false) {  // quietly: a stalled session reopened in the background (#168)
    if (!Rec) {
      on = false;
      return show("この画面では音声認識を使えません（Edge で開いてください）");
    }
    const turn = epoch;
    let r, done = 0; // results belong to this recognition session, starting at index zero
    const current = () => on && turn === epoch && rec === r;
    try { r = new Rec(); } catch { return startFailed(); }
    rec = r;
    r.lang = "ja-JP";
    r.continuous = true;
    r.interimResults = true;
    r.maxAlternatives = 3;
    r.onresult = (e) => {
      if (!current()) return;
      if (Date.now() < inputMaskUntil) return;
      fails = 0;
      lastHeard = lastSign = Date.now();
      const wakeCand = mode === "wake" ? pickWakeCandidate(e.results, done) : null;
      const w = words(e.results, done);
      dlog("result", { final: !!w.final, chars: (w.final + w.interim).length });
      let sawFinal = false;
      for (let i = done; i < e.results.length; i++) {
        if (!e.results[i].isFinal) continue;
        sawFinal = true;
        parts.push([e.results[i][0].transcript, e.results[i][0].confidence]);
        done = i + 1;
      }
      heard += w.final;
      const now = (heard + w.interim).trim();
      if (!now) return;
      if (mode === "wake") {
        clearTimeout(wakeClear);
        if (wakeCand?.oneshot && sawFinal) {
          cancelWakePending();
          mode = "active";
          barged = false;
          heard = wakeCand.oneshot;
          parts = [];
          note("wake", "oneshot");
          finish();
          return;
        }
        if (wakeCand?.wake && !wakeCand.oneshot) {
          if (wakeCand.text && wakeCand.text !== now) heard = wakeCand.text;
          if (!wakeTimer) {
            const delay = Math.max(300, Number(timing.wake_delay) || 1500);
            show("「Es」を検知… ", `${(delay / 1000).toFixed(1)} 秒後に会話モードにします（別の言葉が続くとキャンセル）`);
            wakeTimer = setTimeout(() => confirmWake(turn), delay);
          }
        } else if (!wakeCand?.oneshot) {
          // Another word followed "Es" or unrelated speech was heard: cancel pending wake to avoid false trigger.
          cancelWakePending("別の言葉が続いたためキャンセル");
          wakeClear = setTimeout(() => {
            if (current() && mode === "wake" && !wakeTimer) { heard = ""; parts = []; show("「Es」待機中…"); }
          }, 800);
        }
        return;
      }
      show("認識中：", now);
      catsListen();
      heardSome(now);
      resetIdle();
      clearTimeout(timer);
      timer = setTimeout(finish, silenceFor(now));
    };
    r.onerror = (e) => {
      dlog("error", { error: e.error });
      if (!current()) return;
      lastSign = Date.now();
      if (e.error !== "no-speech") note("error", e.error);
      if (e.error === "not-allowed" || e.error === "service-not-allowed") {
        stop(); return show("マイクが許可されていません。Edge の設定（Cookie とサイトのアクセス許可 → マイク）で 127.0.0.1 を許可してください");
      }
      if (e.error === "audio-capture") { stop(); return show("マイクが見つかりません"); }
      if (e.error === "network" && ++fails >= MAX_FAILS) { stop(); return show("音声認識のサービスにつながりません"); }
      if (!["no-speech", "aborted", "network"].includes(e.error)) show(`音声認識のエラー（${e.error}）`);
    };
    r.onend = () => {  // Every restart gets a fresh session and result cursor.
      dlog("end");
      if (!current()) return;
      rec = null;
      retry();
    };
    lastSign = Date.now();
    dlog("start");
    try { r.start(); } catch { note("start-failed"); return startFailed(); }
    if (current() && !quietly) show(mode === "wake" ? "「Es」待機中…" : "聞いています…");
  }

  function startFailed() {
    if (rec) { const r = rec; rec = null; try { r.abort(); } catch {} }
    if (++fails >= MAX_FAILS) { stop(); return show("音声認識を開始できません。会話モードをもう一度オンにしてください"); }
    show("音声認識を再開しています…");
    retry();
  }

  function stop() {
    on = false;
    mode = "off";
    epoch++;
    clearTimeout(restart); restart = null;
    clearTimeout(timer); timer = null; heard = ""; parts = [];
    clearTimeout(wakeTimer); wakeTimer = null;
    clearTimeout(wakeClear); wakeClear = null;
    clearTimeout(idleTimer); idleTimer = null;
    clearTimeout(quiet); quiet = null;
    clearTimeout(stallWatch); stallWatch = null;
    stopEar();
    barged = false; checking = false;
    if (rec) { const r = rec; rec = null; r.onend = null; try { r.abort(); } catch {} }
    show("");
  }

  // Edge's speech recognition never asks for the microphone itself: without permission it just
  // fails with "not-allowed". Asking through getUserMedia shows the prompt; the stream is closed
  // at once, since recognition opens the microphone on its own.
  async function askMic() {
    mic = "";
    if (!navigator.mediaDevices?.getUserMedia) return "";
    try {
      const s = await navigator.mediaDevices.getUserMedia({ audio: true });
      mic = (s.getAudioTracks?.()[0]?.label || "").trim();  // the default input device
      s.getTracks().forEach((t) => t.stop());
      return "";
    } catch (e) {
      return e.name === "NotFoundError" ? "マイクが見つかりません"
        : "マイクが許可されていません。Edge の設定（Cookie とサイトのアクセス許可 → マイク）で 127.0.0.1 を許可してください";
    }
  }

  async function startMode(targetMode) {
    on = true; mode = targetMode; fails = 0;
    const turn = ++epoch;
    channel?.postMessage("on");  // only one window listens
    fetch("/api/voice").then(r => r.json()).then(v => {
      if (v.listen) { timing = { ...timing, ...v.listen }; corrections = v.listen.corrections || {}; }
    }).catch(() => {});
    show("マイクの許可を確認しています…");
    const problem = await askMic();
    if (!on || turn !== epoch) return;  // turned off or restarted while permission was pending
    if (problem) { stop(); return show(problem); }
    lastHeard = Date.now();
    note("on", targetMode === "wake" ? "wake" : "");
    startEar(turn).catch((e) => dlog("diag-error", { error: String(e.name || e) }));
    watchQuiet(turn);
    watchStall(turn);
    start();
    if (mode === "active") resetIdle();
  }

  function renderMics(st) {
    const sel = $("#speech-mic");
    if (!sel || sel === $("#listen-line") || sel === $("#listen")) return;
    const isLocal = speechBackend === "local";
    sel.hidden = !isLocal;
    if (!isLocal || !Array.isArray(st?.mics)) return;
    const key = st.mics.map((m) => `${m.id}:${m.name}`).join("|");
    if (key !== micsKey) {
      micsKey = key;
      sel.innerHTML = "";
      for (const m of st.mics) {
        const opt = document.createElement("option");
        opt.value = m.id < 0 ? "" : m.name;
        opt.textContent = m.name;
        sel.appendChild(opt);
      }
    }
    const want = st.mic_name || "";
    if (sel.value !== want) sel.value = want;
  }

  function applyLocalState(st) {
    if (!st || typeof st !== "object") return;
    speechBackend = st.backend === "local" ? "local" : "edge";
    localReady = !!st.ready;
    renderMics(st);
    if (speechBackend !== "local") {
      clearInterval(localPoll); localPoll = null;
      return;
    }
    mode = st.mode || "off";
    on = mode === "wake" || mode === "active";
    if (mode === "wake") wakePref = true;
    if (st.mic) mic = st.mic;
    const msg = st.error || st.status_line || (mode === "wake" ? "「Es」待機中…" : mode === "active" ? "聞いています…" : "");
    show(msg);
    if (on && !localPoll) {
      localPoll = setInterval(() => {
        fetch("/api/speech").then(r => r.json()).then(applyLocalState).catch(() => {});
      }, 1500);
    } else if (!on && localPoll) {
      clearInterval(localPoll); localPoll = null;
    }
  }

  async function setLocalMode(targetMode) {
    try {
      const st = await post("/api/speech", { backend: "local", mode: targetMode });
      applyLocalState(st);
    } catch {
      show("ローカル音声認識の切り替えに失敗しました");
    }
  }

  async function toggleBackend() {
    const next = speechBackend === "local" ? "edge" : "local";
    if (next === "local") {
      stop();  // stop Edge before switching to local
      const targetMode = wakePref ? "wake" : "off";
      await setLocalMode(targetMode);
    } else {
      clearInterval(localPoll); localPoll = null;
      try {
        const st = await post("/api/speech", { backend: "edge", mode: "off" });
        applyLocalState(st);
      } catch {}
      show("");
      if (wakePref && Rec) startMode("wake");
    }
  }

  async function toggle() {
    if (speechBackend === "local") {
      if (on && mode === "active") return setLocalMode(wakePref ? "wake" : "off");
      return setLocalMode("active");
    }
    if (on && mode === "active") {
      if (wakePref) {
        mode = "wake";
        clearTimeout(timer); timer = null; heard = ""; parts = [];
        clearTimeout(idleTimer); idleTimer = null;
        return show("「Es」待機中…");
      }
      return stop();
    }
    if (on && mode === "wake") {
      clearTimeout(wakeTimer); wakeTimer = null;
      clearTimeout(wakeClear); wakeClear = null;
      heard = ""; parts = [];
      mode = "active";
      show("聞いています…");
      resetIdle();
      return;
    }
    return startMode("active");
  }

  async function toggleWake() {
    wakePref = !wakePref;
    try { localStorage.setItem("es.wake", wakePref ? "1" : "0"); } catch {}
    if (speechBackend === "local") {
      if (wakePref) {
        if (!on) return setLocalMode("wake");
        return show("聞いています…");
      }
      if (on && mode === "wake") return setLocalMode("off");
      return show(on ? "聞いています…" : "");
    }
    if (wakePref) {
      if (!on) return startMode("wake");
      if (mode === "active") resetIdle();
      return show("聞いています…");
    }
    clearTimeout(wakeTimer); wakeTimer = null;
    clearTimeout(wakeClear); wakeClear = null;
    clearTimeout(idleTimer); idleTimer = null;
    if (on && mode === "wake") return stop();
    show(on ? "聞いています…" : "");
  }

  channel && (channel.onmessage = (e) => { if (e.data === "on" && on) { note("off", "other-window"); stop(); } });
  // Back in front with the mode on but no session (a restart was held back while hidden): start again.
  document.addEventListener?.("visibilitychange", () => {
    // A restart timer held back while hidden is replaced by starting now.
    if (document.visibilityState === "visible" && speechBackend === "edge" && on && !rec) { clearTimeout(restart); restart = null; note("restart", "visible"); start(); }
  });
  window.EsListen = {
    init() {
      $("#listen").onclick = toggle;
      const wbtn = $("#wake");
      if (wbtn && wbtn !== $("#listen-line") && wbtn !== $("#listen")) {
        wbtn.onclick = toggleWake;
        if (!Rec) wbtn.title = "この画面では Edge 音声認識を使えません（ローカル切替は利用可能）";
      }
      const bbtn = $("#speech-backend");
      if (bbtn && bbtn !== $("#listen-line") && bbtn !== $("#listen") && bbtn !== wbtn) {
        bbtn.onclick = toggleBackend;
      }
      const msel = $("#speech-mic");
      if (msel && msel !== $("#listen-line") && msel !== $("#listen") && msel !== wbtn && msel !== bbtn) {
        msel.onchange = async () => {
          try {
            const st = await post("/api/speech", { mic_name: msel.value });
            applyLocalState(st);
          } catch {
            show("マイクの切り替えに失敗しました");
          }
        };
      }
      if (!Rec) $("#listen").title = "この画面では Edge 音声認識を使えません（ローカル切替は利用可能）";
      try { wakePref = typeof localStorage !== "undefined" && localStorage.getItem("es.wake") === "1"; } catch {}
      show("");
      fetch("/api/speech").then(r => r.json()).then((st) => {
        applyLocalState(st);
        if (speechBackend === "edge" && wakePref && Rec && !on) startMode("wake");
      }).catch(() => {
        if (wakePref && Rec && !on) startMode("wake");
      });
    },
  };
})();
