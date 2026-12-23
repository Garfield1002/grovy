// GitHub: review and merge pull requests from the phone. ⚙ → GitHub pull requests (or Alt+G) is the inbox: PRs waiting
// on your review, and the open PRs of your projects' repositories. ⋯ → GitHub lists the open PRs of the session's
// repository (in a review session, it opens that PR). A PR shows its checks, reviews, files and diff; tap a line of the
// diff to comment on it. Your review (a summary plus line comments) is a draft until you post it: Approve, Comment or
// Request changes. "Ask Claude to review" starts a session at the PR's head, in a worktree of its own, whose Claude
// writes into that same draft; you read it, change it, and post it. Merge is pinned to the commit you were shown.
// #123 and github.com PR links in Claude's replies open the PR here.
//
// A built-in extension that uses only window.grovy. Its data comes from the built-in github plugin (plugins/github.py),
// which runs the GitHub CLI (gh) over your own login. Without that plugin (GROVY_PLUGINS=0, or a daemon started before
// it existed), ⋯ → GitHub says why. To turn it off: grovy.disable("github").
grovy.extension("github", grovy => {
  const {h} = grovy;
  grovy.css(`
.gh-list { display:flex; flex-direction:column; gap:6px; margin:0 0 14px; }
.gh-row { display:block; width:100%; text-align:left; border:1px solid var(--line); background:var(--card); border-radius:10px;
  padding:8px 10px; color:var(--fg); font-size:14px; }
.gh-row:active { background:var(--code); }
.gh-row .t { font-weight:600; overflow-wrap:anywhere; }
.gh-row .s, .gh-dim { color:var(--mut); font-size:12.5px; }
.gh-sec { font-size:12px; font-weight:700; text-transform:uppercase; letter-spacing:.04em; color:var(--mut); margin:12px 0 6px; }
.gh-chip { display:inline-block; border:1px solid var(--line); border-radius:99px; padding:0 7px; font-size:11.5px; font-weight:600;
  margin-right:4px; vertical-align:1px; }
.gh-chip.ok { border-color:var(--ok); color:var(--ok); } .gh-chip.bad { border-color:var(--bad); color:var(--bad); }
.gh-pr { width:1.05em; height:1.05em; vertical-align:-.15em; margin-right:.3em; fill:none; stroke:var(--mut); stroke-width:2;
  stroke-linecap:round; stroke-linejoin:round; flex:none; }
.gh-pr.warn { stroke:var(--warn); } .gh-pr.ok { stroke:var(--ok); } .gh-pr.busy { stroke:var(--busy); } .gh-pr.bad { stroke:var(--bad); }
.gh-chip.warn { border-color:var(--warn); color:var(--warn); } .gh-chip.busy { border-color:var(--busy); color:var(--busy); }
.gh-head h2 { margin:0 0 4px; font-size:17px; overflow-wrap:anywhere; }
.gh-meta { font-size:13px; color:var(--mut); margin:0 0 10px; overflow-wrap:anywhere; }
.gh-meta code { font-size:12px; }
.gh-meta a, .gh-flash a { color:var(--acc); }
.gh-flash { border-radius:10px; padding:8px 10px; margin:0 0 10px; font-size:13.5px; overflow-wrap:anywhere; white-space:pre-wrap;
  border:1px solid var(--line); background:var(--card); }
/* on a wide screen the pane's ✕ sits in the top right corner, where the banner is: keep clear of it (not in a pinned pane, which has none) */
@media (min-width:1000px) { .gh-flash { margin-right:40px; } #sheet.pinned .gh-flash { margin-right:0; } }
.gh-flash.ok { border-color:var(--ok); } .gh-flash.bad { border-color:var(--bad); }
.gh-box { border:1px solid var(--line); border-radius:10px; background:var(--card); padding:8px 10px; margin:0 0 10px; }
.gh-box > summary { font-size:13.5px; font-weight:650; cursor:pointer; }
.gh-box .gh-body { font-size:14px; overflow-wrap:anywhere; margin-top:6px; }
.gh-det { border:1px solid var(--line); border-radius:8px; padding:4px 10px; margin:8px 0; }
.gh-det > summary { cursor:pointer; font-weight:600; }
.gh-label { font-weight:650; font-size:13.5px; margin-bottom:6px; }
.gh-check { display:flex; gap:6px; font-size:13px; padding:2px 0; } .gh-check a { color:var(--acc); }
.gh-btns { display:flex; gap:8px; flex-wrap:wrap; margin:8px 0; align-items:center; }
.gh-btn { border:1px solid var(--line); background:var(--card); border-radius:99px; padding:7px 14px; font-size:13px;
  font-weight:600; color:var(--fg); min-height:36px; }
.gh-btn:active { background:var(--code); } .gh-btn:disabled { opacity:.5; }
.gh-btn.pri { border-color:var(--acc); color:var(--acc); } .gh-btn.ok { border-color:var(--ok); color:var(--ok); }
.gh-btn.bad { border-color:var(--bad); color:var(--bad); }
.gh-ask { border:1px solid var(--acc); border-radius:10px; padding:8px 10px; margin:6px 0; font-size:13.5px; white-space:pre-wrap;
  overflow-wrap:anywhere; background:color-mix(in srgb, var(--acc) 6%, var(--card)); }
.gh-text { width:100%; box-sizing:border-box; font:inherit; font-size:14px; color:inherit; background:var(--bg);
  border:1px solid var(--line); border-radius:8px; padding:7px 8px; min-height:70px; resize:vertical; }
.gh-sel { font:inherit; font-size:13px; color:var(--fg); background:var(--card); border:1px solid var(--line); border-radius:8px; padding:5px 6px; }
.gh-warn { color:var(--warn); font-size:13px; margin:4px 0; overflow-wrap:anywhere; }
.gh-cmt { border-left:3px solid var(--line); padding:3px 8px; margin:4px 0; font-size:13px; overflow-wrap:anywhere;
  font-family:system-ui,sans-serif; white-space:normal; }
.gh-cmt.mine { border-left-color:var(--acc); background:color-mix(in srgb, var(--acc) 7%, transparent); }
.gh-cmt .who { font-weight:650; font-size:12px; color:var(--mut); margin-right:6px; }
.gh-cmt .x { float:right; border:0; background:none; color:var(--mut); font-size:14px; padding:0 4px; }
.gh-file { border:1px solid var(--line); border-radius:8px; margin:6px 0; overflow:hidden; }
.gh-file > summary { font:12.5px ui-monospace,monospace; padding:6px 8px; cursor:pointer; overflow-wrap:anywhere; background:var(--card); }
.gh-file > summary .gh-add { color:var(--ok); } .gh-file > summary .gh-del { color:var(--bad); }
.gh-diff { font:12px/1.45 ui-monospace,monospace; background:var(--code); overflow-x:auto; }
.gh-ln { display:flex; white-space:pre; min-width:max-content; }
.gh-ln.tap { cursor:pointer; }
/* !important: a theme's universal border-radius rule would round every row and break the red and green bars into pieces */
.gh-diff :is(.gh-ln, .gh-under, .n, .c) { border-radius:0 !important; }
/* the split layout: a grid of number, code, number, code; the code wraps, so there is no sideways scroll */
.gh-diff.split { display:grid; grid-template-columns:3.2em minmax(0,1fr) 3.2em minmax(0,1fr); }
.gh-sr { display:contents; }
.gh-diff.split .n { text-align:right; padding-right:6px; color:var(--mut); opacity:.7; user-select:none; -webkit-user-select:none; }
.gh-diff.split .n.rt { border-left:1px solid var(--line); }
.gh-diff.split .c { white-space:pre-wrap; overflow-wrap:anywhere; padding:0 6px; min-width:0; }
.gh-diff.split .e { background:color-mix(in srgb, var(--mut) 8%, transparent); }
.gh-diff.split .gh-add { background:color-mix(in srgb, var(--ok) 13%, transparent); }
.gh-diff.split .gh-del { background:color-mix(in srgb, var(--bad) 13%, transparent); }
.gh-diff.split .tap { cursor:pointer; }
.gh-ln.sel, .gh-diff.split .sel { outline:1px solid var(--acc); outline-offset:-1px; background:color-mix(in srgb, var(--acc) 22%, transparent) !important; }
.gh-ln .n, .gh-diff.split .n { cursor:cell; }
.gh-sr.hunk .c { grid-column:1 / -1; color:var(--busy); }
.gh-sr-under { grid-column:1 / -1; display:grid; grid-template-columns:1fr 1fr; }   /* always the whole row, or the next row slips beside it */
.gh-sr-under .gh-under.l { grid-column:1; } .gh-sr-under .gh-under.r { grid-column:2; }
.gh-sr-under .gh-under { padding-left:8px; }
.gh-ln .n { flex:none; width:3.2em; text-align:right; padding-right:6px; color:var(--mut); opacity:.7; user-select:none; -webkit-user-select:none; }
.gh-ln .c { padding-right:10px; }
.gh-ln.gh-add { background:color-mix(in srgb, var(--ok) 13%, transparent); } .gh-ln.gh-del { background:color-mix(in srgb, var(--bad) 13%, transparent); }
.gh-ln.h { color:var(--busy); }
.gh-under { padding:2px 8px 4px 6.8em; background:var(--bg); }
.gh-badge { display:inline-flex; align-items:center; gap:2px; flex:0 0 auto; font-size:13px; font-weight:600; padding:3px 9px 3px 7px;
  border-radius:99px; background:var(--card); border:1px solid var(--line); color:var(--fg); text-decoration:none; white-space:nowrap; cursor:pointer; }
.gh-badge[hidden] { display:none; }
.gh-tools { float:right; display:flex; gap:6px; margin:0 40px 0 8px; }   /* 40px: clear of the pane's ✕ */
.gh-tools.alone { margin-right:0; }   /* (no ✕ in a tab of its own) */
.gh-tools .gh-btn { display:inline-flex; align-items:center; justify-content:center; box-sizing:border-box; min-width:36px; height:32px;
  padding:0 10px; font-size:14px; line-height:1; text-decoration:none; color:inherit; }
/* a phone's pane is a sheet: no full screen, no second tab */
@media (max-width:999px) { .gh-tools { display:none; } }
.gh-badge .gh-pr { margin-right:2px; width:17px; height:17px; vertical-align:0; flex:none; }
a.ghpr, span.ghpr { color:var(--acc); cursor:pointer; text-decoration:underline dotted; text-underline-offset:3px; }`);

  // ---- talking to the plugin
  // the plugin said it isn't there (code no-plugin): wait a minute before asking that machine again (it may be loading)
  const off = {};   // machine -> until when its plugin counts as missing: per machine (a graft can lack what the gateway has)
  const sessOf = (path, body) => (body && body.session) || decodeURIComponent((String(path).match(/[?&]session=([^&]*)/) || [])[1] || "");
  const offM = m => Date.now() < (off[m || ""] || 0);   // m: a machine's name, or none for this one
  const isOff = s => offM(grovy.machineOf(s));   // s: a session name, or none for this machine
  // machine: where a route with no session runs (a graft's name; none: this one). In a body it is taken out (the plugin
  // never sees it); a "pc:NAME" session goes to pc on its own.
  async function call(path, body, machine) {
    if (body && body.machine !== undefined) { machine = body.machine; body = Object.assign({}, body); delete body.machine; }
    const m = machine || grovy.machineOf(sessOf(path, body)) || "";
    try {
      const r = await grovy.api("/api/x/github/" + path, body, machine ? {machine} : undefined);
      off[m] = 0;
      if (path === "merge" || path === "ready") loadBadge(true);   // the session's badge shows it now, not in two minutes
      return r;
    }
    catch (e) { if (grovy.isNoPlugin(e, m || null)) off[m] = Date.now() + 60000; throw e; }
  }
  const get = (path, args) => {
    const {machine, ...rest} = args || {};   // (machine: null for this computer)
    return call(path + "?" + new URLSearchParams(Object.assign({_: Date.now()}, rest)), undefined, machine);
  };
  const note = (msg, cls = "gh-dim") => h("p", {class: cls}, msg);
  const offMsg = (e, m) => grovy.isNoPlugin(e, m || null)   // m: the machine asked (none: this one)
    ? "The GitHub plugin isn't loaded (restart grovy after updating)." : e.message;
  const ago = t => {
    const s = (Date.now() - Date.parse(t)) / 1000;
    if (!isFinite(s)) return "";
    return s < 3600 ? Math.max(1, Math.round(s / 60)) + " min ago" : s < 86400 ? Math.round(s / 3600) + " h ago"
      : Math.round(s / 86400) + " d ago";
  };
  const safeUrl = u => typeof u === "string" && /^https:\/\//.test(u) ? u : null;
  const ext = (url, text) => safeUrl(url) ? h("a", {href: url, target: "_blank", rel: "noopener noreferrer"}, text) : null;
  const on = (cond, name) => cond ? {[name]: ""} : {};   // h() sets any attribute it's given, false included
  // A pull-request glyph (drawn here, not GitHub's logo), coloured by state: open, merged, closed, or grey for a draft.
  // p.flag ("conflicts" or "failing", from the session badge) adds a small mark in the corner and warns in colour.
  function prGlyph(p) {
    const NS = "http://www.w3.org/2000/svg", el = (tag, a) => {
      const e = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(a)) e.setAttribute(k, v);
      return e;
    };
    const tone = p.flag === "failing" ? "bad" : p.flag === "conflicts" ? "warn"
      : p.state === "MERGED" ? "busy" : p.state === "CLOSED" ? "bad" : p.draft ? "" : "ok";
    const svg = el("svg", {viewBox: "0 0 24 24", class: "gh-pr" + (tone ? " " + tone : ""), "aria-hidden": "true"});
    svg.append(el("circle", {cx: 6, cy: 5.5, r: 2.5}), el("circle", {cx: 6, cy: 18.5, r: 2.5}), el("path", {d: "M6 8v8"}),
      el("circle", {cx: 18, cy: 18.5, r: 2.5}), el("path", {d: "M18 16V9.5a3 3 0 0 0-3-3h-4.5M13 4l-2.5 2.5L13 9"}));
    // a cross (conflicts) or an exclamation mark (failing checks): shapes, so colour isn't the only sign
    if (p.flag === "conflicts") svg.append(el("path", {d: "M17.5 1.5l4.5 4.5m0-4.5L17.5 6"}));
    if (p.flag === "failing") svg.append(el("path", {d: "M20 1.2v3.3M20 6.2v.3"}));
    return svg;
  }
  const chip = (text, tone) => h("span", {class: "gh-chip" + (tone ? " " + tone : "")}, text);
  const checkChip = c => !c ? null : c.fail ? chip("✗ " + c.fail + " failing", "bad")
    : c.pending ? chip("● " + c.pending + " running", "warn") : c.pass ? chip("✓ checks", "ok") : null;
  const reviewChip = r => r === "APPROVED" ? chip("approved", "ok") : r === "CHANGES_REQUESTED" ? chip("changes requested", "bad")
    : r === "REVIEW_REQUIRED" ? chip("review required", "warn") : null;
  const openSession = name => { grovy.closeSheet(); location.hash = "#/s/" + name; };
  const short = sha => (sha || "").slice(0, 7);

  // A pane that loads: its "Loading…" node stands for it. If that node is gone by the time the answer comes (the user
  // closed the pane or opened something else), the answer is dropped instead of popping up over whatever is there.
  let shown = null;   // the PR pane last drawn: {root, ctx, number} (open while root is still in the page)
  let alone = false;   // this page is a tab opened by ↗: the PR is all there is (full screen, nothing to close)
  // o: {full, pinned}; with neither the pane stays as it was (a redraw of a full screen pane stays full)
  const paneOpts = (o = {}) => Object.assign({pane: true}, o.full ? {full: true} : {}, o.pinned ? {pinned: true} : {});
  function loading(title, o) {
    const n = note("Loading…");
    grovy.sheet(paneOpts(o), title, n);
    return n;
  }
  const show = (marker, ...nodes) => { if (marker.isConnected) grovy.sheet({pane: true}, ...nodes); };

  function prRow(p, ctx, label) {
    return h("button", {class: "gh-row", onclick: () => openPR(ctx(p), p.number, {url: p.url})},
      h("div", {class: "t"}, prGlyph(p), "#" + p.number + " " + p.title),
      h("div", {class: "s"}, p.draft ? chip("draft") : null, checkChip(p.checks), reviewChip(p.review),
        (p.sessions || []).length ? chip("Claude reviewing", "busy") : null,
        [label, p.slug, p.author, p.updated && ago(p.updated)].filter(Boolean).join(" · ")));
  }

  // ---- the inbox (⚙ → GitHub pull requests, Alt+G)
  const INBOX_WAIT = 15000;   // one machine that doesn't answer must not hold the others back
  async function openInbox() {
    const title = h("h2", {}, "Pull requests");
    // every machine that may have the plugin (a graft known to lack it is skipped); this computer too on a mixed trunk
    const asked = grovy.machines().filter(m => grovy.machineHas(m.name, "github") !== false);
    if (!asked.length) return grovy.sheet({pane: true}, title, note("No machine has the GitHub plugin."));
    const marker = loading(title);
    const ask = async m => {
      if (m.state === "offline") throw new Error("offline");   // connecting/stale: its link may still carry the request
      if (offM(m.name)) throw new Error("The GitHub plugin isn't available.");
      if (asked.length === 1) return get("inbox", {machine: m.name});   // nobody to hold back: the route's own deadline
      let t;
      try { return await Promise.race([get("inbox", {machine: m.name}), new Promise((_, no) => { t = setTimeout(() => no(new Error("no answer")), INBOX_WAIT); })]); }
      finally { clearTimeout(t); }
    };
    const got = await Promise.all(asked.map(m => ask(m).then(r => ({m, r}), e => ({m, e}))));
    const ok = got.filter(g => g.r), many = ok.length > 1;   // a machine's name on rows only when several answered
    const nameOf = m => m.name || "this computer";
    // rows carry their machine: a PR on two machines is two rows, and each is opened and acted on where it was found
    const rows = key => ok.flatMap(g => (g.r[key] || []).filter(p => p && p.repo).map(p => ({p, m: g.m})))
      .sort((a, b) => String(b.p.updated || "").localeCompare(String(a.p.updated || "")));
    const row = ({p, m}) => prRow(p, () => ({repo: p.repo, machine: m.name}), many ? nameOf(m) : null);
    const sec = (name, list, empty) => [h("div", {class: "gh-sec"}, name + (list.length ? " · " + list.length : "")),
      list.length ? h("div", {class: "gh-list"}, ...list.map(row)) : note(empty)];
    const nRepos = new Set(ok.flatMap(g => g.r.repos || [])).size;   // two machines with the same project: one repo
    const skipped = [...new Set(ok.flatMap(g => g.r.skipped || []))];
    const errs = got.filter(g => g.e).map(g => {
      const msg = offMsg(g.e, g.m.name);
      // the hub's own words may already name it ("pc: ...", "pc is offline ...")
      const named = g.m.name && (msg.startsWith(g.m.name + ":") || msg.startsWith(g.m.name + " "));
      return note(asked.length === 1 && !g.m.name || named ? msg : nameOf(g.m) + ": " + msg, "gh-warn");
    });
    show(marker, title, ...errs,
      ...(ok.length ? [...sec("Review requested", rows("review_requested"), "Nothing waits on your review."),
        ...sec("On your projects' repos", rows("projects"),
          nRepos ? "No open pull requests on " + nRepos + (nRepos > 1 ? " repositories." : " repository.")
            : "None of your projects has a github.com remote."),
        skipped.length ? note("Not searched (not github.com): " + skipped.join(", ")) : null] : []),
      h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: openInbox}, "Refresh")));
  }

  // ---- the session's repository (⋯ → GitHub)
  const NO_FOLDER = "grovy doesn't know this session's folder yet — once Claude has run, try again.";
  const NO_REPO = "This session's folder isn't a clone of a GitHub repository.";
  async function openRepo() {
    const s = grovy.session;
    if (!s) return;
    const title = h("h2", {}, "GitHub");
    if (isOff(s)) return grovy.sheet({pane: true}, title, note("The GitHub plugin isn't available."));
    const marker = loading(title);
    let r;
    try { r = await get("prs", {session: s}); } catch (e) { return show(marker, title, note(offMsg(e, grovy.machineOf(s)), "gh-warn")); }
    if (!marker.isConnected) return;
    if (r.repo === null) return show(marker, title, note(NO_FOLDER));
    if (r.repo === false) return show(marker, title, note(NO_REPO));
    if (r.review_of) return openPR({session: s}, r.review_of);
    show(marker, h("h2", {}, r.repo.slug), h("div", {class: "gh-meta"}, ext(r.url, "Open on GitHub")),
      r.prs.length ? h("div", {class: "gh-list"}, ...r.prs.map(p => prRow(p, () => ({session: s}))))
        : note("No open pull requests."),
      h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: openRepo}, "Refresh"),
        h("button", {class: "gh-btn", onclick: openInbox}, "All pull requests")));
  }

  // ---- descriptions and comments: GitHub-flavoured text. grovy.md does the Markdown; this adds what GitHub's renderer
  // also takes and PR bodies lean on: HTML comments (templates are full of them), task boxes, and a safe subset
  // of HTML. Only a whitelist of tags is rewritten, into Markdown or into <details> built here; anything else (a
  // <script>, `Vec<T>`) stays literal text or is dropped, and nothing is ever parsed as HTML. Code is left alone.
  // gfm:begin (pure string functions: tests/test_github_badge.py runs them in node)
  const CODE_RE = /((?:^|\n)[ \t]*(```+|~~~+)[^\n]*\n[\s\S]*?(?:\n[ \t]*\2[^\n]*(?=\n|$)|$))|(`+)[^`](?:(?!\n[ \t]*\n)[\s\S])*?\3(?!`)/g;   // (a code span never crosses a blank line)
  function masked(text, fn) {   // fn(text) with fenced blocks and `code spans` hidden from it, then put back
    const kept = [];
    const t = fn(text.replace(CODE_RE, m => { kept.push(m); return "\u0000" + (kept.length - 1) + "\u0000"; }));
    return t.replace(/\u0000(\d+)\u0000/g, (_, i) => kept[+i]);
  }
  const ENT = {amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", hellip: "…", mdash: "—", ndash: "–"};
  const decode = t => t.replace(/&(?:#(\d{1,6})|#x([0-9a-f]{1,5})|([a-z]{2,6}));/gi, (m, d, x, n) =>
    n ? ENT[n.toLowerCase()] ?? m : String.fromCodePoint(+(d || parseInt(x, 16)) || 63));
  const isHttp = u => /^https?:\/\/[^\s<>"]+$/i.test(u);
  const attr = (tag, name) => { const m = tag.match(new RegExp("\\b" + name + "\\s*=\\s*(?:\"([^\"]*)\"|'([^']*)')", "i")); return m ? decode(m[1] ?? m[2]) : ""; };
  // (a backslash after <!: the page loader refuses a literal opener, and the two are equal in a regex)
  const stripComments = text => masked(text, t => t.replace(/<!\--[\s\S]*?(?:-->|$)/g, ""));
  function htmlToMarkdown(text) {
    return masked(stripComments(text), t => {
      t = t.replace(/<(script|style|iframe|object|embed|svg)\b[\s\S]*?(?:<\/\1\s*>|$)/gi, "")
        // images: a linked image keeps its alt as the link text; a bare one shows its alt
        .replace(/\[!\[([^\]]*)\]\([^)\s]*\)\]\(/g, (m, a) => "[🖼 " + (a || "image") + "](")
        .replace(/!\[([^\]]*)\]\((https?:\/\/[^\s)]+)\)/g, (m, a, u) => "[🖼 " + (a || "image") + "](" + u + ")")
        .replace(/<img\b[^>]*>/gi, tag => "🖼 " + (attr(tag, "alt") || "image"))
        .replace(/<a\b([^>]*)>([\s\S]*?)<\/a\s*>/gi, (m, a, inner) => {
          const u = attr("<a " + a + ">", "href"), txt = inner.replace(/<\/?[A-Za-z][^>]*>/g, "").replace(/[\[\]]/g, "").trim();
          return isHttp(u) ? "[" + (txt || u) + "](" + u + ")" : txt;
        })
        .replace(/<pre\b[^>]*>([\s\S]*?)<\/pre\s*>/gi, (m, c) => "\n\n```\n" + decode(c.replace(/<\/?[A-Za-z][^>]*>/g, "")).replace(/^\n|\n$/g, "") + "\n```\n\n")
        .replace(/<h([1-6])\b[^>]*>([\s\S]*?)<\/h\1\s*>/gi, (m, n, c) => "\n\n" + "#".repeat(n) + " " + c.replace(/\s+/g, " ").trim() + "\n\n")
        .replace(/<hr\b[^>]*>/gi, "\n\n---\n\n")
        .replace(/<br\b[^>]*>/gi, "\n")
        .replace(/<\/?(?:p|div|center|section|article|figure|figcaption|blockquote|table|ul|ol|summary|details)\b[^>]*>/gi, "\n\n")
        .replace(/<li\b[^>]*>/gi, "\n- ").replace(/<\/li\s*>/gi, "")
        .replace(/<\/tr\s*>/gi, "\n\n").replace(/<\/t[dh]\s*>/gi, "   ")
        .replace(/<\/?(?:b|strong)\b[^>]*>/gi, "**").replace(/<\/?(?:i|em)\b[^>]*>/gi, "*")
        .replace(/<\/?(?:s|del|strike)\b[^>]*>/gi, "~~").replace(/<\/?(?:code|tt|kbd)\b[^>]*>/gi, "`")
        .replace(/<\/?(?:sub|sup|span|font|small|big|mark|u|ins|abbr|picture|source|thead|tbody|tfoot|tr|td|th|caption|colgroup|col|dl|dt|dd)\b[^>]*>/gi, "")
        .replace(/^(\s*[-*+]\s+)\[([ xX])\](?=\s)/gm, (m, b, c) => b + (c === " " ? "☐" : "☑"));
      return decode(t);
    });
  }
  // The text split into {md} runs and {details: {open, summary, body}} blocks (nested ones stay in their body).
  function ghBlocks(src) {
    const lines = src.split("\n"), out = [];
    let buf = [], fence = null;
    const flush = () => { if (buf.length) out.push({md: buf.join("\n")}); buf = []; };
    const fenceOf = l => (l.match(/^\s*(```+|~~~+)/) || [])[1];
    for (let i = 0; i < lines.length; i++) {
      const l = lines[i], f = fenceOf(l);
      if (f) fence = !fence ? f : f[0] === fence[0] && f.length >= fence.length ? null : fence;
      const m = !f && !fence && l.match(/^\s*<details\b([^>]*)>(.*)$/i);
      if (!m) { buf.push(l); continue; }
      flush();
      let depth = 1, body = [], tail = "", seg = m[2], k = i, inFence = null;
      for (;; ) {
        const g = fenceOf(seg);
        if (g) inFence = !inFence ? g : g[0] === inFence[0] && g.length >= inFence.length ? null : inFence;
        if (!inFence) depth += (seg.match(/<details\b/gi) || []).length - (seg.match(/<\/details\s*>/gi) || []).length;
        if (depth <= 0) {   // this line holds the closing tag: what follows it goes on as text
          const at = seg.search(/<\/details\s*>(?![\s\S]*<\/details\s*>)/i);
          body.push(seg.slice(0, at)); tail = seg.slice(at).replace(/^<\/details\s*>/i, ""); break;
        }
        body.push(seg);
        if (++k >= lines.length) break;   // never closed: it runs to the end, as on GitHub
        seg = lines[k];
      }
      let inner = body.join("\n");
      const sm = inner.match(/^\s*<summary\b[^>]*>([\s\S]*?)<\/summary\s*>/i);
      if (sm) inner = inner.slice(sm[0].length);
      out.push({details: {open: /\bopen\b/i.test(m[1]), summary: sm ? sm[1].trim() : "", body: inner}});
      if (tail.trim()) buf.push(tail);
      i = k;
    }
    flush();
    return out;
  }
  // gfm:end
  function ghNodes(src, depth = 0) {   // DOM nodes for GitHub-flavoured text
    const md = t => grovy.md(htmlToMarkdown(t), {widgets: false});   // a PR's text is untrusted: no widget buttons
    const out = [];
    for (const b of depth > 4 ? [{md: src}] : ghBlocks(depth ? src : stripComments(src))) {   // comments first: one may hold a <details>
      if (b.md !== undefined) { if (b.md.trim()) out.push(...md(b.md).childNodes); continue; }
      const sum = md(b.details.summary || "Details"), first = sum.firstChild;
      out.push(h("details", Object.assign({class: "gh-det"}, on(b.details.open, "open")),
        h("summary", {}, ...(first && first.nodeName === "P" ? first.childNodes : sum.childNodes)), ...ghNodes(b.details.body, depth + 1)));
    }
    return out;
  }
  const ghText = src => h("div", {class: "md"}, ...ghNodes(String(src == null ? "" : src).replace(/\r\n?/g, "\n")));

  // ---- the diff
  // Unified or split (side by side): one choice for every PR, kept in the browser; split only where there is room
  // a diff line's CSS class: never a bare "a" (core's `.a` is an assistant message, with margins that split the green bars)
  const KIND = {a: "gh-add", d: "gh-del", c: "", h: "h"};
  const SPLIT_KEY = "grovy-github-split";
  const canSplit = () => typeof matchMedia === "function" && matchMedia("(min-width: 1000px)").matches;
  let wantSplit = false;
  try { wantSplit = localStorage.getItem(SPLIT_KEY) === "1"; } catch (e) { /* no storage: unified */ }
  // The files a reviewer folded away, per PR: {"repo#N": {path: fingerprint of that file's diff when it was folded}}.
  // A fold holds only while the file's diff is the one that was folded (a new commit that touches it shows it open
  // again, since it is not what was reviewed); the oldest PRs go past 40.
  const FOLD_KEY = "grovy-github-folded";
  const FOLD_PRS = 40;
  const foldsRead = () => { try { const v = JSON.parse(localStorage.getItem(FOLD_KEY)); return v && typeof v === "object" && !Array.isArray(v) ? v : {}; } catch (e) { return {}; } };
  const fingerprint = f => { let x = 5381; for (const l of f.lines) for (const c of l.k + l.text + "\n") x = ((x * 33) ^ c.charCodeAt(0)) >>> 0; return x.toString(36) + "." + f.lines.length; };
  function foldSet(pr, path, fp) {   // fp: null opens it again
    const all = foldsRead(), mine = all[pr] && typeof all[pr] === "object" ? all[pr] : {};
    if (fp) mine[path] = fp; else delete mine[path];
    delete all[pr];
    if (Object.keys(mine).length) all[pr] = mine;   // re-added last: the most recently used
    for (const k of Object.keys(all).slice(0, -FOLD_PRS)) delete all[k];
    try { localStorage.setItem(FOLD_KEY, JSON.stringify(all)); } catch (e) { /* kept for this page only */ }
  }
  // A path as git prints it on a ---/+++ line or after "rename to": the tab git adds after a name with a space removed,
  // and its C-style quoting ("a/\303\251.txt") undone.
  function gitPath(t) {
    if (t.endsWith("\t")) t = t.slice(0, -1);
    if (t.length < 2 || t[0] !== '"' || t[t.length - 1] !== '"') return t;
    const bytes = [], body = t.slice(1, -1), esc = {t: 9, n: 10, r: 13, a: 7, b: 8, f: 12, v: 11, '"': 34, "\\": 92};
    for (let i = 0; i < body.length; i++) {
      if (body[i] === "\\" && /^[0-7]{3}$/.test(body.slice(i + 1, i + 4))) { bytes.push(parseInt(body.slice(i + 1, i + 4), 8)); i += 3; }
      else if (body[i] === "\\" && body[i + 1] in esc) { bytes.push(esc[body[i + 1]]); i++; }
      else bytes.push(...new TextEncoder().encode(body[i]));
    }
    return new TextDecoder().decode(new Uint8Array(bytes));
  }
  function parseDiff(text) {
    const files = [];
    let f = null, old = 0, nw = 0, header = false;
    for (const l of text.split("\n")) {
      if (l.startsWith("diff --git ")) {
        // the name, for a file with no ---/+++ lines (binary, mode-only, a pure rename): "a/X b/X" when it's simple
        const m = l.slice(11).match(/^a\/(.+) b\/(.+)$/);
        f = {path: null, guess: m && m[1] === m[2] ? m[2] : null, lines: [], commentable: false};
        files.push(f); header = true; continue;
      }
      if (!f) continue;
      if (header) {
        if (l.startsWith("rename to ")) f.guess = gitPath(l.slice(10));
        else if (l.startsWith("--- ")) { const p = gitPath(l.slice(4)); f.oldPath = p.startsWith("a/") ? p.slice(2) : null; }
        else if (l.startsWith("+++ ")) { const p = gitPath(l.slice(4)); f.path = p.startsWith("b/") ? p.slice(2) : f.oldPath; }
        else if (l.startsWith("@@")) header = false;
        if (header) continue;
      }
      const m = l.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (m) { old = +m[1]; nw = +m[2]; f.lines.push({k: "h", text: l}); continue; }
      if (l[0] === "+") f.lines.push({k: "a", text: l, n: nw++, side: "RIGHT"});
      else if (l[0] === "-") f.lines.push({k: "d", text: l, o: old++, side: "LEFT"});
      else if (l[0] === " ") f.lines.push({k: "c", text: l, o: old++, n: nw++, side: "RIGHT"});
    }
    for (const x of files) {
      x.commentable = !!x.path;   // only a file whose name git spelled out on its ---/+++ lines takes comments
      x.path = x.path || x.guess || "(unnamed file)";
    }
    return files;
  }

  // ---- one pull request
  async function openPR(ctx, number, opts = {}) {
    const title = h("h2", {}, "#" + number);
    if (offM(grovy.machineOf(ctx.session) || ctx.machine)) return grovy.sheet(paneOpts(opts), title, note("The GitHub plugin isn't available."),
      ext(opts.url, "Open on GitHub") || "");
    const marker = loading(title, opts);
    let p;
    try { p = await get("pr", Object.assign({number}, ctx)); }
    catch (e) { return show(marker, title, note(offMsg(e, grovy.machineOf(ctx.session) || ctx.machine), "gh-warn"), ext(opts.url, "Open on GitHub") || ""); }
    if (p.repo === null) return show(marker, title, note(NO_FOLDER));
    if (!p.repo || !p.repo.full) return show(marker, title, note(NO_REPO));
    if (!marker.isConnected) return;
    drawPR(Object.assign({repo: p.repo.full}, ctx.session ? {session: ctx.session} : {}, ctx.machine ? {machine: ctx.machine} : {}), number, p, opts.flash, opts.focus);
  }

  // focus: "review" or "merge" scrolls the pane to that box as it opens (the quick actions of a review session)
  function drawPR(ctx, number, p, flash, focus) {
    // ctx names the repository outright from here on (a review session can end while the pane is open); its session
    // or machine says which machine runs the plugin, so its answers' session names are that machine's own: here()
    // makes them "pc:NAME" before they are opened or sent back (a bare name would reach a same-named local session)
    const mach = grovy.machineOf(ctx.session) || ctx.machine;
    const here = n => mach ? mach + ":" + n : n;
    let draft = Object.assign({body: "", comments: [], version: 0}, p.draft_review || {});
    const open = p.state === "OPEN";
    const canWrite = ["WRITE", "MAINTAIN", "ADMIN"].includes(p.permission);
    const mine = p.viewer && p.author === p.viewer;
    const flashBox = h("div", {});
    const say = (text, tone) => {
      flashBox.replaceChildren(...(text ? [h("div", {class: "gh-flash" + (tone ? " " + tone : "")}, text)] : []));
      if (text) flashBox.scrollIntoView({block: "nearest"});
    };
    if (flash) say(flash.text, flash.tone);
    // Re-read the PR and redraw this pane, if it is still the one showing.
    const root = h("div", {});
    const reload = async message => {
      let q;
      try { q = await get("pr", Object.assign({number}, ctx)); } catch (e) { return root.isConnected && say(e.message, "bad"); }
      if (root.isConnected) drawPR(ctx, number, q, message);
    };
    // Buttons that act are disabled while one action runs.
    const actions = [];
    const act = (label, cls, run) => {
      const b = h("button", {class: "gh-btn" + (cls ? " " + cls : ""), onclick: async () => {
        if (actions.some(x => x.disabled)) return;
        actions.forEach(x => { x.disabled = true; });
        try { await run(b); } finally { actions.forEach(x => { x.disabled = false; }); }
      }}, label);
      actions.push(b);
      return b;
    };
    // A yes/no inside the pane, under the button that asked (grovy.ask would replace the pane).
    const confirmIn = (anchor, text) => new Promise(resolve => {
      const box = h("div", {class: "gh-ask"}, text, h("div", {class: "gh-btns"},
        h("button", {class: "gh-btn pri", onclick: () => { box.remove(); resolve(true); }}, "Yes"),
        h("button", {class: "gh-btn", onclick: () => { box.remove(); resolve(false); }}, "Cancel")));
      anchor.after(box);
      box.scrollIntoView({block: "nearest"});
    });

    // header
    const stateChip = p.state === "MERGED" ? chip("merged", "busy") : p.state === "CLOSED" ? chip("closed", "bad")
      : p.draft ? chip("draft") : chip("open", "ok");
    // full screen, or the same PR in a tab of its own (the link is read back by the route handler below)
    const tabUrl = location.origin + location.pathname + "#/pr/" + encodeURIComponent(p.repo.full) + "/" + number +
      (mach ? "/" + encodeURIComponent(mach) : "") + (ctx.session ? "?session=" + encodeURIComponent(ctx.session) : "");   // (the session it came from: "Send to Claude" goes there)
    const fsIcon = () => { fsBtn.textContent = grovy.paneFull(null) ? "⤡" : "⤢"; };   // (Esc leaves full screen without telling us)
    const fsBtn = h("button", {class: "gh-btn", title: "Full screen (Esc leaves it)", "aria-label": "Full screen", onmouseover: fsIcon, onfocus: fsIcon,
      onclick: () => { fsBtn.textContent = grovy.paneFull() ? "⤡" : "⤢"; }}, grovy.paneFull(null) ? "⤡" : "⤢");
    let spl = wantSplit && canSplit();
    const splitBtn = h("button", {class: "gh-btn", title: "Show the diff side by side, or in one column", onclick: () => {
      // the switch redraws every file, which would throw away a comment being written (and what "More lines" waits for)
      if (diffBox.querySelector("textarea")) return say("Add or cancel the comment you're writing first, then switch the layout.", "bad");
      wantSplit = !wantSplit; spl = wantSplit && canSplit();
      try { localStorage.setItem(SPLIT_KEY, wantSplit ? "1" : "0"); } catch (e) { /* kept for this page only */ }
      splitBtn.textContent = wantSplit ? "Unified" : "Split";
      painted.forEach(repaint => repaint());
    }}, wantSplit ? "Unified" : "Split");
    const head = h("div", {class: "gh-head"}, h("div", {class: "gh-tools" + (alone ? " alone" : "")}, splitBtn, ...(alone ? [] : [fsBtn,
      h("a", {class: "gh-btn", href: tabUrl, target: "_blank", rel: "noopener", title: "Open in a new tab", "aria-label": "Open in a new tab"}, "↗")])),
      h("h2", {}, prGlyph(p), "#" + p.number + " " + p.title),
      h("div", {class: "gh-meta"}, stateChip, reviewChip(p.review), checkChip(p.check_counts),
        p.repo.slug + " · " + (p.author || "?") + " · ", h("code", {}, (p.fork ? p.fork + ":" : "") + (p.head || "?")),
        " → ", h("code", {}, p.base || "?"), " · +" + (p.additions || 0) + " −" + (p.deletions || 0) + " · ",
        ext(p.url, "GitHub")));

    // checks, description, conversation
    const counts = p.check_counts || {};
    const checks = (p.checks || []).length ? h("details", Object.assign({class: "gh-box"}, on(counts.fail > 0, "open")),
      h("summary", {}, "Checks: " + ["pass", "fail", "pending", "skip"].filter(k => counts[k])
        .map(k => counts[k] + " " + {pass: "passed", fail: "failing", pending: "running", skip: "skipped"}[k]).join(", ")),
      ...p.checks.map(c => h("div", {class: "gh-check"},
        h("span", {}, {pass: "✓", fail: "✗", pending: "●", skip: "–"}[c.state]),
        c.url ? ext(c.url, c.name) : h("span", {}, c.name)))) : null;
    const desc = h("details", Object.assign({class: "gh-box"}, on(p.body && p.body.length < 1500, "open")),
      h("summary", {}, "Description"), h("div", {class: "gh-body"}, p.body ? ghText(p.body) : note("No description.")));
    const reviews = p.reviews || [], comments = p.comments || [];
    const talk = (reviews.length || comments.length) ? h("details", {class: "gh-box"},
      h("summary", {}, "Reviews and comments (" + (reviews.length + comments.length + (p.more_comments || 0)) + ")"),
      ...reviews.map(v => h("div", {class: "gh-cmt"}, h("span", {class: "who"}, (v.author || "?") + " · " +
        (v.state || "").toLowerCase().replace(/_/g, " ")), v.body ? ghText(v.body) : null)),
      p.more_comments ? note(p.more_comments + " older comments on GitHub") : null,
      ...comments.map(c => h("div", {class: "gh-cmt"}, h("span", {class: "who"}, (c.author || "?") + " · " + ago(c.at)),
        ghText(c.body)))) : null;

    // Claude
    const claudeKids = [h("div", {class: "gh-label"}, "Claude")];
    for (const name of p.sessions || []) {
      const row = h("div", {class: "gh-btns"}, h("code", {}, name),
        h("button", {class: "gh-btn", onclick: () => openSession(here(name))}, "Open"),
        act("Close", "bad", async () => {
          if (!(await confirmIn(row, `Close ${name}? Its session and worktree go; the draft review stays.`))) return;
          try { await call("close", {session: here(name)}); } catch (e) { return say(e.message, "bad"); }
          await reload({text: name + " closed.", tone: "ok"});
        }));
      claudeKids.push(row);
    }
    if ((p.closed_sessions || []).length)
      claudeKids.push(note("Closed now that the PR is " + (p.state || "").toLowerCase() + ": " + p.closed_sessions.join(", ")));
    if (open && p.local && p.head_sha) {
      const askBtn = act(p.sessions && p.sessions.length ? "Review again (fresh session)" : "Ask Claude to review", "pri",
        b => askClaude(b, false));
      claudeKids.push(h("div", {class: "gh-btns"}, askBtn));
    } else if (open) claudeKids.push(note("To have Claude review it, clone " + p.repo.slug + " as one of your projects (＋ → New project)."));
    const claudeBox = h("div", {class: "gh-box"}, ...claudeKids);
    async function askClaude(b, confirm) {
      say("Fetching the PR and starting a review session…");
      let r;
      try { r = await call("ask", Object.assign({number, head: p.head_sha}, ctx, confirm ? {confirm} : {})); }
      catch (e) { return say(e.message, "bad"); }
      if (r.risky) {
        say("");
        const ok = await confirmIn(b.parentNode, "This PR changes files Claude Code loads when it starts, and can act " +
          "on:\n" + r.risky.join("\n") + "\n\nThe review session starts without the PR's project settings and MCP " +
          "servers, but CLAUDE.md-style instructions are still read, as your own. Start it anyway?");
        return ok ? askClaude(b, r.risky) : null;   // the yes covers exactly this list
      }
      const left = r.left && r.left.length ? ` (${r.left.map(here).join(", ")} is still working: it closes once it's done.)` : "";
      await reload({text: `${here(r.started)} is reviewing #${number}: open it from here, or wait for its draft below.` + left, tone: "ok"});
    }

    // the draft review: edited one change at a time (the plugin keeps it; Claude may be adding to it meanwhile)
    const lineComments = h("div", {});
    const staleBox = h("div", {});
    const summary = h("textarea", {class: "gh-text", placeholder: "Summary of your review (markdown)"});
    summary.value = draft.body || "";
    let bodyTimer = null, bodySave = null, bodyFailed = false, chain = Promise.resolve();
    const takeDraft = d => {
      if (!d) return;
      draft = Object.assign({body: "", comments: [], version: 0}, d);
      if (document.activeElement !== summary && summary.value !== draft.body) summary.value = draft.body || "";
      drawDraft(); drawDiffMarks();
    };
    // one change at a time, in order: an older summary can't land after a newer one
    const op = args => {
      const run = chain.then(async () => {
        const r = await call("draft", Object.assign({number}, ctx, args));
        if (root.isConnected) takeDraft(r.draft_review);
        return r;
      });
      chain = run.catch(() => {});
      return run;
    };
    const saveBody = () => {
      clearTimeout(bodyTimer); bodyTimer = null;
      bodySave = op({op: "body", body: summary.value}).then(() => { bodyFailed = false; },
        e => { bodyFailed = true; say("The summary wasn't saved: " + e.message, "bad"); });
      return bodySave;
    };
    const flushBody = async () => { if (bodyTimer) await saveBody(); else if (bodySave) await bodySave; };
    summary.addEventListener("input", () => { clearTimeout(bodyTimer); bodyTimer = setTimeout(saveBody, 600); });
    summary.addEventListener("blur", () => { if (bodyTimer) saveBody(); });
    const stale = () => [...new Set(draft.comments.map(c => c.commit).filter(c => c && c !== p.head_sha))];
    // A draft comment, where it is listed or sits under its line: with ✎ to edit it in place (and ✕ in the list). While
    // one is being edited, `editing` holds its text, so a redraw (Claude adding a comment, say) keeps what was typed.
    let editing = null;   // {id, text, fresh, where}
    const redrawComments = () => { drawDraft(); drawDiffMarks(); };
    function mineNode(c, who, body, where) {   // where: "list" (the review box) or "line" (under its line)
      if (editing && editing.id === c.id && editing.where === where) {   // (one box at a time: not in both places)
        const t = h("textarea", {class: "gh-text"});
        t.value = editing.text;
        t.addEventListener("input", () => { editing.text = t.value; });
        if (editing.fresh) { editing.fresh = false; setTimeout(() => t.focus(), 0); }
        return h("div", {class: "gh-cmt mine"}, h("span", {class: "who"}, who), t, h("div", {class: "gh-btns"},
          h("button", {class: "gh-btn pri", onclick: async e => {
            if (!editing.text.trim()) return say("A comment needs some text.", "bad");
            e.target.disabled = true;
            try { await op({op: "edit", id: c.id, body: editing.text.trim()}); editing = null; redrawComments(); }
            catch (err) { e.target.disabled = false; say(err.message, "bad"); }
          }}, "Save"),
          h("button", {class: "gh-btn", onclick: () => { editing = null; redrawComments(); }}, "Cancel")));
      }
      return h("div", {class: "gh-cmt mine"},
        open && where === "list" ? h("button", {class: "x", "aria-label": "Remove", onclick: () =>
          op({op: "remove", id: c.id}).catch(e => say(e.message, "bad"))}, "✕") : null,
        open ? h("button", {class: "x", "aria-label": "Edit", title: "Edit", onclick: () => {
          editing = {id: c.id, text: c.body, fresh: true, where}; redrawComments();
        }}, "✎") : null,
        h("span", {class: "who"}, who), body);
    }
    function drawDraft() {
      lineComments.replaceChildren(...draft.comments.map(c => mineNode(c, (c.by === "claude" ? "Claude" : "You") + " · " + c.path + ":" + lines(c) +
          (c.side === "LEFT" ? " (old)" : "") + (c.commit && c.commit !== p.head_sha ? " · on " + short(c.commit) : ""), c.body, "list")));
      const old = stale();
      staleBox.replaceChildren(...(old.length ? [h("p", {class: "gh-warn"}, "Some comments were written on " +
        old.map(short).join(", ") + "; the PR is now at " + short(p.head_sha) + ", so their lines may have moved. " +
        "Remove them, or review again for a fresh look.")] : []));
    }
    async function post(event, b) {
      await flushBody();
      if (bodyFailed) return say("Your summary isn't saved yet, so nothing was posted: edit it to try again.", "bad");
      const n = draft.comments.length, old = stale();
      const what = {approve: "Approve", comment: "Comment on", request_changes: "Request changes on"}[event];
      if (!(await confirmIn(b.parentNode, `${what} #${number} on GitHub, as you? Posts the summary` +
        (n ? ` and ${n} line comment${n > 1 ? "s" : ""}` : "") + ` on commit ${short(p.head_sha)}.` +
        (old.length ? `\n\nCareful: some comments were written on an older commit.` : "")))) return;
      say("Posting…");
      try {   // the summary on screen goes too: the plugin refuses if the saved one differs (Claude changed it)
        await call("review", Object.assign({number, event, head: p.head_sha, version: draft.version, body: summary.value,
          stale_ok: true}, ctx));
      }
      catch (e) {
        if (/changed since you looked/.test(e.message)) return reload({text: e.message, tone: "bad"});
        return say(e.message, "bad");
      }
      await reload({text: {approve: "Approved.", comment: "Review posted.", request_changes: "Changes requested."}[event], tone: "ok"});
    }
    // Send the draft to Claude instead: to the session this pane was opened from, else to each review session of this PR
    async function sendClaude(to, b) {
      await flushBody();
      if (bodyFailed) return say("Your summary isn't saved yet, so nothing was sent: edit it to try again.", "bad");
      const n = draft.comments.length;
      if (!draft.body.trim() && !n) return say("Nothing to send yet: write a summary or comment on a line first.", "bad");
      say("Sending…");
      const withSummary = !!summary.value.trim();
      try {
        const r = await call("send", Object.assign({number}, ctx, {head: p.head_sha, version: draft.version, body: summary.value, session: to}));
        takeDraft(r.draft_review);
        say(`Sent to ${to}: ` + [r.sent ? `${r.sent} line comment${r.sent === 1 ? "" : "s"}` : "", withSummary ? "the summary" : ""].filter(Boolean).join(" and ") + ".", "ok");
      } catch (e) {
        // a computer whose grovy started before "send" existed knows no such route: say what to do, not just "not found"
        const m = /not found$/i.test(e.message) ? e.message + " — that computer's grovy needs a restart to get Send to Claude." : e.message;
        reload({text: m, tone: "bad"});   // (the plugin put the comments back, which changes the draft: show it as it is)
      }
    }
    const targets = ctx.session ? [ctx.session] : (p.sessions || []).map(here);
    const canReview = open && !!p.head_sha;
    const reviewBox = canReview ? h("div", {class: "gh-box"},
      h("div", {class: "gh-label"}, "Your review (draft until you post it)"),
      staleBox, summary, lineComments, note("Tap a line in the diff below to comment on it; drag over the line numbers to comment on several."),
      h("div", {class: "gh-btns"},
        mine ? null : act("Approve", "ok", b => post("approve", b)),
        act("Comment", "", b => post("comment", b)),
        mine ? null : act("Request changes", "bad", b => post("request_changes", b))),
      targets.length ? h("div", {class: "gh-btns"}, ...targets.map(to => act(targets.length > 1 ? "Send to " + to : "Send to Claude", "pri", b => sendClaude(to, b)))) : null,
      targets.length ? null : note("To send these to Claude instead, open the PR from its session (or ask Claude to review it)."),
      mine ? note("It's your own PR: GitHub only lets you comment on it.") : null) : null;

    // merge
    let mergeBox = null;
    if (open && !p.draft && canWrite && (p.methods || []).length && p.head_sha) {
      const sel = h("select", {class: "gh-sel"}, ...p.methods.map(m => h("option", {value: m},
        {squash: "Squash and merge", merge: "Merge commit", rebase: "Rebase and merge"}[m])));
      if (p.method) sel.value = p.method;
      const del = h("input", {type: "checkbox"});
      del.checked = !!p.delete_branch;
      const warnings = () => [counts.fail && counts.fail + " check(s) failing",
        counts.pending && counts.pending + " check(s) still running",
        p.review && p.review !== "APPROVED" && "it isn't approved", p.mergeable === "CONFLICTING" && "it has conflicts"].filter(Boolean);
      async function merge(auto, b) {
        const w = warnings().filter(x => !(auto && /running/.test(x)));
        if (!(await confirmIn(b.parentNode, (auto ? `Merge #${number} when its checks pass` : `Merge #${number} now`) +
          ` (${sel.selectedOptions[0].textContent.toLowerCase()}, ${p.head} → ${p.base}), only if it's still at ` +
          `${short(p.head_sha)}?` + (del.checked ? " The branch is deleted on GitHub." : "") +
          (w.length ? "\n\nCareful: " + w.join("; ") + "." : "")))) return;
        say("Merging…");
        let r;
        try { r = await call("merge", Object.assign({number, method: sel.value, head: p.head_sha, delete_branch: del.checked, auto}, ctx)); }
        catch (e) { return say(e.message, "bad"); }
        const head = auto ? "GitHub merges it once the checks pass." : r.merged ? "Merged."
          : "GitHub took the merge but hasn't merged it yet (a merge queue?)" + (r.output ? ": " + r.output : ".");
        await reload({text: head + (r.notes && r.notes.length ? "\n" + r.notes.join("\n") : ""), tone: "ok"});
      }
      mergeBox = h("div", {class: "gh-box"}, h("div", {class: "gh-label"}, "Merge"),
        p.auto_merge ? note("Merge when ready is on: GitHub merges it once its checks pass.") : null,
        warnings().length ? h("p", {class: "gh-warn"}, "Careful: " + warnings().join("; ") + ".") : null,
        h("div", {class: "gh-btns"}, sel, h("label", {class: "gh-dim"}, del, " delete branch")),
        h("div", {class: "gh-btns"}, act("Merge", "pri", b => merge(false, b)),
          counts.pending && !p.auto_merge ? act("Merge when ready", "", b => merge(true, b)) : null));
    }

    // a draft can't be merged (GitHub refuses): it gets "Ready for review" instead of the merge box
    let readyBox = null;
    if (open && p.draft && (canWrite || mine)) {
      readyBox = h("div", {class: "gh-box"}, h("div", {class: "gh-label"}, "Draft"),
        note("This pull request is a draft: it can't be merged until it's ready for review."),
        h("div", {class: "gh-btns"}, act("Ready for review", "pri", async b => {
          if (!(await confirmIn(b.parentNode, `Mark #${number} as ready for review? Its reviewers may be notified.`))) return;
          say("Marking it ready…");
          try { await call("ready", Object.assign({number}, ctx)); } catch (e) { return say(e.message, "bad"); }
          await reload({text: "Ready for review.", tone: "ok"});
        })));
    }

    // files and diff
    const others = new Map();   // "path:SIDE:line" -> [inline comments by others]
    for (const c of p.inline || []) { const k = c.path + ":" + c.side + ":" + c.line; if (!others.has(k)) others.set(k, []); others.get(k).push(c); }
    const diffBox = h("div", {});
    const rows = new Map();   // "path:SIDE:line" -> the marks container under that row (a composer sits beside it)
    const painted = new Set();   // the redraw of every file shown, for when the layout changes
    function drawDiffMarks() {
      for (const [k, marks] of rows) {
        const own = draft.comments.filter(c => c.path + ":" + c.side + ":" + c.line === k && (!c.commit || c.commit === p.head_sha));
        marks.replaceChildren(...(others.get(k) || []).map(c => h("div", {class: "gh-cmt"},
          h("span", {class: "who"}, (c.author || "?") + (c.start_line ? " · lines " + lines(c) : "")), ghText(c.body))),
          ...own.map(c => mineNode(c, (c.by === "claude" ? "Claude" : "You") + " · draft" + (c.start_line ? " · lines " + lines(c) : ""), ghText(c.body), "line")));
        marks.parentNode.hidden = !marks.parentNode.querySelector(".gh-cmt, textarea");
      }
    }
    // A comment box under cell c (its end line); `start`: its first line, for a comment over several lines; `carry`: text
    // already typed. "More lines" waits for a tap on another line of the same side of the same hunk and widens the comment
    // to it; its hint sits in the comment box (the banner at the top of the pane would scroll the diff away).
    let extend = null;
    const lines = c => c.start_line ? c.start_line + "–" + c.line : String(c.line);
    function composer(c, start, carry) {
      if (c.under.querySelector("textarea")) return;
      const ranged = start != null && start < c.line;
      const t = h("textarea", {class: "gh-text", placeholder: "Comment on " + c.path + ":" + lines({line: c.line, start_line: ranged && start})});
      if (carry) t.value = carry;
      const hint = note("Tap the other end of the comment: a line on the same side of the same hunk.");
      hint.hidden = true;
      const done = () => { if (extend && extend.box === box) extend = null; box.remove(); drawDiffMarks(); };   // (not another box's wait)
      const box = h("div", {}, t, hint, h("div", {class: "gh-btns"},
        h("button", {class: "gh-btn pri", onclick: async e => {
          if (!t.value.trim()) return;
          e.target.disabled = true;
          try {
            await op({op: "add", commit: p.head_sha, comment: Object.assign({path: c.path, line: c.line, side: c.side, body: t.value.trim()},
              ranged ? {start_line: start} : {})});
            done();
          } catch (err) { e.target.disabled = false; say(err.message, "bad"); }
        }}, "Add to review"),
        h("button", {class: "gh-btn", title: "Tap another line to include it (or drag over the line numbers)", onclick: () => {
          if (extend) extend.hint.hidden = true;   // only one box waits at a time
          extend = {c, start: ranged ? start : c.line, box, t, hint}; hint.hidden = false;
        }}, "More lines"),
        h("button", {class: "gh-btn", onclick: done}, "Cancel")));
      c.under.hidden = false;
      c.under.append(box);
      t.focus();
    }
    // Syntax colours, by file name (the git extension supplies them through grovy.highlight; without it, none). The old
    // side (context and removed lines) and the new side (context and added ones) are each coloured as one text, so a
    // string or comment that runs over several lines is right. Returns a Map: diff line -> its nodes, a copy per call.
    // ponytail: a file's hunks are joined as if adjacent; a string left open across the gap between two can bleed.
    function highlightFile(f) {
      const out = new Map();
      for (const keep of ["d", "a"]) {   // old first, then new: a context line takes the new side's colours
        const rows = f.lines.filter(l => l.k === "c" || l.k === keep);
        const res = rows.length && grovy.highlight(f.path, rows.map(l => l.text.slice(1)).join("\n"));
        if (res && res.length === rows.length) rows.forEach((l, i) => out.set(l, res[i]));
      }
      return l => (out.get(l) || [l.text.slice(1)]).map(n => typeof n === "string" ? n : n.cloneNode(true));
    }
    // One file's rows, in the unified layout (one column, two number gutters) or the split one (old file left, new file
    // right: a run of removed lines sits beside the run of added lines that follows it). A commentable line is a "cell":
    // {side, line, under (where its comments and composer go)}; a context line has two, one per side.
    function drawFile(f) {
      const box = h("div", {class: "gh-diff" + (spl ? " split" : "")});
      if (!f.lines.length) return box.append(h("div", {class: "gh-ln h"}, h("span", {class: "c"}, " (no text changes to show: binary, renamed or mode only)"))) || box;
      const tappable = canReview && f.commentable, code = highlightFile(f);
      let hunk = 0, drag = null;
      const cells = [];   // every line that takes a comment, in order
      const cell = (side, line) => {
        const marks = h("div", {}), c = {path: f.path, side, line, hunk, marks, under: null, els: []};
        rows.set(f.path + ":" + side + ":" + line, marks);
        cells.push(c);
        return c;
      };
      const underOf = (...cs) => { const u = h("div", {class: "gh-under", hidden: ""}, ...cs.map(c => c.marks)); cs.forEach(c => { c.under = u; }); return u; };
      // a tap: a comment on that line, or (after "More lines") the other end of the comment being written
      const pick = c => {
        if (!tappable) return;
        const e = extend;
        if (e && e.c.path === c.path && e.c.side === c.side && e.c.hunk === c.hunk) {
          extend = null;
          const end = c.line >= e.c.line ? c : e.c, text = e.t.value;
          e.box.remove(); drawDiffMarks();
          return composer(end, Math.min(e.start, c.line), text);
        }
        if (e) { e.hint.hidden = true; extend = null; }   // a tap elsewhere (another hunk, side or file): not the other end, so no longer waiting for one
        composer(c);
      };
      // Dragging over the line numbers with the mouse: the lines between where it went down and where it comes up, on
      // that side of that hunk (GitHub takes a range within one hunk), become one comment.
      const between = (a, b) => cells.filter(x => x.side === a.side && x.hunk === a.hunk && x.line >= Math.min(a.line, b.line) && x.line <= Math.max(a.line, b.line));
      const shade = on => { if (drag) between(drag.from, drag.to).forEach(x => x.els.forEach(e => e.classList.toggle("sel", on))); };
      const down = (c, e) => { if (tappable && e.button === 0) { e.preventDefault(); drag = {from: c, to: c}; shade(true); } };
      const over = (cs, e) => {
        if (!drag) return;
        if (e.buttons === 0) { shade(false); drag = null; return; }   // let go somewhere else: no longer dragging
        const c = cs.find(x => x.side === drag.from.side && x.hunk === drag.from.hunk);
        if (c && c !== drag.to) { shade(false); drag.to = c; shade(true); }
      };
      const up = () => {
        if (!drag) return;
        shade(false);
        const {from, to} = drag; drag = null;
        if (from === to) return;   // a plain click: the line's own click opens the comment
        const [lo, hi] = from.line < to.line ? [from, to] : [to, from];
        composer(hi, lo.line);
      };
      const drags = (cs) => ({onmouseover: e => over(cs, e), onmouseup: up});
      const num = x => h("span", {class: "n"}, x != null ? String(x) : "");
      if (!spl) {
        for (const l of f.lines) {
          if (l.k === "h") { hunk++; box.append(h("div", {class: "gh-ln h"}, num(), num(), h("span", {class: "c"}, l.text))); continue; }
          const cs = l.k === "d" ? [cell("LEFT", l.o)] : l.k === "a" ? [cell("RIGHT", l.n)] : [cell("RIGHT", l.n), cell("LEFT", l.o)];
          const old = cs.find(c => c.side === "LEFT"), nw = cs.find(c => c.side === "RIGHT");
          const gut = (x, c) => h("span", Object.assign({class: "n"}, c && tappable ? {onmousedown: e => down(c, e)} : {}), x != null ? String(x) : "");
          const row = h("div", Object.assign({class: "gh-ln " + KIND[l.k] + (tappable ? " tap" : ""), onclick: () => pick(cs[0])}, drags(cs)),
            gut(l.o, old), gut(l.n, nw), h("span", {class: "c"}, l.text[0], ...code(l)));
          cs.forEach(c => { c.els = [row]; });
          box.append(row, underOf(...cs));
        }
        return box;
      }
      // split: every row has four cells (number, code, number, code) in a grid, so the columns line up and the code wraps
      const half = (l, kind, c, rt) => {
        if (!l) return [h("span", {class: "n e" + rt}, ""), h("span", {class: "c e"}, "")];
        kind = KIND[kind] || "x";   // (a context line: not the code cells' class "c")
        const tap = c && tappable ? Object.assign({onclick: () => pick(c)}, drags([c])) : {};
        const nEl = h("span", Object.assign({class: "n " + kind + rt + (tap.onclick ? " tap" : "")}, tap, tap.onclick ? {onmousedown: e => down(c, e)} : {}), String(rt ? l.n : l.o));   // each side's own number
        const cEl = h("span", Object.assign({class: "c " + kind + (tap.onclick ? " tap" : "")}, tap), ...code(l));
        if (c) c.els = [nEl, cEl];
        return [nEl, cEl];
      };
      const pair = (L, R) => {
        const cl = L && cell("LEFT", L.o), cr = R && cell("RIGHT", R.n);
        const ul = cl && h("div", {class: "gh-under l", hidden: ""}, cl.marks), ur = cr && h("div", {class: "gh-under r", hidden: ""}, cr.marks);
        if (cl) cl.under = ul;
        if (cr) cr.under = ur;
        box.append(h("div", {class: "gh-sr"}, ...half(L, L && L.k, cl, ""), ...half(R, R && R.k, cr, " rt")), h("div", {class: "gh-sr-under"}, ul, ur));
      };
      let dels = [], adds = [];
      const flush = () => { for (let i = 0; i < Math.max(dels.length, adds.length); i++) pair(dels[i], adds[i]); dels = []; adds = []; };
      for (const l of f.lines) {
        if (l.k === "h") { flush(); hunk++; box.append(h("div", {class: "gh-sr hunk"}, h("span", {class: "c h"}, l.text))); }
        else if (l.k === "d") dels.push(l);
        else if (l.k === "a") adds.push(l);
        else { flush(); pair(l, l); }
      }
      flush();
      return box;
    }
    function fileNode(f) {
      const add = f.lines.filter(l => l.k === "a").length, del = f.lines.filter(l => l.k === "d").length;
      const title = h("summary", {}, f.path + " ", h("span", {class: "gh-add"}, "+" + add), " ", h("span", {class: "gh-del"}, "−" + del));
      const d = h("details", {class: "gh-file"}, title);
      const paint = () => {
        for (const k of [...rows.keys()]) if (k.startsWith(f.path + ":")) rows.delete(k);   // the old rows' comment spots go with them
        d.replaceChildren(title, drawFile(f));
        drawDiffMarks();
      };
      const fp = fingerprint(f), pr = ctx.repo.toLowerCase() + "#" + number;
      let was;   // what the page set or the reviewer last chose: a "toggle" that differs is the reviewer's
      d.addEventListener("toggle", () => {
        if (d.open && d.children.length <= 1) { paint(); painted.add(paint); }
        if (d.open !== was) { was = d.open; foldSet(pr, f.path, d.open ? null : fp); }
      });
      const marked = [...others.keys(), ...draft.comments.map(c => c.path + ":")].some(k => k.startsWith(f.path + ":"));
      const folded = ((foldsRead()[pr] || {})[f.path]) === fp;   // folded before, and unchanged since
      d.open = !folded && (marked || f.lines.length < 80);
      was = d.open;
      return d;
    }
    async function loadDiff() {
      diffBox.replaceChildren(note("Loading the diff…"));
      let r;
      // the PR's answer carries its diff (one round trip); a daemon from before that is asked for it
      try { r = p.diff || await get("diff", Object.assign({number}, ctx)); if (r.error) throw new Error(r.error); } catch (e) { return diffBox.replaceChildren(note(e.message, "gh-warn")); }
      if (!root.isConnected) return;
      const files = parseDiff(r.diff || "");
      diffBox.replaceChildren(h("div", {class: "gh-sec"}, "Files · " + (p.changed_files || files.length)),
        ...(r.truncated ? [h("p", {class: "gh-warn"}, "The diff is too long to show whole: the rest is on GitHub.")] : []),
        ...files.map(fileNode));
    }

    drawDraft();
    root.append(flashBox, head, open ? "" : note(p.state === "MERGED" ? "Merged " + ago(p.merged) + "." : "Closed " + ago(p.closed) + "."),
      checks || "", desc, talk || "", claudeBox, reviewBox || "", readyBox || "", mergeBox || "",
      open && !canWrite && p.permission ? note("You can't merge here (your access: " + p.permission.toLowerCase() + ").") : "",
      diffBox, h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: () => reload()}, "Refresh"),
        h("button", {class: "gh-btn", onclick: openInbox}, "All pull requests")));
    grovy.sheet({pane: true}, root);
    shown = {root, ctx, number};
    const target = focus === "review" ? reviewBox : focus === "merge" ? mergeBox : null;
    if (target) target.scrollIntoView({block: "start"});   // no focus: on a phone it would pop the keyboard over it
    else if (focus) {   // say why the box isn't there
      const st = (p.state || "").toLowerCase();
      say(!open ? `This PR is ${st}: there's nothing to ${focus === "review" ? "review" : "merge"}.`
        : p.draft && focus === "merge" ? "It's a draft: mark it ready for review before merging."
        : !p.head_sha ? "grovy couldn't read the PR's head commit: refresh, or open it on GitHub."
        : !canWrite ? "You can't merge it from here" + (p.permission ? " (your access: " + p.permission.toLowerCase() + ")." : ".")
        : "GitHub allows no merge method grovy can use on this repository.", "bad");
    }
    loadDiff();
  }

  // ---- #123 and PR links in Claude's replies
  const PR_URL = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/pull\/(\d+)(?:[/?#].*)?$/;
  // A PR number never starts with 0 (so #000, #000000 aren't one), and one right after a colour word is a colour code:
  // "background #333", "colours: #111111 and #222", "set the fill to #456". Code spans are skipped (SKIP).
  const NUM = /(^|[\s(\[,;:])#([1-9]\d{0,5})(?=$|[\s).,;:!?\]])/g;
  const COLOUR = /\b(?:colou?rs?|background|foreground|bg|fg|fill|stroke|border|outline|shadow|hex|rgba?|palette|shades?|tint|hue)\b(?:[\s:=,]|\b(?:is|was|to|of|from|and|or|like|as|then)\b|#[0-9a-f]{3,8}\b)*$/i;
  const prNumbers = text => [...text.matchAll(NUM)].filter(m => !COLOUR.test(text.slice(0, m.index + m[1].length)));
  const SKIP = "pre, code, a, button, textarea, svg, math, .katex, .ghpr";
  const MISS_TTL = 5 * 60000, FAIL_TTL = 60000;
  // session -> {cache: Map(number -> {info, at}), queue: Set, waiting: [text nodes], timer, busy}
  const per = new Map();
  grovy.on("route", () => per.clear());   // a #number that wasn't a PR yet may be one by the time you come back
  const state = s => { if (!per.has(s)) per.set(s, {cache: new Map(), queue: new Set(), waiting: [], timer: null, busy: false}); return per.get(s); };
  function linkNodes(s, st) {
    const left = [];
    for (const t of st.waiting) {
      if (!t.parentNode) continue;
      const parts = [];
      let last = 0, unsure = false;
      for (const m of prNumbers(t.data)) {
        const c = st.cache.get(m[2]);
        if (!c) { unsure = true; continue; }
        if (!c.info) continue;
        const at = m.index + m[1].length, n = m[2];
        const go = () => openPR({session: s}, n);
        parts.push(t.data.slice(last, at), h("span", {class: "ghpr", title: c.info.title, role: "link", tabindex: "0",
          onclick: go, onkeydown: e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } }}, "#" + n));
        last = at + 1 + n.length;
      }
      if (parts.length) {
        const tail = document.createTextNode(t.data.slice(last));
        t.replaceWith(...parts, tail);
        if (unsure) left.push(tail);   // a number in it is still being looked up
      } else if (unsure) left.push(t);
    }
    st.waiting = left;
  }
  // The numbers of every message drawn in a moment go to the plugin together, 30 at a time, one request at a time.
  async function flush(s) {
    const st = state(s);
    st.timer = null;
    if (st.busy || !st.queue.size) return;
    const nums = [...st.queue].slice(0, 30);
    nums.forEach(n => st.queue.delete(n));
    st.busy = true;
    try {
      const r = await call("resolve", {session: s, numbers: nums});
      for (const n of nums) st.cache.set(n, {info: (r.found || {})[n] || null, at: Date.now()});
    } catch (e) {
      for (const n of nums) st.cache.set(n, {info: null, at: Date.now() - MISS_TTL + FAIL_TTL});   // try again in a minute
    } finally { st.busy = false; }
    if (per.get(s) !== st) return;
    linkNodes(s, st);
    if (st.queue.size) st.timer = setTimeout(() => flush(s), 50);
  }
  grovy.on("render", node => {
    if (isOff(grovy.session)) return;
    for (const a of node.querySelectorAll("a[href]")) {
      const m = (a.getAttribute("href") || "").match(PR_URL);
      if (!m || a.dataset.ghpr) continue;
      a.dataset.ghpr = "1";
      a.classList.add("ghpr");
      a.addEventListener("click", e => {
        if (e.ctrlKey || e.metaKey || e.shiftKey) return;   // still opens on GitHub when asked to
        e.preventDefault();
        openPR(Object.assign({repo: `github.com/${m[1]}/${m[2]}`}, grovy.session ? {session: grovy.session} : {}), m[3], {url: a.href});   // its pane links to GitHub if it fails
      });
    }
    const s = grovy.session;
    if (!s) return;
    const st = state(s);
    const walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, {acceptNode: t =>
      t.parentElement && t.parentElement.closest(SKIP) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT});
    let found = false;
    for (let t; (t = walk.nextNode());) {
      const nums = prNumbers(t.data).map(m => m[2]);
      if (!nums.length) continue;
      found = true;
      st.waiting.push(t);
      for (const n of nums) {
        const c = st.cache.get(n);
        if (!c || (!c.info && Date.now() - c.at > MISS_TTL)) { st.cache.delete(n); st.queue.add(n); }
      }
    }
    if (!found) return;
    if (!st.queue.size) return linkNodes(s, st);
    if (!st.timer && !st.busy) st.timer = setTimeout(() => flush(s), 100);
  });

  // ---- a review session: once Claude is idle (its draft written), Post review / Merge just above the message box, each
  // opening the PR at that box (its PR itself is the session badge, below). Nothing is posted or merged
  // from here: the pane's own buttons still ask first.
  grovy.css(`
.gh-quick { display:flex; gap:8px; margin:0 0 8px; }
.gh-quick[hidden] { display:none; }
.gh-quick .btn { flex:1; min-height:38px; font-size:13px; }`);
  // rv: {session, number} when the open session is a review session; asked: the session looked up (or being looked up)
  // this visit; retryAt: after a failed lookup, when to ask again
  let rv = null, asked = null, retryAt = 0;
  const openRv = focus => { if (rv && rv.session === grovy.session) openPR({session: rv.session}, rv.number, {focus}); };
  const quickBtn = (label, cls, focus) => h("button", {class: "btn" + (cls ? " " + cls : ""), onclick: () => openRv(focus)}, label);
  const quick = h("div", {class: "gh-quick", hidden: ""}, quickBtn("Post review", "allow", "review"), quickBtn("Merge", "", "merge"));
  grovy.slot("composer").append(quick);
  const hideAll = () => { rv = null; quick.hidden = true; };
  grovy.on("route", () => { hideAll(); asked = null; retryAt = 0; });
  grovy.on("update", async s => {
    // only a session this plugin started (issue.tag) is asked about, once per visit
    if (!s || !s.issue || s.issue.tag !== "github") return hideAll();
    if (rv && rv.session === s.name) { quick.hidden = !s.accepts_input; return; }
    if (asked === s.name || Date.now() < retryAt) return;
    asked = s.name;
    let r;
    // grovy.api, not call(): a daemon running an older plugin (not restarted yet, or a peer's) answers "not found",
    // which must not mark the whole plugin missing
    try { r = await grovy.api("/api/x/github/review_of?" + new URLSearchParams({session: s.name})); }
    catch (e) {   // busy, a network blip, an older plugin: ask again at a later update
      if (asked === s.name) { asked = null; retryAt = Date.now() + 30000; }
      return;
    }
    const of = r && r.review_of;
    if (!of || grovy.session !== s.name) return;
    rv = {session: s.name, number: of.number};
    const now = grovy.state;   // the state now, not the one the lookup started from: Claude may have stopped meanwhile
    quick.hidden = !(now && now.name === s.name && now.accepts_input);
  });

  // ---- the session's badge: the PR of the branch it works on (#N and its state) after the status pill; tap it for the
  // PR here. Asked when a session opens and when a turn ends (a PR is usually made or pushed during one). Nothing
  // shows without gh, a login or a PR; a hiccup (the plugin answers an error) leaves the badge as it was.
  const badge = h("a", {class: "gh-badge", hidden: "", target: "_blank", rel: "noopener noreferrer"});   // a link: Ctrl/⌘/Shift/middle-click open GitHub
  grovy.slot("header").append(badge);
  const BADGE = {
    open: {state: "OPEN", words: "open"}, draft: {state: "OPEN", draft: true, words: "draft"},
    conflicts: {state: "OPEN", flag: "conflicts", words: "has merge conflicts"},
    failing: {state: "OPEN", flag: "failing", words: "has failing checks"},
    merged: {state: "MERGED", words: "merged"}, closed: {state: "CLOSED", words: "closed"}};
  const BADGE_EVERY = 120000;   // a session that stays open: asked again this often (not while the page is hidden)
  let badgeSeq = 0, lastState = null, badgeTimer = 0;
  function showBadge(pr) {
    const b = pr && BADGE[pr.state];
    badge.hidden = !b;
    if (!b) return;
    badge.title = `Pull request #${pr.number} ${b.words}: ${pr.title || ""}`.trim();
    badge.setAttribute("aria-label", `Pull request ${pr.number}, ${b.words}: open it`);
    if (safeUrl(pr.url)) badge.setAttribute("href", pr.url); else badge.removeAttribute("href");
    badge.onclick = e => {
      if (e && (e.ctrlKey || e.metaKey || e.shiftKey)) return;   // asked for GitHub itself: the browser opens the link
      if (e && e.preventDefault) e.preventDefault();
      openPR({repo: pr.repo, session: grovy.session}, pr.number, {url: pr.url});   // session: a peer's is asked on the peer
    };
    badge.replaceChildren(prGlyph(b), h("span", {class: "gh-num"}, "#" + pr.number));   // icon-only on a phone (see context-bar.js)
  }
  async function loadBadge(fresh, retry = true) {
    const s = grovy.session;
    if (!s || isOff(s)) return;
    const me = ++badgeSeq;
    try {
      // grovy.api, not get()/call(): a daemon still running an older plugin (not restarted yet, or a peer's) answers
      // "not found" for this route, which must not mark the whole plugin missing (only the code no-plugin does)
      const r = await grovy.api("/api/x/github/current?" + new URLSearchParams(Object.assign({_: Date.now(), session: s}, fresh ? {fresh: 1} : {})));
      if (me === badgeSeq) showBadge(r && r.pr);
    } catch (e) {   // silent: the badge stays as it was. Turned away as busy: once more in a few seconds
      if (e && e.code === "no-plugin") off[grovy.machineOf(s) || ""] = Date.now() + 60000;   // that machine has no plugin at all
      if (retry && /still running/.test(e && e.message)) setTimeout(() => { if (me === badgeSeq) loadBadge(fresh, false); }, 5000);
    }
  }
  // the tab ↗ opens: #/pr/HOST%2FOWNER%2FNAME/NUMBER[/MACHINE][?session=NAME], the PR full screen (a bad one is ignored).
  // Only where there is room for a side pane: a phone's pane is a sheet closed by tapping its backdrop, and a pinned pane
  // has no backdrop (nor ✕ or Esc). The session is the one the PR was opened from: Send to Claude goes to it.
  grovy.on("route", () => {
    const m = location.hash.match(/^#\/pr\/([^/?]+)\/(\d+)(?:\/([^/?]+))?(?:\?(.*))?$/);
    let repo = "", machine = "", session = "";
    alone = false;
    try {
      repo = m ? decodeURIComponent(m[1]) : ""; machine = m && m[3] ? decodeURIComponent(m[3]) : "";
      session = m && m[4] ? new URLSearchParams(m[4]).get("session") || "" : "";
    } catch (e) { return; }
    if (!m || !/^[\w.-]+(\/[\w.-]+){2}$/.test(repo) || !/^[\w-]{0,16}$/.test(machine)) return;
    alone = true;
    const ctx = Object.assign({repo}, machine ? {machine} : {}, /^(?:[\w-]{1,16}:)?[\w-]{1,64}$/.test(session) ? {session} : {});
    openPR(ctx, m[2], {full: canSplit(), pinned: canSplit()});
  });
  // A session remembers its PR pane: leaving it (to another session, or home) with the pane open, and coming back, opens it
  // again, full screen or not as it was. A pane closed before leaving is forgotten. (In this page only: a reload forgets.)
  const memory = new Map();   // session -> {ctx, number, full}
  grovy.on("beforeroute", () => {   // the pane is still there: the page closes it next
    const s = grovy.session;
    if (!s) return;
    if (shown && shown.root.isConnected) memory.set(s, {ctx: shown.ctx, number: shown.number, full: grovy.paneFull(null)});
    else memory.delete(s);
  });
  grovy.on("route", () => {
    const m = grovy.session && memory.get(grovy.session);
    if (!m) return;
    memory.delete(grovy.session);
    openPR(m.ctx, m.number, {full: m.full});
  });
  grovy.on("route", () => {
    badgeSeq++; lastState = null; showBadge(null); loadBadge(false);
    clearInterval(badgeTimer);
    badgeTimer = grovy.session ? setInterval(() => { if (!document.hidden) loadBadge(false); }, BADGE_EVERY) : 0;
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadBadge(false); });   // back in front
  grovy.on("update", st => {
    if (!st || st.name !== grovy.session) return;
    const was = lastState;
    lastState = st.state;
    if (st.state === "idle" && was && was !== "idle") loadBadge(true);   // a turn just ended
  });

  grovy.menu("GitHub", openRepo, {section: "Conversation", sub: "This repository's pull requests"});
  // where "both" with a key: Alt+G works on the home screen and in a session, but not over an open dialog
  grovy.menu("GitHub pull requests", openInbox, {where: "both", section: "Conversation", key: "Alt+G",
      sub: "Waiting on your review, and on your projects"});
}, {about: "Review and merge GitHub pull requests: ⚙ → GitHub pull requests (Alt+G), ⋯ → GitHub; Claude can draft the review."});
