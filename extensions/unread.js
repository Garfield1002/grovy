// Unread: marks the sessions that have news you haven't looked at yet (a turn finished, a question or permission
// waiting, an error, an ended session), local and other machines' alike. A blue dot sits beside the name; a chip in the
// top bar counts the others and takes you to the oldest. Opening a session in a visible page reads it, on every device.
// Only an overlay: the session's real state (idle, working, ...) is never changed.
//
// A built-in extension that uses only window.grovy; the marks are kept by plugins/unread.py (/api/x/unread/...) on the
// machine whose page this is, for every session it lists.
grovy.extension("unread", grovy => {
  const {h} = grovy;
  grovy.css(`
.xmark.unread { width:9px; height:9px; padding:0; border-radius:50%; background:#3b82f6; flex:none; align-self:center; font-size:0; }
.unread-chip { display:inline-flex; align-items:center; gap:6px; min-height:32px; padding:0 10px; border:1px solid var(--line);
  border-radius:99px; background:var(--card); color:var(--fg); font-size:13px; font-weight:600; white-space:nowrap; cursor:pointer; }
.unread-chip[hidden] { display:none; }
.unread-chip i { width:9px; height:9px; border-radius:50%; background:#3b82f6; }`);
  let unread = {};   // session -> when it became unread (the plugin's clock)
  const num = h("span"), chip = h("button", {class: "unread-chip", hidden: ""}, h("i"), num);
  grovy.slot("header").append(chip);
  const others = () => Object.entries(unread).filter(([n]) => n !== grovy.session).sort((a, b) => a[1] - b[1]);
  function showChip() {
    const o = others();
    chip.hidden = !o.length;
    if (!o.length) return;
    num.textContent = String(o.length);
    chip.title = o.length === 1 ? "1 other session has news. Tap to open it." : `${o.length} other sessions have news. Tap to open the oldest.`;
    chip.setAttribute("aria-label", chip.title);
    chip.onclick = () => { location.hash = "#/s/" + o[0][0]; };
  }
  grovy.sessionMark(s => unread[s.name] ? {text: "unread", title: "News you haven't looked at", class: "unread"} : null);

  let busy = false, again = false, told = {};   // told: session -> the mark we already said we saw (once per mark, whatever the answer)
  async function sync() {   // fetch the marks; read the open session if a visible page has it; redraw when they changed
    if (busy) { again = true; return; }
    busy = true;
    try {
      do {
        again = false;
        let got;
        try { got = (await grovy.api("/api/x/unread/list")).unread; } catch (e) { return; }   // no plugin yet, or a hiccup: next time
        if (!got || typeof got !== "object") return;
        const changed = JSON.stringify(got) !== JSON.stringify(unread);
        unread = got;
        showChip();
        if (changed) grovy.redraw();
        const open = grovy.session;
        if (open && unread[open] && told[open] !== unread[open] && document.visibilityState === "visible") {
          told[open] = unread[open];
          try { await grovy.api("/api/x/unread/seen", {name: open, upto: unread[open]}); again = true; }
          catch (e) { delete told[open]; }   // not told after all: the next look tries again (not at once, so no loop)
        }
      } while (again);
    } finally { busy = false; }
  }
  // At most one look every 2 s (a working session sends an update per tool call): the first after 250 ms, the rest together.
  let timer = null, cool = false, pending = false;
  const run = () => {
    timer = null; cool = true;
    setTimeout(() => { cool = false; if (pending) { pending = false; soon(); } }, 2000);
    sync();
  };
  const soon = () => { if (cool) pending = true; else if (!timer) timer = setTimeout(run, 250); };
  grovy.on("sessions", soon);
  grovy.on("update", soon);
  grovy.on("route", soon);
  grovy.on("remove", gone => {   // removed from the list: its mark would count in the chip for good, and open a session that's gone
    for (const s of gone) if (unread[s.name]) grovy.api("/api/x/unread/seen", {name: s.name, upto: unread[s.name]}).then(soon, () => {});
  });
  document.addEventListener("visibilitychange", soon);
  soon();
}, {about: "Mark sessions with news you haven't looked at"});
