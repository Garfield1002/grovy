// Search: one box over everything grovy knows (sessions, their recent messages, commands, files by name, processes,
// transfers, HTTP servers, pages, machines, other machines' too, and whatever plugins and page extensions add). It is
// grovy.search: grovyd's search.find, run as you, plus every page searcher (grovy.searcher). A hit opens with a tap
// (a session or page is shown; anything else runs its first action and shows the answer); its other actions are the
// buttons beside it, each naming its real command. Actions run through grovy.runCallable, as a tap in the palette: a
// destructive one (or one grovy can't describe, e.g. another machine's) asks first. What couldn't be searched (a
// provider that failed, was refused or ran out of time) is said under the hits, never left out. One search runs at a
// time: typing while it runs searches once more when it is done, for the latest words.
//
// A built-in extension that uses only window.grovy. To turn it off: grovy.disable("search") in custom.js.
grovy.extension("search", grovy => {
  const {h} = grovy;
  grovy.css(`
.srch-kinds { display:flex; gap:6px; flex-wrap:wrap; margin:8px 0; }
.srch-kind { border:1px solid var(--line); border-radius:99px; background:var(--card); color:var(--fg); font:inherit;
  font-size:13px; padding:3px 10px; min-height:30px; cursor:pointer; }
.srch-kind.on { background:var(--fg); color:var(--bg); }
.srch-hit { display:flex; gap:8px; align-items:flex-start; }
.srch-hit .sub { overflow-wrap:anywhere; }
.srch-acts { display:flex; gap:4px; flex-wrap:wrap; margin-top:4px; }
.srch-act { border:1px solid var(--line); border-radius:6px; background:none; color:var(--mut); font:inherit;
  font-size:12px; padding:1px 8px; cursor:pointer; }
.srch-note { color:var(--mut); font-size:12px; margin:6px 2px; overflow-wrap:anywhere; }`);

  // A page searcher of its own (an example of grovy.searcher): the page extensions, on or off.
  grovy.searcher("extensions", q => {
    const words = q.toLowerCase().split(" ");
    return grovy.extensions.filter(x => words.every(w => (x.name + " " + x.about).toLowerCase().includes(w)))
      .map(x => ({kind: "extension", title: x.name, snippet: (x.on ? "" : "(off) ") + x.about}));
  }, {kinds: ["extension"]});

  const machineOf = hit => (hit.actions && hit.actions[0] && hit.actions[0].machine) || null;

  // what an action is, as its button says it: its label for people, and always the command it runs (and where)
  const actText = a => (a.label && a.label !== a.cmd ? `${a.label} · ${a.cmd}` : a.cmd) + (a.machine ? " @" + a.machine : "");

  async function act(a) {
    try {
      const got = await grovy.runCallable(a);
      if (!got.ran) return;
      const res = got.result;
      grovy.sheet({pane: true}, h("h2", {}, a.cmd + (a.machine ? " @" + a.machine : "")), h("pre", {style: "white-space:pre-wrap;overflow-wrap:anywhere"},
        typeof res === "string" ? res : JSON.stringify(res, null, 2)));
    } catch (e) { grovy.say(`${a.cmd}: ${e.message}`); }
  }

  function open(hit) {
    if (hit.run) { grovy.closeSheet(); return hit.run(); }
    const m = machineOf(hit), d = hit.data || {};
    if ((hit.kind === "session" || hit.kind === "message") && typeof d.session === "string") {
      grovy.closeSheet();
      // another machine's: grovyd already names it there (pc:a); a bare name from it would be this machine's
      location.hash = "#/s/" + (m && !d.session.startsWith(m + ":") ? m + ":" : "") + d.session;
      return;
    }
    if (hit.kind === "page" && typeof d.page === "string" && !m) { window.open("/p/" + encodeURIComponent(d.page), "_blank"); return; }
    if (hit.actions && hit.actions[0]) return act(hit.actions[0]);
  }

  function row(hit) {
    const where = machineOf(hit);
    return h("div", {class: "item srch-hit", role: "button", tabindex: "0", onclick: () => open(hit),
                     onkeydown: e => { if (e.key === "Enter") open(hit); }},
      h("div", {style: "flex:1;min-width:0"}, hit.title,
        hit.snippet ? h("div", {class: "sub"}, hit.snippet) : null,
        hit.actions && hit.actions.length > 1 ? h("div", {class: "srch-acts"}, ...hit.actions.slice(1).map(a =>
          h("button", {class: "srch-act", title: a.cmd, onclick: e => { e.stopPropagation(); act(a); }}, actText(a)))) : null),
      h("span", {class: "cmdsec"}, hit.kind + (where ? " @" + where : "")));
  }

  function openSearch() {
    const q = h("input", {class: "field", type: "search", placeholder: "Search sessions, messages, files, commands…",
      enterkeyhint: "search", autocapitalize: "off", autocorrect: "off", spellcheck: "false"});
    const chips = h("div", {class: "srch-kinds"}), list = h("div", {}), notes = h("div", {});
    let kinds = [], gen = 0, timer = null, last = null, busy = false, again = false;
    const draw = (res, more) => {
      const kept = more ? [...list.querySelectorAll(".srch-hit")] : [];
      list.replaceChildren(...kept, ...res.hits.map(row));
      if (!kept.length && !res.hits.length) list.replaceChildren(h("div", {class: "sys"}, "No hits."));
      const bad = res.providers.filter(p => p.state !== "ok" && p.state !== "skipped");
      notes.replaceChildren(...bad.map(p => h("div", {class: "srch-note"},
        `Not searched: ${p.source}${p.machine && p.machine !== res.here ? " @" + p.machine : ""}: ${p.state}${p.error ? " (" + p.error + ")" : ""}`)),
        res.next ? h("button", {class: "srch-kind", onclick: () => run(res.next)}, "More") : null);
      if (!more) chips.replaceChildren(...res.kinds.map(k => h("button", {class: "srch-kind" + (kinds.includes(k) ? " on" : ""),
        onclick: () => { kinds = kinds.includes(k) ? kinds.filter(x => x !== k) : [...kinds, k]; run(); }}, k)));
    };
    // One search at a time (each costs grovyd a provider run per plugin): asked for while one runs, it runs once
    // that one is done, with the words then in the box (the latest wins; the ones typed meanwhile are never sent).
    async function run(after) {
      const text = q.value.trim();
      if (!text) { gen++; list.replaceChildren(); notes.replaceChildren(); return; }
      if (busy) { if (!after) { again = true; gen++; } return; }   // ("More" while one runs: tapped again after)
      const mine = ++gen;
      busy = true;
      if (!after) list.replaceChildren(h("div", {class: "sys"}, "Searching…"));
      let res, err = null;
      try { res = await grovy.search(text, {kinds, after: after || undefined}); }
      catch (e) { err = e; }
      finally { busy = false; }
      if (again && list.isConnected) { again = false; return run(); }
      if (mine !== gen || !list.isConnected) return;   // a newer query, or the sheet was closed
      if (err) { list.replaceChildren(h("div", {class: "sys"}, err.message)); return; }
      last = res;
      draw(res, !!after);
    }
    q.oninput = () => { clearTimeout(timer); timer = setTimeout(() => run(), 400); };
    q.addEventListener("keydown", e => {
      if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); if (last && last.hits[0]) open(last.hits[0]); else run(); }
    });
    grovy.sheet(h("h2", {}, "Search"), q, chips, list, notes);
    setTimeout(() => q.focus(), 50);
  }

  grovy.menu("Search everything…", openSearch, {where: "both", section: "grovy", key: "Ctrl+/",
                                                 sub: "Sessions, messages, files, commands, processes, pages…"});
}, {about: "Search everything grovy knows (search.find), with what extensions add (grovy.searcher)"});
