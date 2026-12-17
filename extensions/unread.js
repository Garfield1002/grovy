// Unread: marks the sessions that have news you haven't looked at yet (a turn finished, a question or permission
// waiting, an error, an ended session), local and other machines' alike. A blue dot sits beside the name in the list
// (home screen and wide-screen sidebar; never inside the conversation). Opening a session in a visible page reads it, on every device.
// Only an overlay: the session's real state (idle, working, ...) is never changed.
//
// A built-in extension that uses only window.grovy; the marks are kept by plugins/unread.py (/api/x/unread/...) on the
// machine whose page this is, for every session it lists.
grovy.extension("unread", grovy => {
  grovy.css(`
.xmark.unread { width:9px; height:9px; padding:0; border-radius:50%; background:#3b82f6; flex:none; align-self:center; font-size:0; }`);
  let unread = {};   // session -> when it became unread (the plugin's clock)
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
  grovy.on("remove", gone => {   // removed from the list: its mark would stay for good
    for (const s of gone) if (unread[s.name]) grovy.api("/api/x/unread/seen", {name: s.name, upto: unread[s.name]}).then(soon, () => {});
  });
  document.addEventListener("visibilitychange", soon);
  soon();
}, {about: "Mark sessions with news you haven't looked at"});
