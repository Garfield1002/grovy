// Calls waiting for your OK. When a grant says `ask` (~/.config/grovy/grants.json, or a session's own, see
// docs/DESIGN.md "Commands"), grovyd holds the call and this shows it: who asks, the command and what it names, with
// Allow (that one call only) and Deny. Unanswered, the call is refused when its caller stops waiting.
//
// A built-in extension (window.grovy only, like your own custom.js). Turning it off doesn't stop the asks: they then
// wait unanswered (`grovy ask list` / `grovy ask answer ID allow` from your own terminal still work).
grovy.extension("asks", grovy => {
  const {h} = grovy;
  const shown = new Set();   // asks already put in front of you (a dismissed one stays in ⚙ → Waiting for your OK)
  let pending = [];

  grovy.css(`
    .ask-what { font-weight:650; margin:4px 0 8px; overflow-wrap:anywhere; }
    .ask-args { font:12px ui-monospace, monospace; background:var(--card); border:1px solid var(--line);
                border-radius:8px; padding:8px; max-height:40vh; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; }
    .ask-why { opacity:.7; font-size:13px; margin:6px 0 12px; overflow-wrap:anywhere; }
    .ask-row { display:flex; gap:8px; margin-top:12px; }
  `);

  async function load() {
    try { pending = await grovy.call("ask.list"); }
    catch (e) { pending = []; return; }
    const fresh = pending.find(a => !shown.has(a.id));
    if (fresh) show(fresh);
  }

  function card(a) {
    const target = (a.resources || []).map(r => r[1]).join(", ");
    const allow = h("button", {class: "btn allow"}, "Allow once"), deny = h("button", {class: "btn deny"}, "Deny");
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
      h("div", {}, String(a.who), " asks to run"),
      h("div", {class: "ask-what"}, String(a.command), target ? ` (${target})` : ""),
      h("pre", {class: "ask-args"}, JSON.stringify(a.args || {}, null, 2)),
      h("div", {class: "ask-why"}, "A grant says to ask: ", String(a.why || "")),
      h("div", {class: "ask-row"}, deny, allow));
  }

  function show(a) {
    shown.add(a.id);
    grovy.sheet(card(a));
  }

  grovy.menu("Waiting for your OK", () => {
    const a = pending[0];
    if (a) show(a); else grovy.say("Nothing is waiting for your OK.");
  }, {where: "both", section: "Session", sub: "Calls a grant holds until you answer", when: () => pending.length > 0});

  grovy.on("event", m => { if (m.ask) load(); });
  grovy.on("route", () => load());   // the stream may have dropped one while the phone slept
  load();
}, {about: "Asks you on the phone before running a call a grant holds for your OK"});
