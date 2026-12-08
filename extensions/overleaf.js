// Overleaf: ⋯ → Overleaf pulls and pushes the git repository the session works in. Overleaf projects can be shared as
// a git remote (https://git.overleaf.com/<project>), so a project you've cloned into the session's folder syncs with
// one tap here — Pull brings Overleaf's edits down, Push sends yours up. grovy never sees your Overleaf token: it runs
// git over the authentication you already set up (your clone, a credential helper or keychain). The sheet also lists
// the project's .tex files; tapping one opens it in the document pane (extensions/doc.js) to edit, comment on, or have
// Claude review — grovy asks doc.js to open it via a window "grovy:open-doc" event, so the two stay decoupled.
//
// A built-in extension that uses only window.grovy (see context-bar.js). Its data comes from the built-in overleaf
// plugin (plugins/overleaf.py), and the .tex listing from the doc plugin; it only ever runs git in the session folder.
// Without that plugin (GROVY_PLUGINS=0, or a daemon started before it existed), ⋯ → Overleaf says why.
// To turn it off: grovy.disable("overleaf").
grovy.extension("overleaf", grovy => {
  const {h} = grovy;

  grovy.css(`
.ol-view { display:flex; flex-direction:column; gap:14px; }
.ol-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.ol-head h2 { margin:0; flex:1; min-width:0; font-size:17px; }
.ol-remote { font-size:13px; color:var(--mut); overflow-wrap:anywhere; }
.ol-remote b { color:var(--fg); font-weight:650; font-family:ui-monospace,monospace; }
.ol-remote .tag { font-size:10.5px; font-weight:700; text-transform:uppercase; letter-spacing:.03em; border-radius:99px;
  padding:1px 7px; margin-left:6px; border:1px solid var(--acc); color:var(--acc); }
.ol-sync { display:flex; gap:8px; flex-wrap:wrap; align-items:center; font-size:14px; }
.ol-pill { border:1px solid var(--line); border-radius:99px; padding:3px 10px; font-size:12.5px; font-weight:600;
  background:var(--card); }
.ol-pill.ahead { border-color:var(--busy); color:var(--busy); }
.ol-pill.behind { border-color:var(--warn); color:var(--warn); }
.ol-pill.clean { color:var(--mut); }
.ol-btns { display:flex; gap:8px; flex-wrap:wrap; }
.ol-btn { border:1px solid var(--line); background:var(--card); border-radius:99px; padding:7px 14px; font-size:13px;
  font-weight:600; color:var(--fg); min-height:36px; }
.ol-btn:active { background:var(--code); }
.ol-btn.pri { border-color:var(--acc); color:var(--acc); }
.ol-btn:disabled { opacity:.5; }
.ol-msg { width:100%; font:inherit; color:inherit; background:var(--bg); border:1px solid var(--line); border-radius:8px;
  padding:7px 8px; -webkit-user-select:text; user-select:text; }
.ol-label { font-size:12px; color:var(--mut); display:block; margin-bottom:4px; }
.ol-dirty { border:1px solid var(--line); border-radius:10px; background:var(--card); padding:8px 10px; }
.ol-dirty summary { font-size:13px; font-weight:600; cursor:pointer; }
.ol-dirty ul { margin:7px 0 0; padding-left:0; list-style:none; font-family:ui-monospace,monospace; font-size:12.5px; }
.ol-dirty li { padding:1px 0; overflow-wrap:anywhere; } .ol-dirty li .st { color:var(--mut); margin-right:7px; }
.ol-out { white-space:pre-wrap; font-family:ui-monospace,monospace; font-size:12.5px; background:var(--code);
  border-radius:8px; padding:8px 10px; overflow-wrap:anywhere; max-height:40vh; overflow-y:auto; }
.ol-out.bad { border:1px solid var(--bad); }
.ol-dim { color:var(--mut); font-size:13px; margin:0; }
.ol-warn { color:var(--warn); font-size:13px; margin:0; overflow-wrap:anywhere; }
.ol-files { display:flex; flex-direction:column; gap:4px; }
.ol-file { display:flex; align-items:center; gap:8px; text-align:left; width:100%; border:1px solid var(--line);
  background:var(--card); border-radius:8px; padding:8px 10px; font-size:13px; color:var(--fg); min-height:38px; }
.ol-file:active { background:var(--code); }
.ol-file .name { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
  font-family:ui-monospace,monospace; }
.ol-file .cnt { flex:none; font-size:11.5px; color:var(--acc); }`);

  let pluginOff = 0;   // the plugin said it isn't there: wait a minute before asking again (it may be loading)
  // The daemon has no such command: a plugin of your own replacing grovy's, or a daemon from before commands (it
  // answers a bare "not found") while the page is newer. Then the route.
  const noCmd = e => (e.code === "not_found" && /^no command/.test(e.message)) || (!e.code && /^not found$/i.test(e.message));
  // cmd: the command (grovy.call) doing what the route does, used for a session on this machine (commands don't
  // reach other machines yet); the route when it is on another, or the daemon has no such command.
  async function viaCmd(cmd, args) {
    if (!cmd || String(args.session || "").includes(":")) return null;
    const {_, ...rest} = args;   // the route's cache-buster: a command is a POST, never cached
    try { return {r: await grovy.call(cmd, rest)}; }
    catch (e) { if (!noCmd(e)) throw e; return null; }
  }
  async function call(path, body, cmd) {
    const got = body && await viaCmd(cmd, body);
    if (got) { pluginOff = 0; return got.r; }
    try { const r = await grovy.api("/api/x/overleaf/" + path, body); pluginOff = 0; return r; }
    catch (e) { if (/not found/i.test(e.message) && !/no such/i.test(e.message)) pluginOff = Date.now() + 60000; throw e; }
  }
  // status is a GET route: its args go in the query string. A body would make grovy.api send a POST, which 404s (the
  // same bug the doc extension had); pull/push are POST and keep using call() with a body.
  const get = async (path, args, cmd) => {
    const got = await viaCmd(cmd, args);
    if (got) { pluginOff = 0; return got.r; }
    return call(path + "?" + new URLSearchParams(args));
  };

  const note = (msg, cls = "ol-dim") => h("p", {class: cls}, msg);
  let session = null, st = null, lastOut = null, files = [];   // lastOut: {text, bad} from the last pull/push; files: .tex list

  const isTex = p => /\.(tex|latex)$/i.test(p || "");
  const docOn = () => (grovy.extensions || []).some(e => e.name === "doc" && e.on);

  async function loadFiles() {
    // The .tex files come from the doc plugin's listing (it already walks the folder and counts notes). Best-effort:
    // if the doc plugin isn't there, just show none.
    try {
      const got = await viaCmd("doc.list", {session});
      const r = got ? got.r : await grovy.api("/api/x/doc/list?" + new URLSearchParams({session, _: Date.now()}));
      files = (r.files || []).filter(f => isTex(f.path));
    } catch (e) { files = []; }
  }

  function openInDoc(path) {
    // Hand the file to the document pane (extensions/doc.js) via a decoupled window event; it opens it for editing.
    window.dispatchEvent(new CustomEvent("grovy:open-doc", {detail: {session, path}}));
  }

  function filesBlock() {
    if (!files.length) return note("No .tex files in this folder yet.");
    if (!docOn()) return note("Edit and review these .tex files in ⋯ → Document notes.");
    return h("div", {},
      h("span", {class: "ol-label"}, "Edit & review (opens in the document pane)"),
      h("div", {class: "ol-files"}, ...files.map(f => h("button", {class: "ol-file", onclick: () => openInDoc(f.path)},
        h("span", {class: "name"}, f.path),
        f.count ? h("span", {class: "cnt"}, f.count + (f.count > 1 ? " notes" : " note")) : null))));
  }

  function remoteLine(r) {
    if (!r) return note("This repository has no remote — add one (or clone from Overleaf) to pull and push.", "ol-warn");
    return h("div", {class: "ol-remote"}, r.overleaf ? "Overleaf: " : "Remote: ", h("b", {}, r.url || r.host || r.name),
      r.overleaf ? h("span", {class: "tag"}, "Overleaf") : null,
      r.overleaf ? null : h("span", {class: "ol-dim"}, " — pull/push work as plain git"));
  }

  function syncLine() {
    if (st.detached) return h("div", {class: "ol-sync"}, h("span", {class: "ol-pill"}, "Detached HEAD — check out a branch to sync"));
    const pills = [h("span", {class: "ol-pill"}, "On ", st.branch || "?")];
    if (!st.upstream) pills.push(h("span", {class: "ol-pill behind"}, "No upstream set"));
    else {
      if (st.ahead) pills.push(h("span", {class: "ol-pill ahead"}, st.ahead + " to push"));
      if (st.behind) pills.push(h("span", {class: "ol-pill behind"}, st.behind + " to pull"));
      if (!st.ahead && !st.behind) pills.push(h("span", {class: "ol-pill clean"}, "In sync (as of last pull)"));
    }
    return h("div", {class: "ol-sync"}, ...pills);
  }

  function dirtyBlock() {
    if (!st.dirty_count) return note("Working tree clean — nothing uncommitted.");
    return h("details", {class: "ol-dirty"},
      h("summary", {}, st.dirty_count + (st.dirty_count > 1 ? " uncommitted changes" : " uncommitted change")
        + (st.dirty_truncated ? " (first " + st.dirty.length + " shown)" : "")),
      h("ul", {}, ...st.dirty.map(f => h("li", {}, h("span", {class: "st"}, (f.status || "").replace(/ /g, "·")), f.path))));
  }

  let inflight = false;   // one pull/push at a time: guards a double-tap before the confirm dialog disables the buttons
  async function act(kind, body, confirmMsg) {
    if (inflight) return;
    if (confirmMsg && !(await grovy.ask(confirmMsg))) return;
    if (inflight) return;
    inflight = true;
    lastOut = null;
    render({working: kind === "pull" ? "Pulling from Overleaf…" : "Pushing to Overleaf…"});
    let r;
    try { r = await call(kind, body, "overleaf." + kind); }
    catch (e) { lastOut = {text: e.message, bad: true}; inflight = false; return render({}); }
    inflight = false;
    if (r.status) st = r.status;
    lastOut = {text: r.output || (r.ok ? "Done." : "Failed."), bad: !r.ok};
    await loadFiles();   // a pull may have brought new .tex files down
    render({});
  }

  const msgInput = h("input", {class: "ol-msg", type: "text", placeholder: "Update from grovy", maxlength: 500});

  function render(opts) {
    opts = opts || {};
    const working = opts.working;
    const hasRemote = st && st.remote;
    const canSync = st && !st.detached && hasRemote && !working;
    const body = h("div", {class: "ol-view"},
      h("div", {class: "ol-head"}, h("h2", {}, "Overleaf"),
        h("button", {class: "ol-btn", onclick: () => open(), disabled: !!working, title: "Re-read the repository state"}, "Refresh")),
      remoteLine(st && st.remote),
      syncLine(),
      dirtyBlock(),
      h("div", {}, h("span", {class: "ol-label"}, "Commit message for Push"), msgInput),
      h("div", {class: "ol-btns"},
        h("button", {class: "ol-btn pri", disabled: !canSync, onclick: () =>
          act("pull", {session}, "Pull from Overleaf? This fetches and fast-forwards; it won't overwrite uncommitted changes.")},
          "⬇ Pull"),
        h("button", {class: "ol-btn pri", disabled: !canSync, onclick: () =>
          act("push", {session, message: msgInput.value.trim() || undefined},
            "Push to Overleaf? This commits every change in the folder and pushes it.")},
          "⬆ Push")),
      working ? note(working) : null,
      lastOut ? h("div", {class: "ol-out" + (lastOut.bad ? " bad" : "")}, lastOut.text) : null,
      filesBlock(),
      files.length && docOn() ? note("Tap a file to read, edit or comment on it. Save there, then Push here.") : null);
    grovy.sheet(body);
  }

  async function open() {
    const s = grovy.session;
    if (!s) return;
    if (Date.now() < pluginOff) return grovy.sheet(h("h2", {}, "Overleaf"), note("The Overleaf plugin isn't available."));
    grovy.sheet(h("h2", {}, "Overleaf"), note("Loading…"));
    let r;
    try { r = await get("status", {session: s, _: Date.now()}, "overleaf.get"); }
    catch (e) { return grovy.sheet(h("h2", {}, "Overleaf"), note(/not found/i.test(e.message) ? "The Overleaf plugin isn't loaded." : e.message, "ol-warn")); }
    if (r.repo === null) return grovy.sheet(h("h2", {}, "Overleaf"), note("grovy doesn't know this session's folder yet — once Claude has run, try again."));
    if (r.repo === false) return grovy.sheet(h("h2", {}, "Overleaf"),
      note("This session's folder isn't a git repository. Clone your Overleaf project into it (its git URL is under Overleaf → Menu → Git), then reopen this."));
    session = s; st = r; lastOut = null;
    await loadFiles();
    render({});
  }

  grovy.menu("Overleaf", open, {section: "Conversation", sub: "Pull, push and review LaTeX notes"});
}, {about: "Pull and push the session's git repository (e.g. an Overleaf project), and open its .tex files to edit and review (⋯ → Overleaf)."});
