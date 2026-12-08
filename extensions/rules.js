// ⚙ → Rules: the rules grovy runs for you and your sessions (rule.new; docs/DESIGN.md "Rules"). Each shows what it
// follows, its function, whether it is on (or paused, and why: a loop, too many runs, its maker gone), how often it
// ran, its last error, and its log; Pause / Resume and Remove act on it. A rule a session made was also announced
// by a notification when it was made.
//
// A built-in extension (window.grovy only, like your own custom.js): rule.list / rule.get / rule.set / rule.remove.
grovy.extension("rules", grovy => {
  const {h} = grovy;

  grovy.css(`
    .rule-card { border:1px solid var(--line); border-radius:10px; padding:10px; margin:8px 0; background:var(--card); }
    .rule-head { display:flex; gap:8px; align-items:baseline; justify-content:space-between; }
    .rule-name { font-weight:650; overflow-wrap:anywhere; }
    .rule-state { font-size:12px; border-radius:999px; padding:2px 8px; border:1px solid var(--line); white-space:nowrap; }
    .rule-state.on { color:var(--ok, #2a7); } .rule-state.paused, .rule-state.disabled { color:var(--warn, #c80); }
    .rule-code { font:12px ui-monospace, monospace; white-space:pre-wrap; overflow-wrap:anywhere; opacity:.85;
                 margin:6px 0; max-height:30vh; overflow:auto; }
    .rule-meta { font-size:12px; opacity:.7; overflow-wrap:anywhere; }
    .rule-row { display:flex; gap:8px; margin-top:8px; flex-wrap:wrap; }
    .rule-log { font:12px ui-monospace, monospace; white-space:pre-wrap; overflow-wrap:anywhere; }
    .rule-log > div { border-top:1px solid var(--line); padding:6px 0; }
  `);

  const when = t => t ? new Date(t * 1000).toLocaleString() : "never";
  const who = c => !c ? "?" : c.principal === "user" ? "you" : c.principal === "session" ? "session " + c.session
    : c.principal === "local" ? "a program on this computer"
    : String(c.principal || "?").startsWith("plugin:") ? "plugin " + c.principal.slice(7) : String(c.principal || "?");
  const source = s => s.stream ? "every " + s.stream : JSON.stringify(s.watch);

  async function act(fn, done) {
    try { await fn(); } catch (e) { grovy.say("Couldn't: " + e.message); }
    done();
  }

  function card(r, redraw) {
    const on = r.state === "on";
    const toggle = h("button", {class: "btn"}, on ? "Pause" : "Resume");
    toggle.onclick = () => act(() => grovy.call("rule.set", {rule: r.id, on: !on}), redraw);
    const del = h("button", {class: "btn deny"}, "Remove");
    del.onclick = async () => {
      if (await grovy.ask(`Remove rule ${r.name || r.id}?`, "Remove"))
        act(() => grovy.call("rule.remove", {rule: r.id}), redraw);
    };
    const log = h("button", {class: "btn"}, "Log");
    log.onclick = () => showLog(r);
    return h("div", {class: "rule-card"},
      h("div", {class: "rule-head"},
        h("span", {class: "rule-name"}, String(r.name || r.id)),
        h("span", {class: "rule-state " + r.state}, String(r.state))),
      ...(r.why ? [h("div", {class: "rule-meta"}, String(r.why))] : []),
      h("div", {class: "rule-meta"}, "follows ", source(r.source)),
      h("div", {class: "rule-code"}, String(r.fn)),
      h("div", {class: "rule-meta"}, `made by ${who(r.creator)} · ran ${r.runs} time${r.runs === 1 ? "" : "s"}, `
        + `last ${when(r.last_run)} · ${r.errors} error${r.errors === 1 ? "" : "s"}`),
      ...(r.last_error ? [h("div", {class: "rule-meta"}, "last error: ", String(r.last_error))] : []),
      ...(r.state === "disabled" ? [h("div", {class: "rule-row"}, del, log)] : [h("div", {class: "rule-row"}, toggle, del, log)]));
  }

  async function showLog(r) {
    let got;
    try { got = await grovy.call("rule.get", {rule: r.id, max: 100}); }
    catch (e) { return grovy.say("Couldn't read its log: " + e.message); }
    const recs = (got.log && got.log.records) || [];
    const line = x => {
      const {n, ts, kind, ...rest} = x;
      return h("div", {}, `#${n} ${when(ts)} ${kind}\n`, JSON.stringify(rest, null, 1));
    };
    grovy.sheet({pane: true}, h("h3", {}, "Log of ", String(r.name || r.id)),
      recs.length ? h("div", {class: "rule-log"}, ...recs.slice().reverse().map(line))
        : h("div", {class: "rule-meta"}, "Nothing yet."),
      h("div", {class: "rule-row"}, Object.assign(h("button", {class: "btn"}, "Back"), {onclick: open})));
  }

  async function open() {
    let list;
    try { list = await grovy.call("rule.list"); }
    catch (e) { return grovy.say("Couldn't list the rules: " + e.message); }
    grovy.sheet(h("h3", {}, "Rules"),
      h("div", {class: "rule-meta"}, "A rule follows a watch or the notifications and runs the commands its twig "
        + "returns, on its maker's authority. Sessions make them with grovy rule new."),
      ...(list.length ? list.map(r => card(r, open)) : [h("p", {}, "No rules.")]));
  }

  grovy.menu("Rules", open, {where: "home", sub: "Automations: what they follow, pause, remove, log"});
}, {about: "⚙ → Rules: see, pause, resume and remove the rules grovy runs"});
