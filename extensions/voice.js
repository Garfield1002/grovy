// Voice mode: talk to Claude hands-free. ⋯ → Voice mode in a session: grovy listens, shows what it hears, and sends
// when you end with the word "send". It then waits for Claude (with a short spoken cue now and then about what Claude
// is doing), reads the reply aloud and listens again. Requests for permission and Claude's questions are read out,
// but they are answered with a tap, never by voice: a misheard "yes" must not approve anything.
//
// Spoken commands, said on their own: "more" (the rest of a long reply), "repeat", "scratch that" (clear what was
// heard), "voice off". Recognition and speech are the browser's (Web Speech API): on Chrome the audio goes to Google,
// on Safari to Apple. It needs HTTPS, and only works while grovy is open on screen.
//
// A built-in extension that uses only window.grovy. To turn it off: grovy.disable("voice") in custom.js.
grovy.extension("voice", grovy => {
  const {h} = grovy;
  const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  const synth = window.speechSynthesis;
  const can = !!(window.isSecureContext && Rec && synth && window.SpeechSynthesisUtterance);
  const lang = navigator.language || "en-US";

  grovy.css(`
.voicebar { margin:0 0 8px; padding:10px 12px; border:1px solid var(--line); border-radius:14px; background:var(--card); }
.voicebar[hidden] { display:none; }
.voicebar .vtop { display:flex; align-items:center; gap:8px; font-weight:650; font-size:14px; }
.voicebar .vdot { width:10px; height:10px; border-radius:50%; background:var(--mut); flex:none; }
.voicebar.listen .vdot { background:var(--bad); animation:vpulse 1.2s ease-in-out infinite; }
.voicebar.speak .vdot { background:var(--ok); } .voicebar.wait .vdot { background:var(--busy); }
@keyframes vpulse { 50% { opacity:.35; } }
.voicebar .vheard { margin:6px 0 0; font-size:15px; white-space:pre-wrap; overflow-wrap:anywhere; }
.voicebar .vheard i { color:var(--mut); }
.voicebar .vheard:empty { display:none; }
.voicebar .vbtns { display:flex; gap:8px; margin-top:8px; flex-wrap:wrap; }
.voicebar .vbtns:empty { display:none; }`);

  // ------------------------------------------------------------------ text to speech
  const WIDGET_SAY = {chart: "a chart", stats: "some figures", progress: "a progress bar", checklist: "a checklist",
                      choices: "some choices", form: "a form", image: "an image", diagram: "a diagram"};
  const TOOL_SAY = {Bash: "running a command", Read: "reading files", Grep: "searching the code", Glob: "looking for files",
    Edit: "editing", MultiEdit: "editing", Write: "writing a file", NotebookEdit: "editing a notebook",
    WebSearch: "searching the web", WebFetch: "reading a web page", Task: "handing work to a helper",
    Agent: "handing work to a helper", TodoWrite: "planning", Skill: "using a skill"};
  const basename = p => p.replace(/\/+$/, "").split("/").pop();

  // A reply's markdown as something worth hearing: what only makes sense on screen is named, not read.
  // Claude's text is untrusted and can be long: it is capped, and every pattern is bounded so none is slow on it.
  const MAX_SPEAK = 20000;
  function speakable(text) {
    let t = String(text || "").replace(/\r/g, "");
    if (t.length > MAX_SPEAK) t = t.slice(0, MAX_SPEAK) + "\n\n(The rest is on screen.)";
    t = t.replace(/```widget[^\n]*\n([\s\S]*?)(?:```|$)/g, (_, body) => {
      let what = "a widget";
      try { const s = JSON.parse(body); if (s && typeof s.type === "string") what = WIDGET_SAY[s.type] || what; } catch (e) {}
      return `\n\n(There's ${what} on screen.)\n\n`;
    });
    t = t.replace(/```[^\n]*\n[\s\S]*?(?:```|$)/g, "\n\n(There's code on screen.)\n\n");
    t = t.replace(/(^|\n)(?:[ \t]*\|.*(?:\n|$))+/g, "$1\n(There's a table on screen.)\n\n");
    t = t.replace(/\$\$[\s\S]{0,3000}?\$\$|\\\[[\s\S]{0,3000}?\\\]/g, " (a formula) ");
    t = t.replace(/\\\(([^\n]{0,300}?)\\\)|\$(?=[^\s$])([^$\n]{0,300}?[^\s$\\])\$(?![\w$({])/g, (all, a, b) => {
      const tex = a != null ? a : b;
      return /^[A-Za-z0-9]{1,3}$/.test(tex) ? tex : "a formula";
    });
    t = t.replace(/!\[([^\]\n]{0,200})\]\([^)\s]{0,1000}\)/g, (_, alt) => alt ? `(image: ${alt})` : "(an image)");
    t = t.replace(/\[([^\]\n]{1,200})\]\([^)\s]{0,1000}\)/g, "$1");
    t = t.replace(/<?\bhttps?:\/\/([^\/\s)>]+)[^\s)>]*>?/g, (_, host) => "a link to " + host.replace(/^www\./, ""));
    t = t.replace(/`([^`\n]{1,300})`/g, (_, c) => c.length > 40 ? "some code" : c);
    t = t.replace(/(^|[\s("'])((?:~|\.{1,2})?\/[\w.@+-][\w.@+\/-]{0,300})/g, (_, pre, path) => pre + basename(path));
    t = t.replace(/(?<![\w.\/-])(?:[\w.-]{1,100}\/){1,30}([\w-]{1,100}\.[A-Za-z0-9]{1,6})\b/g, "$1");
    t = t.replace(/(?<![\w-])([\w-]{1,100}\.[A-Za-z][A-Za-z0-9]{0,5}):(\d+)(?::\d+)?\b/g, "$1 line $2");
    t = t.replace(/\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b/g, "a commit");
    t = t.replace(/^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$/gm, "");
    t = t.replace(/^[ \t]*#{1,6}[ \t]+([^\n]*)/gm, (_, x) => (x = x.trim(), /[.!?:]$/.test(x) ? x : x + "."));
    t = t.replace(/^[ \t]*>[ \t]?/gm, "");
    t = t.replace(/^[ \t]*(?:[-*+]|\d+[.)])[ \t]+/gm, "");
    t = t.replace(/(\*\*|__)(?=\S)([^\n]{0,300}?\S)\1/g, "$2").replace(/~~(?=\S)([^\n]{0,300}?\S)~~/g, "$1");
    t = t.replace(/(^|[^\w*])\*(?=\S)([^*\n]{0,300}?\S)\*(?!\w)/g, "$1$2").replace(/(^|[^\w])_(?=\S)([^_\n]{0,300}?\S)_(?!\w)/g, "$1$2");
    t = t.replace(/\s*[→⇒]\s*/g, ", then ").replace(/\s+·\s+/g, ", ").replace(/≈\s*/g, "about ").replace(/\s*[—–]\s*/g, ", ");
    // paragraphs: a line break inside one ends a sentence (list items, headings)
    const paras = t.split(/\n[ \t]*\n/).map(p => p.split("\n").map(l => l.trim()).filter(Boolean)
      .map(l => /[.!?:;,)]$/.test(l) ? l : l + ".").join(" ").replace(/\s+/g, " ").trim()).filter(Boolean);
    return paras.filter((p, i) => !(p.startsWith("(There's") && p === paras[i - 1]));
  }
  // Paragraphs in portions of a few hundred characters: the first is read, "more" reads the next.
  function portions(paras, size = 450) {
    const out = [];
    let cur = "";
    for (let p of paras) {
      while (p.length > size * 1.5) {   // one very long paragraph: cut it at a sentence end
        const cut = p.slice(0, size).search(/[.!?]\s[^.!?]*$/);
        const at = cut > size / 3 ? cut + 1 : size;
        if (cur) { out.push(cur); cur = ""; }
        out.push(p.slice(0, at).trim()); p = p.slice(at).trim();
      }
      if (cur && cur.length + p.length > size) { out.push(cur); cur = ""; }
      cur = cur ? cur + " " + p : p;
    }
    if (cur) out.push(cur);
    return out;
  }
  // Utterances of at most ~200 characters: some browsers cut off or stall on long ones.
  function utterances(text) {
    const out = [];
    for (const s of text.match(/[^.!?]+(?:[.!?]+|$)\s*/g) || [text]) {
      for (let x = s; x; ) {
        const piece = x.length <= 200 ? x : x.slice(0, 200).replace(/\s+\S*$/, "") || x.slice(0, 200);
        if (out.length && (out[out.length - 1] + piece).length <= 200) out[out.length - 1] += piece; else out.push(piece);
        x = x.slice(piece.length);
      }
    }
    return out.map(s => s.trim()).filter(Boolean);
  }

  // Spoken commands, on their own (punctuation and case ignored), and the word that sends what came before it.
  const COMMANDS = {more: ["more", "read more", "go on", "keep reading", "continue reading", "tell me more"],
                    repeat: ["repeat", "repeat that", "say that again", "again"],
                    clear: ["scratch that", "cancel", "start over", "clear that"],
                    end: ["voice off", "stop voice", "end voice", "stop voice mode", "exit voice mode", "stop listening"]};
  const bare = s => s.toLowerCase().replace(/[^\p{L}\p{N}' ]+/gu, " ").replace(/\s+/g, " ").trim();
  function parse(heard) {
    const b = bare(heard);
    for (const [cmd, says] of Object.entries(COMMANDS)) if (says.includes(b)) return {cmd};
    if (/(?:^|\s)scratch that$/.test(b)) return {cmd: "clear"};
    const m = /^([\s\S]*?)[\s,.;:!?-]*\bsend(?:\s+it)?[\s.!?]*$/i.exec(heard);
    if (m) return {cmd: "send", text: m[1].trim()};
    return null;
  }

  // ------------------------------------------------------------------ state
  let mode = "off";          // off · listen · wait (for Claude) · speak · paused (until a tap)
  let session = null;        // the session voice mode was turned on in
  let heard = "", interim = "", note = "";
  let newestId = {};         // session -> id of its newest event seen (kept even when off)
  let after = 0;             // replies newer than this event id are read out
  let told = new Set();      // requests already read out
  let pages = [], said = "";  // what "more" reads next / what "repeat" says
  let lastCue = "", cueAt = 0, sentAt = 0, lastState = null;
  let ac = null, wake = null;
  let sending = null, unsent = "";   // a "send" that can still be taken back: its timer, and what was heard with it
  let held = null;                    // a reply that came while paused: read when Talk is tapped

  const dot = h("span", {class: "vdot"}), status = h("span", {}), heardEl = h("div", {class: "vheard"}),
        btns = h("div", {class: "vbtns"});
  const bar = h("div", {class: "voicebar", hidden: "", role: "status", "aria-live": "polite"},
    h("div", {class: "vtop"}, dot, status), heardEl, btns);
  grovy.slot("composer").append(bar);
  const btn = (label, run, cls = "") => h("button", {class: "chip " + cls, onclick: run}, label);

  function draw() {
    bar.hidden = mode === "off";
    bar.className = "voicebar " + mode;
    status.textContent = note || {listen: "Listening: end with “send”", wait: "Waiting for Claude…",
      speak: "Reading the reply", paused: "Voice mode paused"}[mode] || "";
    heardEl.replaceChildren(...(heard ? [heard] : []), ...(interim ? [(heard ? " " : ""), h("i", {}, interim)] : []));
    const b = [];
    if (mode === "listen" && heard) b.push(btn("Send", () => sendHeard(heard)), btn("Clear", () => { forget(); draw(); }));
    if (mode === "speak") b.push(btn("Skip", () => { hush(); afterSpeech(); }));
    if (mode === "paused" || mode === "wait") b.push(btn(held ? "Talk (hear the reply)" : "Talk", talk));
    if (mode === "listen") b.push(btn("Pause", () => pause("")));
    b.push(btn("End", () => end()));
    btns.replaceChildren(...b);
  }

  // Short tones (no words) for "listening" and "sent", so they can't be mistaken for Claude.
  function tone(freqs) {
    if (!ac) return;
    try {
      let t = ac.currentTime;
      for (const f of freqs) {
        const o = ac.createOscillator(), g = ac.createGain();
        o.frequency.value = f;
        g.gain.setValueAtTime(0.0001, t);
        g.gain.exponentialRampToValueAtTime(0.12, t + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.14);
        o.connect(g); g.connect(ac.destination);
        o.start(t); o.stop(t + 0.15);
        t += 0.11;
      }
    } catch (e) { /* no tones: voice mode still works */ }
  }
  async function keepAwake() {   // the screen must stay on: a locked phone stops listening
    try { if (!wake && navigator.wakeLock && document.visibilityState === "visible") wake = await navigator.wakeLock.request("screen"); }
    catch (e) { wake = null; }
    if (wake && mode === "off") { try { wake.release(); } catch (e) {} wake = null; }   // ended while it was asked for
    const lock = wake;
    if (lock) lock.addEventListener?.("release", () => { if (wake === lock) wake = null; });
  }

  // ------------------------------------------------------------------ listening
  let rec = null, startedAt = 0, quickEnds = 0, blocked = null, used = 0, lastFinal = "";
  function startRec() {
    if (rec) return;
    const r = new Rec();
    r.continuous = true; r.interimResults = true; r.lang = lang;
    r.onresult = ev => {
      if (rec !== r) return;
      let live = "";
      // A final result is used once (some browsers send it again), and Chrome on Android repeats the earlier
      // finals at the start of each new one: only what's new is added.
      for (let i = Math.max(ev.resultIndex, used); i < ev.results.length; i++) {
        const res = ev.results[i], t = res[0].transcript;
        if (!res.isFinal) { live += t; continue; }
        used = i + 1;
        // only a whole-word prefix that something follows ("no" then "nothing else" is two finals)
        const rest = t.slice(lastFinal.length);
        const fresh = lastFinal && t.length > lastFinal.length && t.toLowerCase().startsWith(lastFinal.toLowerCase()) &&
          /^[\s,.;:!?]/.test(rest) ? rest : t;
        lastFinal = t;
        if (fresh.trim()) heardFinal(fresh);
        if (rec !== r) return;
      }
      interim = live.trim();
      if (sending && interim) armSend();   // still talking: wait for the end of it
      draw();
    };
    r.onerror = ev => { if (ev.error === "not-allowed" || ev.error === "service-not-allowed" || ev.error === "audio-capture") blocked = ev.error; };
    r.onend = () => {
      if (rec !== r) return;
      rec = null; interim = "";
      if (mode !== "listen") return;
      if (blocked) return pause(blocked === "audio-capture" ? "No microphone found." : micHelp());
      // Browsers end recognition after a silence: start again, unless it keeps ending at once
      quickEnds = Date.now() - startedAt < 1500 ? quickEnds + 1 : 0;
      if (quickEnds >= 3) return pause("Listening keeps stopping: tap Talk to try again.");
      startRec();
    };
    rec = r; startedAt = Date.now(); blocked = null; used = 0; lastFinal = "";
    try { r.start(); } catch (e) { rec = null; pause("Tap Talk to listen."); }
  }
  function stopRec() {
    if (sending) { clearTimeout(sending); sending = null; note = ""; }   // heard keeps the message, without "send"
    const r = rec;
    rec = null; interim = "";
    if (r) try { r.abort(); } catch (e) { /* already stopped */ }
  }
  const micHelp = () => /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.maxTouchPoints > 1 && /Macintosh/.test(navigator.userAgent))
    ? "The microphone or speech recognition isn't allowed. On iPhone: Settings → Apps → Safari → Microphone, and " +
      "Settings → General → Keyboard → Enable Dictation. Then tap Talk."
    : "The microphone isn't allowed for grovy: allow it in the browser's site settings, then tap Talk.";

  function listen() {
    if (mode === "off") return;
    mode = "listen"; note = ""; interim = "";
    draw();
    tone([660, 880]);
    startRec();
  }
  // A "send" is sent after 1.2s with no more speech, so one said mid-sentence can still be taken back: heard shows
  // the message without it, and gets it back (unsent) if more words follow.
  function forget() {   // what was heard is dropped, a pending "send" with it
    clearTimeout(sending); sending = null; unsent = heard = ""; note = "";
  }
  function armSend() {
    clearTimeout(sending);
    sending = setTimeout(() => { sending = null; if (mode === "listen" && heard) sendHeard(heard); }, 1200);
  }
  function heardFinal(t) {
    if (sending) { clearTimeout(sending); sending = null; note = ""; heard = unsent; }   // you went on talking
    heard = (heard + " " + t).replace(/\s+/g, " ").trim();
    const c = parse(heard);
    if (!c) return draw();
    if (c.cmd === "send") {
      if (!c.text) { heard = ""; return draw(); }
      unsent = heard; heard = c.text; note = "Sending…";
      armSend();
      return draw();
    }
    heard = "";
    if (c.cmd === "end") return end();
    if (c.cmd === "clear") { forget(); tone([440]); return draw(); }
    if (c.cmd === "repeat") return said ? say(said, listen) : draw();
    if (c.cmd === "more") return pages.length ? readPage(listen) : say("That was all of it.", listen);
  }

  // ------------------------------------------------------------------ sending and waiting
  async function sendHeard(text) {
    stopRec();
    heard = ""; mode = "wait"; note = "Sending…"; sentAt = Date.now(); lastCue = ""; cueAt = 0;
    draw();
    tone([880, 660]);
    try {
      const ok = await grovy.send(text);
      if (mode !== "wait") return;
      note = ""; draw();
      if (!ok) say("That wasn't sent.", listen);
    } catch (e) {
      if (mode === "wait") say("Couldn't send it: " + e.message, listen);
    }
  }
  function cue(s) {   // now and then, a few words about what Claude is doing
    const m = /^ran (\S+)/.exec(s.activity || "");
    const what = m ? TOOL_SAY[m[1]] || "working" : null;
    const now = Date.now();
    if (!what || what === lastCue || now - cueAt < 12000 || now - sentAt < 6000 || speaking) return;
    lastCue = what; cueAt = now;
    say(what[0].toUpperCase() + what.slice(1) + ".", null, true);
  }
  function announce(p) {   // read a request out: it is answered on screen
    let text;
    const inp = p.tool_input || {};
    if (p.kind === "question") {
      const qs = Array.isArray(inp.questions) ? inp.questions : [];
      text = qs.map(q => q.question + (Array.isArray(q.options) && q.options.length
        ? " The options: " + q.options.map(o => o && o.label).filter(Boolean).join("; ") + "." : "")).join(" ") +
        " Tap your answer on screen.";
      text = "Claude asks: " + text;
    } else {
      const what = p.tool_name === "Bash" ? "run a command" + (inp.description ? ": " + inp.description : "")
        : /^(Edit|MultiEdit|Write|NotebookEdit)$/.test(p.tool_name) && inp.file_path ? "change " + basename(String(inp.file_path))
        : "use " + p.tool_name;
      text = `Claude wants to ${what}. Tap Allow or Deny on screen.`;
    }
    mode = "wait"; stopRec();
    say(speakable(text).join(" "), null);
  }

  // ------------------------------------------------------------------ speaking
  let speaking = null;   // the current speech: {then, cue}
  // Stop talking. speaking goes first: cancel() ends the current utterance, and that must not start the next one.
  function hush() { speaking = null; synth.cancel(); }
  function say(text, then, isCue = false) {
    stopRec();
    const parts = utterances(text);
    const me = {then, cue: isCue};
    hush();
    speaking = me;
    if (!isCue) { mode = "speak"; said = text; }
    note = ""; draw();
    let i = 0, guard = null, current = null;
    const next = () => {
      clearTimeout(guard);
      if (speaking !== me) return;
      if (i >= parts.length) { speaking = null; return afterSpeech(me); }
      const u = current = new SpeechSynthesisUtterance(parts[i]);
      u.lang = lang;
      u.onend = u.onerror = () => { if (current === u) { current = null; next(); } };   // only this one's end counts
      guard = setTimeout(() => {   // a browser that never says it finished: stop it, so the mic can't hear it
        if (current !== u) return;
        current = null; synth.cancel(); next();
      }, 4000 + parts[i].length * 110);
      i++;
      synth.speak(u);
    };
    next();
  }
  function afterSpeech(me) {
    if (mode === "off" || mode === "paused") return;
    const then = me && me.then;
    if (me && me.cue) return;   // a cue: still waiting
    if (then) return then();
    // a request was read out, or a reply was skipped: wait for Claude if it is busy, listen if it's ready
    if (lastState && lastState.accepts_input) listen(); else { mode = "wait"; draw(); }
  }
  function readPage(then = null) {   // then null: afterwards, listen if Claude is ready, or wait for it
    const page = pages.shift();
    say(page + (pages.length ? " … Say “more” to hear the rest." : ""), then);
  }
  function reply(e) {
    const text = e.type === "StopFailure" ? "Claude stopped with an error: " + (e.data.error || "unknown error") + "."
      : e.data.last_assistant_message || "";
    pages = portions(speakable(text));
    if (!pages.length) pages = ["Claude finished, with nothing to read out."];
    readPage();
  }

  // ------------------------------------------------------------------ following the session
  grovy.on("update", (s, d) => {
    if (d && d.lastEventId > (newestId[s.name] || 0)) newestId[s.name] = d.lastEventId;
    if (mode === "off" || s.name !== session || !d) return;   // the events are only copied while voice mode is on
    lastState = s;
    let newest = null;
    for (const e of d.events) if ((e.type === "Stop" || e.type === "StopFailure") && (!newest || e.id > newest.id)) newest = e;
    if (newest && newest.id > after) {
      after = newest.id;
      if (mode !== "paused") return reply(newest);
      held = newest; return draw();   // paused (by you, or in the background): the mic stays off until Talk
    }
    if (mode === "paused" || speaking && !speaking.cue) return;   // a request waits until the reply has been read
    for (const p of d ? d.permissions : [])
      if (p.status === "pending" && !told.has(p.id)) { told.add(p.id); return announce(p); }
    if (mode !== "wait") return;
    if (s.state === "exited" || s.state === "error")
      return pause(s.state === "exited" ? "The session has exited." : "Claude hit an error.", true);
    if (s.state === "needs_input" && !s.pending_permissions)
      return pause(s.kind === "sdk" ? "Claude is waiting for something that isn't shown here." : "Claude is waiting on a dialog in the terminal.", true);
    if (s.state === "unknown") return pause("Claude's state is unknown. Tap Talk when it's ready.", true);
    if (s.state === "working") return cue(s);
    // ready, with nothing queued, a while after sending: no reply is coming (the message failed, or was a command
    // that gives none)
    if (s.accepts_input && !s.queued_prompts && Date.now() - sentAt > 4000 && !speaking) listen();
  });
  function talk() {   // the Talk button: a reply that came while paused first, then listen
    hush();
    if (held) { const e = held; held = null; return reply(e); }
    listen();
  }

  function pause(why, aloud = false) {
    stopRec();
    mode = "paused"; note = why ? why : ""; interim = "";
    draw();
    hush();
    if (aloud && why) {   // said, and then still paused
      const me = speaking = {then: null, cue: true};
      const u = new SpeechSynthesisUtterance(why);
      u.lang = lang; u.onend = u.onerror = () => { if (speaking === me) speaking = null; };
      synth.speak(u);
    }
  }
  function end() {
    stopRec();
    hush();
    mode = "off"; held = null; session = null; heard = interim = note = ""; pages = [];
    if (wake) { try { wake.release(); } catch (e) {} wake = null; }
    draw();
  }
  function start() {   // runs in the tap itself: iPhone allows the microphone, speech and sound only from one
    if (!can) return grovy.say(!window.isSecureContext
      ? "Voice mode needs grovy over HTTPS. On the computer: grovy tls init, then install its certificate on this device."
      : "This browser can't recognise speech (Firefox can't, for one): use Safari or Chrome.");
    if (mode !== "off" && session === grovy.session) return end();
    end();
    session = grovy.session;
    lastState = grovy.state;
    after = newestId[session] || 0;   // only replies from now on
    told = new Set();
    try { ac = ac || new (window.AudioContext || window.webkitAudioContext)(); ac.resume?.(); } catch (e) { ac = null; }
    const unlock = new SpeechSynthesisUtterance(" ");   // speaking once in the tap lets later speech through
    unlock.volume = 0; synth.speak(unlock);
    keepAwake();
    mode = "wait";
    if (lastState && lastState.accepts_input) listen(); else draw();
  }

  document.addEventListener("visibilitychange", () => {
    if (mode === "off") return;
    if (document.visibilityState === "hidden") pause("Paused while grovy was in the background: tap Talk.");
    else keepAwake();
  });
  grovy.on("route", name => { if (mode !== "off" && name !== session) end(); });
  grovy.menu("Voice mode", start, {section: "Conversation", sub: "Hands-free: talk, say “send”, hear the reply",
                                   when: s => !!s && s.state !== "exited"});
}, {about: "⋯ → Voice mode: talk to Claude and hear the replies"});
