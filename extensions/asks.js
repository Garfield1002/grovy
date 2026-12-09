// Calls waiting for your OK. When a grant says `ask` (~/.config/grovy/grants.json, or a session's own, see
// docs/DESIGN.md "Commands"), grovyd holds the call and this shows it: who asks, the command and what it names, with
// Allow (that one call only) and Deny. Unanswered, the call is refused when its caller stops waiting.
//
// A new ask never replaces a sheet you have open (it could swap the call under your thumb): it waits and shows once no
// sheet is open. One you dismissed stays counted in a small badge (hidden while a sheet is open). Allow only works a
// second after a card appears.
//
// A built-in extension (window.grovy only, like your own custom.js). Only the phone can answer (ask.answer is
// yours alone, and no terminal counts as you): turned off, asks wait unanswered until their callers give up.
grovy.extension("asks", grovy => {
  const {h} = grovy;
  const shown = new Set();   // asks already put in front of you (a dismissed one stays in the menu)
  let pending = [], card_ = null;   // card_: {id, el} of the last card put up (on screen while el is in the page)

  grovy.css(`
    .ask-what { font-weight:650; margin:4px 0 8px; overflow-wrap:anywhere; }
    .ask-args { font:12px ui-monospace, monospace; background:var(--card); border:1px solid var(--line);
                border-radius:8px; padding:8px; max-height:40vh; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; }
    .ask-why { opacity:.7; font-size:13px; margin:6px 0 12px; overflow-wrap:anywhere; }
    .ask-row { display:flex; gap:8px; margin-top:12px; }
    .ask-badge { position:fixed; right:12px; bottom:calc(84px + env(safe-area-inset-bottom)); z-index:39;
                 border-radius:999px; padding:8px 14px; font-weight:650; border:1px solid var(--line);
                 background:var(--card); box-shadow:0 2px 10px rgba(0,0,0,.2); }
  `);
  const badge = h("button", {class: "ask-badge", hidden: ""});
  badge.onclick = () => { const a = next() || pending[0]; if (a && !grovy.sheetOpen) show(a); };
  document.body.append(badge);

  const next = () => pending.find(a => !shown.has(a.id));
  // What the caller sent is untrusted: invisible and bidi characters (which can make text read as something else) are
  // shown as markers, ⟨U+202E⟩, and so are runs of blank lines or of spaces (which could push the part that matters out
  // of view below Allow), as on grovy's approval cards (index.html INVIS and vis: keep the two the same).
  const INVIS = /[\u00AD\u061C\u180E\u200B-\u200F\u202A-\u202E\u2060-\u2069\uFEFF]/g;
  const safe = t => String(t).replace(INVIS, c => "⟨U+" + c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0") + "⟩")
    .replace(/\n(?:[ \t]*\n){3,}/g, m => `\n⟨${m.split("\n").length - 2} blank lines⟩\n`)
    .replace(/(?<=\S)[ \t]{40,}/g, m => `⟨${m.length} spaces⟩`);
  // One argument a line (a function as its twig text, grovylib/asks.py): those naming the target first, then the
  // short ones, then the long or many-line ones, so what it acts on and its name stay in view above a long function.
  function argText(a) {
    const args = a.args && typeof a.args === "object" ? a.args : {}, keys = Object.keys(args);
    const fns = Array.isArray(a.fns) ? a.fns : [];   // twig text: several lines on purpose; other text quoted when it
    // breaks lines, so it can't fake another argument's line
    const val = k => { const v = args[k];
      if (typeof v === "string") return fns.includes(k) || !/[\n\r\u0085\u2028\u2029]/.test(v) ? v : JSON.stringify(v);
      const one = JSON.stringify(v); return one.length > 60 ? JSON.stringify(v, null, 2) : one; };
    const named = keys.filter(k => (a.resources || []).some(r => r[1] === args[k]));
    const long = k => val(k).length > 60 || val(k).includes("\n"), rest = keys.filter(k => !named.includes(k));
    return [...named, ...rest.filter(k => !long(k)), ...rest.filter(long)].map(k => safe(`${k}: ${val(k)}`)).join("\n");
  }

  function sync() {
    const up = card_ && card_.el.isConnected && grovy.sheetOpen ? card_.id : null;   // grovy empties a sheet it closes
    const waiting = pending.filter(a => a.id !== up).length;
    badge.hidden = !waiting || grovy.sheetOpen;   // under a sheet it would cover the sheet and do nothing
    badge.textContent = waiting + (waiting === 1 ? " call waits" : " calls wait") + " for your OK";
    const a = next();
    if (a && !grovy.sheetOpen) show(a);   // never over a sheet that is open, ours included
  }

  async function load() {
    try { pending = await grovy.call("ask.list"); }
    catch (e) { pending = []; }
    sync();
  }

  function card(a) {
    const target = (a.resources || []).map(r => r[1]).join(", ");
    const allow = h("button", {class: "btn allow", disabled: ""}, "Allow once"), deny = h("button", {class: "btn deny"}, "Deny");
    setTimeout(() => { if (!deny.disabled) allow.disabled = false; }, 1000);   // no tap meant for what was there before
    const done = async decision => {
      allow.disabled = deny.disabled = true;
      try { await grovy.call("ask.answer", {ask: a.id, decision}); }
      catch (e) { grovy.say("Couldn't answer: " + e.message); }
      grovy.closeSheet();
      load();
    };
    allow.onclick = () => done("allow");
    deny.onclick = () => done("deny");
    return h("div", {},
      h("h3", {}, "OK to run this?"),
      h("div", {}, safe(a.who), " asks to run"),
      h("div", {class: "ask-what"}, safe(a.command), target ? ` (${safe(target)})` : ""),
      h("pre", {class: "ask-args"}, argText(a)),
      a.note ? h("div", {class: "ask-why"}, safe(a.note)) : null,   // asked again: what changed since your OK
      h("div", {class: "ask-why"}, "A grant says to ask: ", safe(a.why || "")),
      h("div", {class: "ask-row"}, deny, allow));
  }

  function show(a) {
    shown.add(a.id);
    card_ = {id: a.id, el: card(a)};
    grovy.sheet(card_.el);
    sync();
  }

  grovy.menu("Waiting for your OK", () => {
    const a = next() || pending[0];
    if (a) show(a); else grovy.say("Nothing is waiting for your OK.");
  }, {where: "both", section: "Session", sub: "Calls a grant holds until you answer", when: () => pending.length > 0});

  grovy.on("event", m => { if (m.ask) load(); });
  grovy.on("route", () => load());   // the stream may have dropped one while the phone slept
  setInterval(() => { if (pending.length) sync(); }, 1000);   // a sheet closed: show what waited behind it
  load();
}, {about: "Asks you on the phone before running a call a grant holds for your OK"});
