// The context bar: a thin line just above the message box showing how much of Claude's context window is used
// (green, amber past 25%, red past 75%). Tap it for the session's status: model, effort, fast mode. It also puts the
// subscription's usage limits (5-hour and 7-day, when Claude Code reports them) in a button in the top bar.
//
// A built-in extension: grovy loads every extensions/*.js before your ~/.config/grovy/custom.js, and they use only
// window.grovy, exactly like your own code can. To turn this one off, put grovy.disable("context-bar") in custom.js;
// to change it, copy it there under another name.
grovy.extension("context-bar", grovy => {
  const {h} = grovy;
  // In place of the composer's top border; the tap area is taller than the line. The line is positioned against the
  // composer (left/right 0) but keeps its place in the flow (no top), so it spans the whole width whatever the column's
  // max-width.
  grovy.css(`
.ctxbar { display:block; width:100%; height:12px; margin:-2px 0 2px; padding:0; border:0; background:none; cursor:pointer; }
.ctxbar[hidden] { display:none; }
#composer:has(.ctxbar:not([hidden])) { border-top-color:transparent; }
.ctxbar i { position:absolute; left:0; right:0; display:block; height:3px; background:var(--line); }
.ctxbar b { display:block; height:100%; background:var(--ok); transition:width .4s ease; }
.usage { display:inline-flex; align-items:center; gap:7px; min-height:32px; padding:0 9px; border:1px solid var(--line);
  border-radius:99px; background:var(--card); color:var(--fg); font-size:13px; font-weight:600; white-space:nowrap; cursor:pointer; }
.usage[hidden] { display:none; }
.usage i { width:18px; height:18px; border-radius:50%; flex:none;
  background:conic-gradient(var(--c) calc(var(--p) * 1%), color-mix(in srgb, var(--fg) 22%, transparent) 0); }
/* phones: every header bubble is the same icon-only 36px square, its icon centred */
@media (max-width: 600px) { #slot-header .usage, #slot-header .gh-badge { box-sizing:border-box; width:36px; height:36px; min-height:0; padding:0; gap:0;
  justify-content:center; align-items:center; } .gh-num { display:none; } }
.usage span { display:none; }
@media (min-width: 1000px) { .usage span { display:inline; } }
.ctxbar.warn b { background:var(--warn); } .ctxbar.bad b { background:var(--bad); }`);
  const tok = n => n >= 999500 ? +(n / 1e6).toFixed(1) + "M" : Math.round(n / 1e3) + "k";   // (not "1000k")
  const level = c => c > 75 ? "bad" : c > 25 ? "warn" : "ok";
  const fill = h("b");
  const bar = h("button", {class: "ctxbar", hidden: "", onclick: () => details()}, h("i", {}, fill));
  const disc = h("i"), utext = h("span");
  const usage = h("button", {class: "usage", hidden: "", onclick: () => details()}, disc, utext);
  grovy.slot("header").append(usage);
  const ulevel = p => p > 90 ? "bad" : p > 75 ? "warn" : "ok";   // the disc shows the fuller of the two windows
  let meta = null;   // the status line Claude Code last reported (model, effort, fast, context, usage limits)
  // The usage windows still open. The numbers are what this session last heard (the limits are account-wide, so an
  // idle or exited session can be hours behind): once a window's reset time has passed its figure is unknown, not shown.
  const windows = () => Object.entries((meta && meta.limits) || {}).filter(([, w]) => !w.resets || w.resets * 1000 > Date.now());
  const resetAt = t => {
    const d = new Date(t * 1000), far = d - Date.now() > 864e5;   // over a day away: the weekday alone is ambiguous
    return d.toLocaleString([], {...(far ? {month: "short", day: "numeric"} : {}), weekday: "short", hour: "2-digit", minute: "2-digit"});
  };

  let expiry = 0;
  function showUsage() {   // also run when the earliest open window resets: an idle session gets no update to hide it
    clearTimeout(expiry);
    const lim = windows();
    usage.hidden = !lim.length;
    if (!lim.length) return;
    const top = Math.max(...lim.map(([, w]) => w.used));
    disc.style.cssText = `--p:${top};--c:var(--${ulevel(top)})`;
    utext.textContent = lim.map(([k, w]) => k + " " + w.used + "%").join(" · ");
    usage.title = "Usage limits: " + utext.textContent + ". Tap for details.";
    usage.setAttribute("aria-label", usage.title);
    const next = Math.min(...lim.map(([, w]) => w.resets ? w.resets * 1000 - Date.now() : Infinity));
    if (next < 2 ** 31 - 1000) expiry = setTimeout(showUsage, Math.max(next, 0) + 1000);   // setTimeout caps at 2^31-1 ms
  }

  grovy.slot("composer").append(bar);
  grovy.on("route", () => { meta = null; bar.hidden = true; usage.hidden = true; clearTimeout(expiry); });
  grovy.on("update", state => {
    meta = state.meta || null;
    showUsage();
    if (!meta || meta.context == null) { bar.hidden = true; return; }
    bar.hidden = false;
    bar.className = "ctxbar " + level(meta.context);
    fill.style.width = meta.context + "%";
    bar.setAttribute("aria-label", meta.context + "% of the context window used: tap for details");
    bar.title = meta.tokens != null && meta.max ? tok(meta.tokens) + " / " + tok(meta.max) + " tokens" : "";
  });

  function details() {
    const m = meta || {};
    const row = (k, v) => v == null || v === "" ? null : h("div", {class: "kv2"}, h("span", {}, k), h("span", {}, v));
    const big = m.context == null ? null : h("div", {style: "margin:4px 0 14px"},
      h("div", {style: "height:6px;border-radius:3px;background:var(--line);overflow:hidden"},
        h("div", {style: `height:100%;width:${m.context}%;background:var(--${level(m.context)})`})));
    grovy.sheet(h("h2", {}, "Session status"), big,
      row("Context used", m.context == null ? null : m.context + "%" + (m.tokens != null && m.max ? " (" + tok(m.tokens) + " / " + tok(m.max) + ")" : "")),
      row("Model", m.model), row("Effort", m.effort),
      row("Fast mode", m.fast ? "on" : "off"), row("Permission mode", m.mode),   // (mode: only a web session knows it)
      ...windows().map(([k, w]) => row(k == "5h" ? "5-hour usage" : "7-day usage", w.used + "%" + (w.resets ? ", resets " + resetAt(w.resets) : ""))),
      h("div", {class: "note", style: "margin-top:10px;color:var(--mut);font-size:13px"},
        "Near 100% Claude compacts the conversation to free up context."));
  }
}, {about: "The context-use bar above the message box and the usage-limits button in the top bar (tap either for the model)"});
