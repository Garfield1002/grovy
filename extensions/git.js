// Git: ⋯ → Git shows the session's repository as a graph (branches, recent commits; tap one for its files and diff),
// and branch names, tags and commit hashes Claude writes as `code` become links to them.
//
// A built-in extension that uses only window.grovy (see context-bar.js) plus window.Prism (the vendored Prism in
// extensions/prism.js) to highlight the file reading pane. Its data comes from the built-in git plugin
// (plugins/git.py in the grovy folder), which answers only about the folder the session runs in. Without that plugin
// (GROVY_PLUGINS=0, or a daemon started before it existed), the links never appear and ⋯ → Git says why.
// To turn it off: grovy.disable("git") in custom.js.
grovy.extension("git", grovy => {
  const {h} = grovy;
  const ROW = 46, LANE = 14, PAD = 9;   // graph geometry, px
  grovy.css(`
code.gitref { cursor:pointer; text-decoration:underline dotted; text-underline-offset:3px; color:var(--acc);
  overflow-wrap:anywhere; }
code.gitref .gstart { white-space:nowrap; }   /* the icon + first chars stay glued, so the icon never wraps onto a line alone */
code.gitref svg.gi { width:.95em; height:.95em; vertical-align:middle; margin-right:.25em; fill:none; stroke:currentColor;
  stroke-width:1.6; stroke-linecap:round; stroke-linejoin:round; }   /* middle, not baseline/top: a baseline-aligned icon pulls the .gstart chars off the name's baseline */
.gg-head { display:flex; flex-wrap:wrap; gap:6px 10px; align-items:center; margin:2px 0 10px; font-size:13px; color:var(--mut); }
.gg-head b { color:var(--fg); font-family:ui-monospace,monospace; font-weight:600; }
.gg-head select { font:inherit; color:var(--fg); background:var(--card); border:1px solid var(--line); border-radius:8px;
  padding:4px 6px; max-width:100%; }
.gg-head a.gg-remote { color:var(--acc); text-decoration:none; overflow-wrap:anywhere; }
.gg { position:relative; }
.gg svg { position:absolute; left:0; top:0; overflow:visible; pointer-events:none; }
.gg-row { display:block; width:100%; height:${ROW}px; padding:5px 4px 5px 0; border:0; background:none; text-align:left;
  color:inherit; font:inherit; cursor:pointer; border-radius:8px; overflow:hidden; }
.gg-row:hover, .gg-row:focus-visible { background:var(--code); }
.gg-row .s { display:flex; gap:5px; align-items:center; white-space:nowrap; overflow:hidden; font-size:14px; line-height:19px;
  height:19px; }
.gg-row .s > span:last-child { overflow:hidden; text-overflow:ellipsis; min-width:30%; }
.gg-row .more { flex:none; font-size:11px; color:var(--mut); }
.gg-row .m { font-size:12px; color:var(--mut); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; line-height:17px; }
.gg-row .m code { font-size:11.5px; }
.gref { flex:0 1 auto; min-width:3em; box-sizing:border-box; height:17px; font-size:11px; line-height:15px; padding:0 6px; border-radius:99px; border:1px solid var(--line);
  font-family:ui-monospace,monospace; max-width:30%; overflow:hidden; text-overflow:ellipsis; }
.gref.branch { border-color:var(--ok); color:var(--ok); } .gref.head { background:var(--ok); color:var(--card); }
.gref.tag { border-color:var(--warn); color:var(--warn); }
button.gref { cursor:pointer; background:none; }
.gc-meta { font-size:13px; color:var(--mut); margin:4px 0 10px; display:flex; flex-wrap:wrap; gap:4px 8px; align-items:center; }
.gc-meta code.gitref { cursor:pointer; }
.gc-body { font-size:14px; margin:0 0 12px; overflow-wrap:anywhere; }
.gc-files { font-size:13px; margin:0 0 12px; }
.gc-files div { display:flex; gap:8px; padding:3px 0; border-top:1px solid var(--line); }
.gc-files span:first-child { flex:1; font-family:ui-monospace,monospace; overflow-wrap:anywhere; }
.gc-files .a { color:var(--ok); } .gc-files .d { color:var(--bad); }
.gc-diff { font:12px/1.45 ui-monospace,monospace; background:var(--code); border-radius:8px; padding:8px; overflow-x:auto;
  white-space:pre; margin:6px 0 0; }
.gc-diff .a { color:var(--ok); } .gc-diff .d { color:var(--bad); } .gc-diff .h { color:var(--busy); }
.gc-diff .f { color:var(--fg); font-weight:700; }
.gc-fmeta { font-size:13px; color:var(--mut); margin:4px 0 10px; display:flex; flex-wrap:wrap; gap:4px 8px; align-items:baseline; }
.gc-facts { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; } .gc-facts a.chip { text-decoration:none; color:inherit; display:inline-flex; align-items:center; }
.gc-fmeta .gc-fpath { font-family:ui-monospace,monospace; overflow-wrap:anywhere; min-width:0; }
/* file text with a line-number gutter: a flex row that scrolls sideways as one; the gutter sticks to the left
   (position:sticky) so the numbers stay put while the code scrolls under them. Both panes share the font and
   line-height, so the numbers line up with the lines. */
.gc-code { display:flex; background:var(--code); border-radius:8px; margin:6px 0 0; overflow-x:auto; tab-size:4; }
.gc-gutter { position:sticky; left:0; z-index:1; flex:none; margin:0; padding:10px 8px 10px 12px;
  font:11.5px/1.5 ui-monospace,monospace; color:var(--mut); opacity:.7; text-align:right; white-space:pre;
  user-select:none; -webkit-user-select:none; background:var(--code); border-right:1px solid var(--line); }
.gc-file { flex:none; margin:0; padding:10px 12px; font:11.5px/1.5 ui-monospace,monospace; white-space:pre; }
/* Prism's token classes, mapped to grovy's theme colours (so highlighting follows light/dark and themes). */
.gc-file .token, .gh-diff .token { color:var(--fg); }
.gc-file :is(.comment,.prolog,.doctype,.cdata), .gh-diff :is(.comment,.prolog,.doctype,.cdata) { color:var(--mut); font-style:italic; }
.gc-file :is(.punctuation,.operator,.entity,.url,.variable), .gh-diff :is(.punctuation,.operator,.entity,.url,.variable) { color:var(--mut); }
.gc-file :is(.string,.char,.attr-value,.regex,.inserted), .gh-diff :is(.string,.char,.attr-value,.regex,.inserted) { color:var(--ok); }
.gc-file :is(.number,.boolean,.constant,.symbol), .gh-diff :is(.number,.boolean,.constant,.symbol) { color:var(--busy); }
.gc-file :is(.keyword,.atrule,.rule,.important,.selector), .gh-diff :is(.keyword,.atrule,.rule,.important,.selector) { color:var(--acc); }
.gc-file :is(.tag,.attr-name,.builtin,.class-name,.function,.property), .gh-diff :is(.tag,.attr-name,.builtin,.class-name,.function,.property) { color:var(--warn); }
.gc-file .deleted, .gh-diff .deleted { color:var(--bad); } .gc-file .namespace, .gh-diff .namespace { opacity:.7; }
.gc-file .bold, .gh-diff .bold { font-weight:600; } .gc-file .italic, .gh-diff .italic { font-style:italic; }
/* in a reading pane on a wide screen the file runs edge to edge (the body's 20px padding is cancelled) */
@media (min-width: 1000px) { #sheet.pane .gc-code { border-radius:0; margin:6px -20px 0; } }
.gg-note { color:var(--mut); font-size:13px; margin:10px 0; } .gg-note.gg-bad { color:var(--bad); white-space:pre-wrap; }
.gg-note.gg-ok { color:var(--ok); }
.gg-head .gg-push { font-size:13px; }
.gg-sync { display:flex; flex-wrap:wrap; gap:6px; margin:0 0 10px; }`);

  // ---- data
  // the daemon said the git plugin isn't there (code no-plugin): don't ask that machine again for a minute (it may be loading)
  const off = {};   // machine -> until when its plugin counts as missing: per machine (a graft can lack what the gateway has)
  const sessOf = (path, body) => (body && body.session) || decodeURIComponent((String(path).match(/[?&]session=([^&]*)/) || [])[1] || "");
  const isOff = s => Date.now() < (off[grovy.machineOf(s) || ""] || 0);   // s: a session name, or none for this machine
  const enc = encodeURIComponent;
  async function call(path, body) {
    const m = grovy.machineOf(sessOf(path, body)) || "";
    try { const r = await grovy.api("/api/x/git/" + path, body); off[m] = 0; return r; }
    catch (e) { if (grovy.isNoPlugin(e, m || null)) off[m] = Date.now() + 60000; throw e; }
  }
  const short = x => String(x).slice(0, 8);
  function age(t) {
    const s = Math.max(0, Date.now() / 1000 - t);
    if (s < 3600) return Math.max(1, Math.round(s / 60)) + "m";
    if (s < 86400) return Math.round(s / 3600) + "h";
    if (s < 86400 * 60) return Math.round(s / 86400) + "d";
    return new Date(t * 1000).toISOString().slice(0, 10);
  }

  // ---- links: inline `code` that names a branch, tag or commit of the session's repository
  // Looked up in batches; answers are kept per session (a miss only for a minute: Claude may be about to make it).
  const known = new Map();          // session -> Map(name -> {info, at})
  let waiting = new Map(), timer = 0;   // session -> Map(name -> [code elements])
  const NAME = /^[A-Za-z0-9][\w./+-]{0,99}$/;
  const MISS_TTL = 60000;
  // A reply that ends a turn (Stop) is drawn before the update that ends it, and is about what Claude just did
  // (made, moved or deleted a branch): it is always looked up afresh.
  grovy.on("render", (node, e) => {
    const s = grovy.session;
    if (!s || isOff(s)) return;
    const fresh = e && e.type === "Stop";
    for (const c of node.querySelectorAll("code")) {
      if (c.closest("pre, a, button, .gitref") || c.children.length) continue;
      const name = c.textContent.trim();
      if (!NAME.test(name) || /^\d+$/.test(name) || name.includes("..")) continue;
      const hit = known.get(s) && known.get(s).get(name);
      if (hit && !fresh && (hit.info || Date.now() - hit.at < MISS_TTL)) { if (hit.info) link(c, s, name, hit.info); continue; }
      if (!waiting.has(s)) waiting.set(s, new Map());
      const w = waiting.get(s);
      if (!w.has(name)) w.set(name, []);
      w.get(name).push(c);
    }
    if (waiting.size && !timer) timer = setTimeout(flush, 40);
  });
  async function flush() {
    timer = 0;
    const batch = waiting;
    waiting = new Map();
    for (const [s, names] of batch) for (let i = 0; i < names.size; i += 200) {
      const list = [...names.keys()].slice(i, i + 200);
      let res;
      try { res = await call("resolve", {session: s, names: list}); }
      catch (e) { retry(s, list, names); continue; }
      if (!known.has(s)) known.set(s, new Map());
      const k = known.get(s), found = res.found || {};
      for (const n of list) {
        k.set(n, {info: found[n] || null, at: Date.now()});
        tries.delete(s + "\0" + n);
        if (found[n]) for (const c of names.get(n)) link(c, s, n, found[n]);
      }
    }
  }
  // Small type icons (16×16, drawn with the text colour): a commit on its line, a branch forking, a tag.
  const ICONS = {
    commit: [["circle", {cx: 8, cy: 8, r: 3}], ["path", {d: "M1 8h4M11 8h4"}]],
    branch: [["circle", {cx: 5, cy: 3.5, r: 1.8}], ["circle", {cx: 5, cy: 12.5, r: 1.8}], ["circle", {cx: 11, cy: 5, r: 1.8}],
      ["path", {d: "M5 5.3v5.4M11 6.8c0 3-6 2-6 3.9"}]],
    tag: [["path", {d: "M2 2.5v5l6.5 6.5 5-5L7 2.5z"}], ["circle", {cx: 5, cy: 5.5, r: 1}]],
    file: [["path", {d: "M4 1.5h5l3 3v10H4z"}], ["path", {d: "M9 1.5v3h3"}]],   // a document with a folded corner
  };
  ICONS.remote = ICONS.branch;
  function icon(kind) {
    const g = svg("svg", {class: "gi", viewBox: "0 0 16 16", "aria-hidden": "true"});
    for (const [tag, attrs] of ICONS[kind] || ICONS.commit) g.append(svg(tag, attrs));
    return g;
  }
  // A lookup that failed (the daemon restarting, plugins still loading, git busy) is tried again twice, 5s apart:
  // a message is drawn once, so its links would otherwise never come.
  const tries = new Map();   // session + name -> failed lookups
  function retry(s, list, names) {
    const again = list.filter(n => { const k = s + "\0" + n, t = (tries.get(k) || 0) + 1; tries.set(k, t); return t <= 2; });
    if (!again.length) return;
    setTimeout(() => {
      if (!waiting.has(s)) waiting.set(s, new Map());
      const w = waiting.get(s);
      for (const n of again) w.set(n, [...(w.get(n) || []), ...names.get(n).filter(c => c.isConnected)]);
      if (!timer) timer = setTimeout(flush, 40);
    }, 5000);
  }
  function link(c, session, name, info) {
    c.classList.add("gitref");
    const text = c.textContent;   // the icon and the first characters can't be split across lines
    c.replaceChildren(h("span", {class: "gstart"}, icon(info.kind), text.slice(0, 4)), text.slice(4));
    c.setAttribute("role", "link");
    c.setAttribute("tabindex", "0");
    c.title = info.kind === "commit" ? "Commit " + short(info.hash) : info.kind === "file" ? "File " + name
      : `${info.kind === "tag" ? "Tag" : "Branch"} ${name}`;
    const open = e => {
      e.preventDefault(); e.stopPropagation();
      if (info.kind === "commit") showCommit(session, info.hash);
      else if (info.kind === "file") showFile(session, info.path);
      else showGraph(session, info.ref);
    };
    c.addEventListener("click", open);
    c.addEventListener("keydown", e => { if (e.key === "Enter") open(e); });
  }
  // A session's branches change: forget its answers when Claude finishes a turn.
  let lastState = null;
  grovy.on("route", () => { lastState = null; });
  grovy.on("update", st => {
    const s = st && st.state;
    if (lastState === "working" && s !== "working" && grovy.session) known.delete(grovy.session);
    lastState = s;
  });

  grovy.menu("Git", () => showGraph(grovy.session), {sub: "Branches and recent commits", section: "Conversation"});

  // ---- on a wide screen, a chip in the top bar: how HEAD relates to origin/HEAD (origin's default branch), as of the
  // last fetch: "↑3 ↓1 origin/main", "= origin/main". Asked when a session opens, at each new Stop (Claude may have
  // committed; a Stop, not a working -> idle change, which a short turn can skip between two renders) and whenever the
  // graph is read (after a push); tap it for the graph. Not on a phone: the top bar has no room there, so not asked.
  grovy.css(`
.gg-top { display:inline-flex; align-items:center; gap:6px; min-height:32px; padding:0 10px; border:1px solid var(--line);
  border-radius:99px; background:var(--card); color:var(--fg); font:13px ui-monospace,monospace; white-space:nowrap;
  cursor:pointer; max-width:220px; }
.gg-top[hidden] { display:none; }
.gg-top .up { color:var(--ok); } .gg-top .down { color:var(--warn); }
.gg-top .base { color:var(--mut); overflow:hidden; text-overflow:ellipsis; min-width:0; }`);
  const wide = window.matchMedia("(min-width: 1000px)");
  const topBtn = h("button", {class: "gg-top", hidden: "", onclick: () => showGraph(grovy.session)});
  grovy.slot("header").append(topBtn);
  // topFor: the session the chip is about; topData: its answer; topSeq: the latest ask (an older answer is dropped)
  let topFor = null, topData = null, topSeq = 0, topTimer = 0;
  const drawTop = () => {
    const d = topData;
    topBtn.hidden = !(wide.matches && d && d.repo && d.base && topFor === grovy.session);
    if (topBtn.hidden) return;
    const where = d.branch || (d.head ? short(d.head) : "HEAD");
    topBtn.replaceChildren(
      ...(d.ahead ? [h("span", {class: "up"}, "↑" + d.ahead)] : []),
      ...(d.behind ? [h("span", {class: "down"}, "↓" + d.behind)] : []),
      ...(!d.ahead && !d.behind ? [h("span", {}, "=")] : []),
      h("span", {class: "base"}, d.base));
    const what = !d.ahead && !d.behind ? `is at ${d.base}`
      : [d.ahead ? `${plural(d.ahead, "commit")} ahead of` : "", d.behind ? `${plural(d.behind, "commit")} behind` : ""]
        .filter(Boolean).join(" and ") + ` ${d.base}`;
    const when = d.fetched ? `the last fetch, ${age(d.fetched)} ago` : "the last fetch";
    topBtn.title = `HEAD (${where}) ${what}, as of ${when}. Tap for the graph, to fetch, pull or push.`;
    topBtn.setAttribute("aria-label", topBtn.title);
  };
  // grovy.api, not call(): a plugin without this route (an older daemon, a git.py of your own) answers "not found",
  // which must not switch the links off too
  async function askTop(session) {
    if (!session || !wide.matches || isOff(session)) return;
    const seq = ++topSeq;
    let d = null;
    try { d = await grovy.api("/api/x/git/ahead?" + new URLSearchParams({session})); }
    catch (e) { /* busy, a blip, an older plugin: no chip, asked again at the next Stop */ }
    if (seq !== topSeq || grovy.session !== session) return;
    topData = d;
    drawTop();
  }
  // opening a session draws every past Stop at once: one ask for the lot
  const soonTop = () => { clearTimeout(topTimer); topTimer = setTimeout(() => askTop(topFor), 150); };
  wide.addEventListener("change", () => { drawTop(); if (wide.matches && !topData) soonTop(); });
  grovy.on("route", () => { topFor = null; topData = null; topSeq++; clearTimeout(topTimer); drawTop(); });
  grovy.on("update", st => {
    if (!st || !st.name || topFor === st.name) return;
    topFor = st.name;
    soonTop();
  });
  grovy.on("render", (node, e) => { if (e && e.type === "Stop" && topFor && topFor === grovy.session) soonTop(); });

  // ---- the graph
  // Lanes: each lane waits for one commit (the parent of the commit above). A commit takes the first lane waiting for
  // it (others waiting for it end there: a branch point); its first parent then takes over its lane, other parents
  // (a merge) get a lane each. Lanes keep their column, so a line is straight unless it joins or leaves a commit.
  function layout(commits) {
    const lanes = [], rows = [];
    let width = 1;
    for (const c of commits) {
      let col = lanes.indexOf(c.h);
      if (col < 0) { col = lanes.indexOf(null); if (col < 0) col = lanes.length; }
      const before = lanes.slice();
      for (let i = 0; i < lanes.length; i++) if (lanes[i] === c.h) lanes[i] = null;
      const to = [];
      c.p.forEach((p, i) => {
        let pc = i === 0 ? col : lanes.indexOf(p);
        if (pc < 0) { pc = lanes.indexOf(null); if (pc < 0) pc = lanes.length; }
        if (i > 0 && lanes[pc] === p) { to.push(pc); return; }   // already awaited: join that lane
        lanes[pc] = p; to.push(pc);
      });
      while (lanes.length && lanes[lanes.length - 1] == null) lanes.pop();
      width = Math.max(width, before.length, lanes.length, col + 1);
      rows.push({c, col, before, to});
    }
    return {rows, width};
  }
  const SVG = "http://www.w3.org/2000/svg";
  function svg(tag, attrs) {
    const e = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  }
  const laneColor = i => `var(--c${i % 6 + 1})`;
  function drawGraph({rows, width}) {
    // many lanes: closer together, so the graph never takes more than ~180px from the text (past ~80 lanes they blur)
    const lane = width > 1 ? Math.min(LANE, 160 / (width - 1)) : LANE;
    const x = i => PAD + i * lane, w = PAD * 2 + (width - 1) * lane;
    const g = svg("svg", {width: w, height: rows.length * ROW, "aria-hidden": "true"});
    const line = (x1, y1, x2, y2, color) => g.append(svg("path", {fill: "none", stroke: color, "stroke-width": 2,
      d: x1 === x2 ? `M${x1} ${y1}V${y2}` : `M${x1} ${y1}C${x1} ${(y1 + y2) / 2} ${x2} ${(y1 + y2) / 2} ${x2} ${y2}`}));
    rows.forEach((r, i) => {
      const top = i * ROW, mid = top + ROW / 2, bot = top + ROW;
      r.before.forEach((want, j) => {
        if (want == null) return;
        if (want === r.c.h) line(x(j), top, x(r.col), mid, laneColor(j));   // into this commit
        else line(x(j), top, x(j), bot, laneColor(j));                      // passing by
      });
      r.to.forEach(pc => line(x(r.col), mid, x(pc), bot, laneColor(pc)));
    });
    rows.forEach((r, i) => g.append(svg("circle", {cx: x(r.col), cy: i * ROW + ROW / 2, r: r.c.p.length > 1 ? 3.5 : 4.5,
      fill: r.c.p.length > 1 ? "var(--card)" : laneColor(r.col), stroke: laneColor(r.col), "stroke-width": 2})));
    return {node: g, width: w};
  }
  function refChip(r, head, session) {
    const cls = "gref " + r.kind + (head && r.kind === "branch" && r.name === head ? " head" : "");
    return session ? h("button", {class: cls, title: r.name, onclick: e => { e.stopPropagation(); showGraph(session, r.ref); }}, r.name)
      : h("span", {class: cls, title: r.name}, r.name);
  }

  function chips(refs, head) {   // at most two (the current branch first), then "+N": the subject must stay visible
    const sorted = refs.slice().sort((a, b) => (b.kind === "branch" && b.name === head) - (a.kind === "branch" && a.name === head));
    return [...sorted.slice(0, 2).map(r => refChip(r, head)), sorted.length > 2 ? h("span", {class: "more"}, "+" + (sorted.length - 2)) : null];
  }

  const noRepo = d => d.repo === null ? "Claude hasn't said which folder it works in yet: try again once it has replied."
    : "The folder Claude works in isn't in a git repository.";

  async function showGraph(session, ref = "", limit = 80, notice = "") {   // notice: what just happened (a push)
    if (!session) return grovy.say("Open a session first: Git shows the repository it works in.");
    const loading = h("p", {class: "gg-note"}, "Loading…");
    grovy.sheet(h("h2", {}, "Git"), loading);
    let d;
    try { d = await call(`graph?session=${enc(session)}&limit=${limit}${ref ? "&ref=" + enc(ref) : ""}`); }
    catch (e) {
      if (!loading.isConnected) return;
      return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note"}, !isOff(session) ? "Couldn't read the repository: " + e.message
        : grovy.machineOf(session) ? `The git plugin isn't running on ${grovy.machineOf(session)}: restart grovy there, and check its GROVY_PLUGINS isn't 0.`
        : "The git plugin isn't running. Restart grovy (systemctl --user restart grovy), and check GROVY_PLUGINS isn't 0."));
    }
    if (grovy.session !== session || !loading.isConnected) return;   // moved on, or closed it, while it loaded
    if (!d.repo) return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note"}, noRepo(d)));
    if (session === topFor) soonTop();   // a push, a fetch or a commit may have moved HEAD or origin since it was asked
    const pick = h("select", {"aria-label": "Show", onchange: () => showGraph(session, pick.value, limit)},
      h("option", {value: ""}, "Auto"),
      h("option", {value: "all", ...(d.ref === "all" ? {selected: ""} : {})}, "All branches"),   // not selected:false, which is still the attribute
      ...d.branches.map(b => {
        const o = h("option", {value: b.ref}, b.name);
        if (b.ref === d.ref) o.selected = true;
        return o;
      }),
      d.ref && d.ref !== "all" && !d.branches.some(b => b.ref === d.ref)
        ? h("option", {value: d.ref, selected: ""}, d.ref.replace(/^refs\/(tags\/|heads\/|remotes\/)/, (m, k) => k === "tags/" ? "Tag " : "")) : null);
    const head = h("div", {class: "gg-head"},
      d.branch ? h("span", {}, "On ", h("b", {}, d.branch)) : d.head ? h("span", {}, "Detached at ", h("b", {}, short(d.head))) : null,
      d.upstream ? h("span", {}, d.track ? `${d.track} ${d.upstream}` : `up to date with ${d.upstream}`)
        : d.unpushed ? h("span", {}, "not pushed yet") : null,
      count(d) && !d.push_to && d.push_error ? h("span", {title: d.push_error}, `${plural(count(d), "commit")} to push: ${d.push_error}`) : null,
      toPush(d) ? h("button", {class: "chip gg-push", title: `Push to ${d.push_to || "its remote"}`,
        onclick: () => pushNow(session, d, note => showGraph(session, ref, limit, note))}, `⬆ Push ${plural(toPush(d), "commit")}`) : null,
      d.ahead && d.behind ? h("button", {class: "chip gg-push", title: "Your branch and its upstream both have new commits",
        onclick: () => { grovy.closeSheet(); grovy.draft(`Rebase ${d.branch} onto ${d.upstream} and check the tests still pass.`); }},
        "Ask Claude to rebase") : null,
      d.remote && /^https?:\/\//.test(d.remote.url) ? h("a", {class: "gg-remote", href: d.remote.url, target: "_blank",
        rel: "noopener noreferrer", title: d.remote.url}, d.remote.url.replace(/^https?:\/\//, "") + " ↗") : null,
      d.changes ? h("span", {}, `${d.changes} changed file${d.changes > 1 ? "s" : ""}`) : d.changes === 0 ? h("span", {}, "clean") : null,
      pick);
    const done = notice ? h("p", {class: "gg-note gg-ok"}, notice) : null;
    const again = note => showGraph(session, ref, limit, note);
    // no remote to talk to (fetch_from is null): no chips, they could only fail
    const acts = d.fetch_from ? h("div", {class: "gg-sync"},
      ...[["fetch", d.fetched ? "Fetch · " + age(d.fetched) : "Fetch", "git fetch"], ["prune", "Fetch & prune", "git fetch --prune"],
          ...(d.upstream && d.branch && d.pull_url ? [["pull", "Pull", "git pull --ff-only"]] : []),
          ...(d.default && d.default_url && d.default !== d.branch ? [["default", `Update ${d.default}`, `git fetch origin ${d.default}:${d.default}`]] : [])]
        .map(([op, label, title]) => h("button", {class: "chip", title, onclick: () => syncNow(session, op, d, again)}, label))) : null;
    if (!d.commits.length) return grovy.sheet(h("h2", {}, "Git"), head, acts, done, h("p", {class: "gg-note"}, "No commits yet."));
    const lay = layout(d.commits), g = drawGraph(lay);
    const rows = lay.rows.map(({c}) => h("button", {class: "gg-row", style: `padding-left:${g.width + 4}px`,
      onclick: () => showCommit(session, c.h, () => showGraph(session, ref, limit))},
      h("div", {class: "s"}, ...chips(d.refs[c.h] || [], d.branch), h("span", {}, c.s)),
      h("div", {class: "m"}, h("code", {}, short(c.h)), " · ", age(c.t), " · ", c.a)));
    const more = d.commits.length >= d.limit && limit < 400
      ? h("button", {class: "chip", style: "margin-top:10px", onclick: () => showGraph(session, ref, limit * 2)}, "Show more") : null;
    grovy.sheet(h("h2", {}, "Git"), head, acts, done, h("div", {class: "gg"}, g.node, ...rows), more);
  }

  // ---- push: the current branch's commits that aren't on its remote yet (as of the last fetch)
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const count = d => d.branch && d.head ? (d.unpushed ?? d.ahead) || 0 : 0;
  const toPush = d => d.push_to ? count(d) : 0;   // no push_to: no remote, or one it mustn't push to (push_error says why)
  async function pushNow(session, d, back) {
    const n = toPush(d), list = d.outgoing || [], to = d.push_to || "its remote";
    const msg = `Push ${plural(n, "commit")} of ${d.branch} to ${to}?\n${d.push_url}`
      + (d.sets_upstream ? `\n${d.branch} will track ${to} from now on.` : "")
      + (d.behind ? `\n${to} has ${plural(d.behind, "commit")} you don't have: the push will be refused until they are pulled.` : "")
      + "\n\n" + list.map(c => `• ${short(c.h)} ${c.s}`).join("\n") + (n > list.length ? `\n…and ${n - list.length} more` : "");
    if (!await grovy.ask(msg, "Push")) return back();
    const working = h("p", {class: "gg-note"}, `Pushing to ${to}…`);
    grovy.sheet(h("h2", {}, "Git"), working);
    let r;
    try { r = await call("push", {session, branch: d.branch, head: d.head, to: d.push_to, url: d.push_url}); }
    catch (e) {
      return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note gg-bad"}, "Push failed: " + e.message),
        h("button", {class: "chip", onclick: () => back()}, "Back to Git"));
    }
    if (!r.repo) return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note"}, noRepo(r)));
    if (working.isConnected) back(`Pushed ${plural(n, "commit")} to ${r.remote}/${r.dest}.`);
  }

  // ---- fetch, fetch --prune, pull (fast-forward only) and updating origin's default branch without checking it out.
  // Fetching moves nothing of the user's, so it runs on the tap; the other two ask first.
  async function syncNow(session, op, d, back) {
    const ask = {
      pull: `Pull ${d.upstream} into ${d.branch}?\nIt fetches first, then fast-forwards: nothing is merged or rebased, and it is refused if the branch has commits of its own that the remote lacks. It also needs Claude to be idle, since the files change.`
        + (d.behind ? `\n${plural(d.behind, "commit")} behind as of the last fetch.` : "") + (d.incoming || []).map(c => `\n• ${short(c.h)} ${c.s}`).join("")
        + `\nFrom ${d.pull_url}`,
      default: `Update ${d.default} from origin?\ngit fetch origin ${d.default}:${d.default}, fast-forward only. ${d.branch || "HEAD"} and the files are untouched.\nFrom ${d.default_url}`}[op];
    if (ask && !await grovy.ask(ask, op === "pull" ? "Pull" : "Update")) return back();
    const verb = {fetch: "Fetching", prune: "Fetching and pruning", pull: "Pulling", default: `Updating ${d.default}`}[op];
    const working = h("p", {class: "gg-note"}, verb + "…");
    grovy.sheet(h("h2", {}, "Git"), working);
    let r;
    try { r = await call("sync", {session, op, branch: d.branch, head: d.head, default: d.default,
      url: op === "default" ? d.default_url : d.pull_url}); }
    catch (e) {
      return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note gg-bad"}, `${verb.split(" ")[0]} failed: ${e.message}`),
        h("button", {class: "chip", onclick: () => back()}, "Back to Git"));
    }
    if (!r.repo) return grovy.sheet(h("h2", {}, "Git"), h("p", {class: "gg-note"}, noRepo(r)));
    if (working.isConnected) back({fetch: `Fetched ${r.remote}.`, prune: `Fetched ${r.remote} and pruned.`,
      pull: r.pulled ? `Pulled ${plural(r.pulled, "commit")} into ${d.branch}.` : `${d.branch} is already up to date.`,
      default: `${r.default} is up to date with origin.`}[op]);
  }

  // ---- one commit
  function diffNode(text) {
    const pre = h("pre", {class: "gc-diff"});
    let header = false;   // between "diff --git" and the first "@@": where "--- a/x" and "+++ b/x" name files
    for (const l of text.split("\n")) {
      if (l.startsWith("diff --git")) header = true; else if (l.startsWith("@@")) header = false;
      const cls = l.startsWith("diff --git") || (header && /^(\+\+\+|---) /.test(l)) ? "f" : l.startsWith("@@") ? "h" : l.startsWith("+") ? "a" : l.startsWith("-") ? "d" : null;
      pre.append(cls ? h("span", {class: cls}, l) : l, "\n");
    }
    return pre;
  }
  // Commit messages are wrapped by hand at ~72 columns, and grovy.md keeps line breaks: on a phone every line would
  // break twice. Rejoin each paragraph's lines, but keep list items, code blocks, headings and trailers
  // ("Co-Authored-By: ...") on lines of their own.
  function reflow(text) {
    const out = [];
    let fence = null, mode = null;   // mode: what the last line can be continued as ("prose", "item") or null
    // lines of their own: indented (pasted output), heading, quote, table row, rule, trailer ("Signed-off-by: x")
    const lines = text.split("\n");
    // trailers ("Signed-off-by: x") are only in the last paragraph, as git has it: elsewhere "Note: ..." is prose
    let tail = lines.length;
    while (tail > 0 && !lines[tail - 1].trim()) tail--;
    while (tail > 0 && lines[tail - 1].trim()) tail--;
    const rule = l => /^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(l);
    let i = -1;
    const own = l => /^\s|^(#{1,6}\s|>|\|)/.test(l) || rule(l) || (i >= tail && /^[A-Z][\w-]*: \S/.test(l));
    const item = l => !rule(l) && /^\s*([-*+]|\d+[.)])\s/.test(l);
    for (const l of lines) {
      i++;
      const f = /^\s*(```|~~~)/.exec(l);
      if (f || fence) {
        if (f && (!fence || f[1] === fence)) fence = fence ? null : f[1];
        out.push(l); mode = null; continue;
      }
      const isItem = item(l);
      if (l.trim() && !isItem && (mode === "prose" ? !own(l) : mode === "item" && (/^\s/.test(l) || !own(l)))) {
        out[out.length - 1] = out[out.length - 1].replace(/\s+$/, "") + " " + l.trim();
        continue;
      }
      out.push(l);
      mode = !l.trim() ? null : isItem ? "item" : own(l) ? null : "prose";
    }
    return out.join("\n");
  }
  async function showCommit(session, hash, back) {
    const top = back ? h("button", {class: "chip", style: "margin-bottom:8px", onclick: back}, "‹ Graph") : null;
    const loading = h("p", {class: "gg-note"}, "Loading…");
    grovy.sheet(top, h("h2", {}, "Commit " + short(hash)), loading);
    let c;
    try { c = await call(`commit?session=${enc(session)}&hash=${enc(hash)}`); }
    catch (e) { return loading.isConnected && grovy.sheet(top, h("h2", {}, "Commit " + short(hash)), h("p", {class: "gg-note"}, e.message)); }
    if (grovy.session !== session || !loading.isConnected) return;
    if (!c.repo) return grovy.sheet(top, h("p", {class: "gg-note"}, noRepo(c)));
    const parent = p => h("code", {class: "gitref", role: "link", tabindex: "0", onclick: () => showCommit(session, p, back),
      onkeydown: e => { if (e.key === "Enter") showCommit(session, p, back); }}, icon("commit"), short(p));
    const files = c.files.length ? h("div", {class: "gc-files"}, ...c.files.map(f => h("div", {},
      h("span", {}, f.from ? `${f.from} → ${f.path}` : f.path),
      f.add == null ? h("span", {}, "binary") : h("span", {}, h("span", {class: "a"}, "+" + f.add), " ", h("span", {class: "d"}, "−" + f.del)))),
      c.more_files ? h("div", {}, h("span", {}, `and ${c.more_files} more`)) : null)
      : h("p", {class: "gg-note"}, c.p.length > 1 ? "No changes besides the merge itself." : "No file changes.");
    const diff = h("details", {}, h("summary", {}, "Diff" + (c.truncated ? " (cut short: too long)" : "")));
    diff.addEventListener("toggle", () => { if (diff.open && diff.children.length < 2) diff.append(diffNode(c.diff)); });
    diff.open = c.diff.length < 20000;   // a short diff is shown at once
    grovy.sheet(top, h("h2", {style: "overflow-wrap:anywhere"}, c.s || "(no message)"),
      h("div", {class: "gc-meta"}, ...c.refs.map(r => refChip(r, null, session)), h("code", {title: c.h}, short(c.h)),
        h("span", {}, c.a), h("span", {}, new Date(c.t * 1000).toLocaleString()),
        c.p.length ? h("span", {}, c.p.length > 1 ? "parents" : "parent", " ", ...c.p.flatMap((p, i) => i ? [" ", parent(p)] : [parent(p)])) : null),
      c.body ? h("div", {class: "gc-body"}, grovy.md(reflow(c.body))) : null, files, c.diff ? diff : null,
      h("button", {class: "chip", style: "margin-top:12px", onclick: () => { grovy.closeSheet(); grovy.draft(`Commit ${short(c.h)} (${c.s}): `); }},
        "Ask Claude about it"));
  }

  // ---- syntax highlighting, by Prism (vendored as extensions/prism.js, a plain library loaded before any file is
  // opened). We call Prism.tokenize and build the spans ourselves with h() — never innerHTML — so the file's
  // (untrusted) text only ever becomes text nodes. Unknown types, or Prism somehow missing, fall through to plain
  // text, and it never throws: worst case the file shows unhighlighted. Token classes are Prism's own; the CSS above
  // maps the common ones to grovy's theme colours.
  const EXT = {   // file extension -> Prism language id (the ones bundled in prism.js)
    js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "javascript", ts: "typescript", tsx: "typescript",
    json: "json", java: "java", c: "c", h: "c", cc: "cpp", cpp: "cpp", hpp: "cpp", cxx: "cpp", hxx: "cpp", cs: "csharp",
    go: "go", rs: "rust", py: "python", pyw: "python", rb: "ruby", sh: "bash", bash: "bash", zsh: "bash", sql: "sql",
    yaml: "yaml", yml: "yaml", toml: "toml", ini: "ini", cfg: "ini", conf: "ini", properties: "ini",
    tex: "latex", latex: "latex", sty: "latex", cls: "latex",   // not .bib: BibTeX isn't LaTeX (no % comments)
    css: "css", scss: "css", sass: "css", less: "css", md: "markdown", markdown: "markdown", mdx: "markdown",
    mkd: "markdown", html: "markup", htm: "markup", xml: "markup", svg: "markup", vue: "markup", xhtml: "markup",
    plist: "markup",
    // families Prism doesn't bundle a full grammar for: clike (in core) still colours comments/strings/keywords
    swift: "clike", kt: "clike", kts: "clike", scala: "clike", php: "clike", dart: "clike", m: "clike", pl: "clike",
  };
  const BY_NAME = {dockerfile: "bash", makefile: "bash", ".bashrc": "bash", ".zshrc": "bash", ".gitignore": "ini",
    ".env": "ini"};
  function langFor(path) {   // the Prism grammar for this file, or null (plain text)
    const P = window.Prism;
    if (!P) return null;
    const base = path.split("/").pop().toLowerCase();
    let id = BY_NAME[base];
    if (!id) { const dot = base.lastIndexOf("."); id = dot > 0 ? EXT[base.slice(dot + 1)] : null; }
    return id ? P.languages[id] || null : null;
  }
  // Prism.tokenize returns a tree of strings and {type, content, alias} tokens; turn it into spans with h().
  function toNodes(x) {
    if (typeof x === "string") return [x];
    if (Array.isArray(x)) return x.flatMap(toNodes);
    const alias = x.alias ? (Array.isArray(x.alias) ? x.alias.join(" ") : x.alias) : "";
    return [h("span", {class: "token " + x.type + (alias ? " " + alias : "")}, ...toNodes(x.content))];
  }
  // Prism is ~O(line-length²) per line and quadratic in some token counts, so a huge file or a very long line (a
  // minified bundle, a data-URI/base64 blob) can be slow to tokenise on the main thread. Cap both and fall back to
  // plain text past them — the file is still shown, selectable, with line numbers, just uncoloured. (A deliberately
  // pathological file within the caps can still be slow; the pane only shows the user's own repo, so that is
  // accepted — see docs/DESIGN.md.) Editors cap highlighting the same way.
  const MAX_HL = 192 * 1024, MAX_LINE = 5000;
  function longestLine(t) {
    let max = 0, last = -1;
    for (let i = 0; i < t.length; i++) if (t[i] === "\n") { if (i - last - 1 > max) max = i - last - 1; last = i; }
    return Math.max(max, t.length - last - 1);
  }
  // The latex grammar scans each `\begin{env}` of a verbatim/display-maths environment to its `\end{env}` with a
  // lazy `[\s\S]*?`; many *unclosed* ones each re-scan to end-of-file — O(n²) that the size caps don't bound (short
  // lines). A well-formed file is balanced, so bail to plain only when such `\begin` far outnumber `\end`. (doc.js
  // carries the same guard for the editable .tex pane.)
  const TEX_ENV = /\\(begin|end)\s*\{\s*(?:verbatim|lstlisting|align|eqnarray|equation|gather|math|multline)\*?\s*\}/g;
  function texRunaway(text) {
    let open = 0, m, n = 0;
    TEX_ENV.lastIndex = 0;
    while ((m = TEX_ENV.exec(text))) { open += m[1] === "begin" ? 1 : -1; if (++n > 200000) break; }
    return open > 32;
  }
  function tokensOf(text, grammar) {   // Prism's tokens, or null: unknown language, Prism missing, too big, or it threw
    if (!grammar || !window.Prism) return null;
    if (text.length > MAX_HL || longestLine(text) > MAX_LINE) return null;   // too big / too long a line: plain
    if (grammar === window.Prism.languages.latex && texRunaway(text)) return null;   // many unclosed envs: O(n²)
    try { return window.Prism.tokenize(text, grammar); }
    catch (e) { return null; }                                            // never throw: worst case unhighlighted
  }
  function highlight(text, grammar) { const t = tokensOf(text, grammar); return t ? toNodes(t) : [text]; }
  // The same tokens cut into lines (a comment or string that spans lines is one span per line, same classes; a nested
  // token stays nested inside its parent's span, as in toNodes: the stylesheet gives the innermost token its colour, where
  // the classes of all of them on one span would leave the later rule to win, e.g. a tag's colour over its attribute's),
  // for grovy.highlight: [[node, ...] per line], so a caller can lay them out as rows.
  function toLines(tokens) {
    const lines = [[]];
    const walk = (x, around) => {   // around: the classes of the tokens that hold x, outermost first
      if (typeof x === "string") {
        x.split("\n").forEach((part, i) => {
          if (i) lines.push([]);
          if (part) lines[lines.length - 1].push(around.reduceRight((inner, cls) => h("span", {class: cls}, inner), part));
        });
      } else if (Array.isArray(x)) x.forEach(y => walk(y, around));
      else walk(x.content, around.concat("token " + x.type + (x.alias ? " " + [].concat(x.alias).join(" ") : "")));
    };
    walk(tokens, []);
    return lines;
  }
  grovy.highlighter((path, text) => { const t = tokensOf(text, langFor(path)); return t && toLines(t); });
  // The highlighted text beside a line-number gutter. A trailing newline is dropped so the visible line count
  // matches `n` (and the gutter) instead of showing an extra blank line.
  function fileBody(text, n, grammar) {
    const shown = text.endsWith("\n") ? text.slice(0, -1) : text;
    const gutter = Array.from({length: n}, (_, i) => i + 1).join("\n");
    return h("div", {class: "gc-code"},
      h("pre", {class: "gc-gutter", "aria-hidden": "true"}, gutter),
      h("pre", {class: "gc-file"}, ...highlight(shown, grammar)));
  }

  // ---- one file (its current contents on disk, in the folder Claude works in)
  const bytes = n => n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB"
    : (n / 1048576).toFixed(1) + " MB";
  async function showFile(session, path) {
    if (!session) return;
    // the title is the file name; the full path sits in the meta line, below, beside the size. data-quote tells the
    // page what a selection in this pane is quoting (the full path), so a quote is attributed to the file.
    const name = path.split("/").pop() || path;
    const title = () => h("h2", {style: "overflow-wrap:anywhere", "data-quote": path}, name);
    const loading = h("p", {class: "gg-note"}, "Loading…");
    grovy.sheet({pane: true}, title(), loading);   // a full-height reading pane: room for a file's text
    let d;
    try { d = await call(`file?session=${enc(session)}&path=${enc(path)}`); }
    catch (e) { return loading.isConnected && grovy.sheet({pane: true}, title(), h("p", {class: "gg-note"}, e.message)); }
    if (grovy.session !== session || !loading.isConnected) return;
    if (!d.repo) return grovy.sheet({pane: true}, title(), h("p", {class: "gg-note"}, noRepo(d)));
    const n = d.binary || !d.text ? 0 : d.text.split("\n").length - (d.text.endsWith("\n") ? 1 : 0);
    const meta = h("div", {class: "gc-fmeta"}, h("span", {class: "gc-fpath"}, path), h("span", {}, bytes(d.size)),
      d.binary ? h("span", {}, "binary") : h("span", {}, n === 1 ? "1 line" : n + " lines"),
      d.truncated ? h("span", {}, "shown up to here (too long)") : null);
    const body = d.binary ? h("p", {class: "gg-note"}, "A binary file — not shown.")
      : d.text === "" ? h("p", {class: "gg-note"}, "Empty file.")
      : fileBody(d.text, n, langFor(path));
    // the whole file from disk, served by the session's own machine (a pc:NAME session's file is on that machine)
    const peer = session.includes(":") ? session.slice(0, session.indexOf(":") + 1) : "";
    const dl = typeof d.download === "string" && /^\/xfile\/[0-9a-f]{32}$/.test(d.download)
      ? h("a", {class: "chip", href: "/xfile/" + enc(peer) + d.download.slice(7), download: name, rel: "noopener"}, "↓ Download")
      : null;
    grovy.sheet({pane: true}, title(), meta, body,
      h("div", {class: "gc-facts"}, ...(dl ? [dl] : []),
        h("button", {class: "chip", onclick: () => { grovy.closeSheet(); grovy.draft(`In \`${path}\`: `); }},
          "Ask Claude about it")));
  }
}, {about: "⋯ → Git, and links to branches, commits and files in replies"});
