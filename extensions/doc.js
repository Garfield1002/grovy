// Document notes: ⋯ → Document notes lets you read a Markdown or LaTeX file the session works in and leave comments on
// it, anchored to the passage you select. You write the document yourself in your own editor; grovy never changes it.
// A `.tex` file is shown as its raw source — in a code pane with syntax highlighting and a line-number gutter, so
// notes still anchor to the text you see; Markdown is rendered. LaTeX files are also editable in place: tap Edit to
// open the same highlighted pane as an editor, change the source, Save (grovy writes the file — the one thing it writes). A
// save is refused if the file changed on disk meanwhile, so you never silently clobber Claude's or an Overleaf pull's
// edit: instead you see a line diff of what overwriting would destroy and choose to overwrite, take the file's version,
// or keep editing. While you type, a change on disk raises a non-destructive banner (it never touches your draft).
// Push the saved file to Overleaf from ⋯ → Overleaf. Markdown stays read-only — you write it in your own editor.
// The session's Claude can read your notes and add its own (ask it to "review NAME.md and leave notes"); its notes
// turn up here, and yours turn up for it. Best on a wide screen: the notes sit in a column beside the document.
//
// A built-in extension that uses only window.grovy (see context-bar.js). Its data comes from the built-in doc plugin
// (plugins/doc.py in the grovy folder), which keeps the notes in a sidecar file (NAME.notes.json) next to the
// document, and only ever touches files inside the folder the session runs in. Without that plugin (GROVY_PLUGINS=0,
// or a daemon started before it existed), ⋯ → Document notes says why. To turn it off: grovy.disable("doc").
grovy.extension("doc", grovy => {
  const {h, md} = grovy;
  const enc = encodeURIComponent;
  const PREFIX_MAX = 120;

  grovy.css(`
.doc-view { display:flex; flex-direction:column; gap:12px; }
.doc-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.doc-head h2 { margin:0; flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; font-size:17px; }
.doc-head .path { font-family:ui-monospace,monospace; font-size:13px; }
.doc-btn { border:1px solid var(--line); background:var(--card); border-radius:99px; padding:6px 12px; font-size:13px;
  font-weight:600; color:var(--fg); min-height:34px; flex:none; }
.doc-btn:active { background:var(--code); }
.doc-btn.pri { border-color:var(--acc); color:var(--acc); }
.doc-dim { color:var(--mut); font-size:13px; margin:0; }
.doc-warn { color:var(--warn); font-size:13px; margin:0; overflow-wrap:anywhere; }
.doc-cols { display:flex; flex-direction:column; gap:14px; }
.doc-body { -webkit-user-select:text; user-select:text; overflow-wrap:anywhere; min-width:0; }
.doc-body :is(h1,h2,h3,h4) { margin:.8em 0 .3em; } .doc-body > :first-child { margin-top:0; }
/* A code pane with a line-number gutter, shared by the read-only .tex view and the editor (mirrors git.js's file
   pane). The gutter sticks to the left so the numbers stay put while the code scrolls sideways under them; both
   panes share the font and line-height, so the numbers line up with the lines. */
.doc-code { display:flex; background:var(--code); border:1px solid var(--line); border-radius:8px; overflow-x:auto;
  tab-size:2; }
.doc-gutter { position:sticky; left:0; z-index:1; flex:none; margin:0; padding:10px 8px 10px 12px;
  font:13px/1.5 ui-monospace,monospace; color:var(--mut); opacity:.7; text-align:right; white-space:pre;
  user-select:none; -webkit-user-select:none; background:var(--code); border-right:1px solid var(--line); }
pre.doc-body.doc-tex { flex:none; margin:0; padding:10px 12px; font:13px/1.5 ui-monospace,monospace;
  white-space:pre; tab-size:2; min-width:0; }
/* Editor: a transparent textarea over a highlighted, read-only copy of the same text; they scroll as one (the
   textarea is the scroller, the copy and gutter follow it). The textarea's own text is transparent so only the
   coloured copy shows, with the caret on top. */
.doc-code.doc-edit { border-color:var(--acc); height:min(62dvh,640px); min-height:220px; resize:vertical;
  overflow:hidden; }
.doc-code.doc-edit .doc-gutter { overflow:hidden; }
.doc-ewrap { position:relative; flex:1 1 auto; min-width:0; overflow:hidden; }
.doc-paint, .doc-code.doc-edit .doc-editor { margin:0; padding:10px 12px; font:13px/1.5 ui-monospace,monospace;
  white-space:pre; tab-size:2; border:0; }
.doc-paint { position:absolute; inset:0; overflow:hidden; color:var(--fg); pointer-events:none; }
.doc-code.doc-edit .doc-editor { position:absolute; inset:0; width:100%; height:100%; resize:none;
  background:transparent; color:transparent; caret-color:var(--fg); overflow:auto; outline:none;
  -webkit-user-select:text; user-select:text; }
/* Prism's token classes, mapped to grovy's theme colours (so highlighting follows light/dark and themes). Same
   mapping as git.js's file pane; here it colours LaTeX (commands, maths, comments, environment names). */
:is(.doc-tex,.doc-paint) .token { color:var(--fg); }
:is(.doc-tex,.doc-paint) :is(.comment,.prolog,.doctype,.cdata) { color:var(--mut); font-style:italic; }
:is(.doc-tex,.doc-paint) :is(.punctuation,.operator,.entity,.url,.variable) { color:var(--mut); }
:is(.doc-tex,.doc-paint) :is(.string,.char,.attr-value,.regex,.inserted) { color:var(--ok); }
:is(.doc-tex,.doc-paint) :is(.number,.boolean,.constant,.symbol) { color:var(--busy); }
:is(.doc-tex,.doc-paint) :is(.keyword,.atrule,.rule,.important,.selector) { color:var(--acc); }
:is(.doc-tex,.doc-paint) :is(.tag,.attr-name,.builtin,.class-name,.function,.property) { color:var(--warn); }
:is(.doc-tex,.doc-paint) .deleted { color:var(--bad); } :is(.doc-tex,.doc-paint) .namespace { opacity:.7; }
.doc-editing { font-size:12px; color:var(--mut); }
/* A non-destructive banner shown in the editor when the file changes on disk while you type (Claude or an Overleaf
   pull), and the diff view that Save's "overwrite?" and the banner's "Review changes" open so you see what you'd
   lose before deciding. */
.doc-conflict { border:1px solid var(--warn); background:color-mix(in srgb, var(--warn) 12%, var(--card));
  border-radius:8px; padding:8px 10px; margin:0; }
.doc-link { border:0; background:none; color:var(--acc); font:inherit; font-weight:700; padding:0; min-height:0;
  text-decoration:underline; }
.doc-diff { margin:0; border:1px solid var(--line); border-radius:8px; overflow:auto; background:var(--code);
  font:12.5px/1.5 ui-monospace,monospace; max-height:58dvh; white-space:pre; -webkit-user-select:text; user-select:text; }
.doc-diff .d { display:block; padding:0 10px; }
.doc-diff .d .mk { color:var(--mut); user-select:none; -webkit-user-select:none; }
.doc-diff .d.add { background:color-mix(in srgb, var(--ok) 16%, transparent); }
.doc-diff .d.del { background:color-mix(in srgb, var(--bad) 16%, transparent); }
.doc-diff .d.ctx { color:var(--mut); }
.doc-difflegend { display:flex; gap:14px; font-size:12px; color:var(--mut); margin:0; flex-wrap:wrap; }
.doc-difflegend b { font-weight:700; } .doc-difflegend .del b { color:var(--bad); } .doc-difflegend .add b { color:var(--ok); }
.doc-body mark.doc-hl { background:color-mix(in srgb, var(--warn) 30%, transparent); border-radius:3px;
  padding:0 1px; cursor:pointer; }
.doc-body mark.doc-hl.sel { background:color-mix(in srgb, var(--warn) 55%, transparent); }
.doc-rail { display:flex; flex-direction:column; gap:10px; min-width:0; }
.doc-note { border:1px solid var(--line); border-left:3px solid var(--warn); border-radius:10px; padding:9px 11px;
  background:var(--card); }
.doc-note.you { border-left-color:var(--busy); } .doc-note.claude { border-left-color:var(--acc); }
.doc-note.orphan { border-left-style:dashed; }
.doc-note.flash { box-shadow:0 0 0 3px color-mix(in srgb, var(--warn) 55%, transparent); }
.doc-meta { display:flex; align-items:center; gap:7px; font-size:12px; color:var(--mut); margin-bottom:4px; }
.doc-meta b { color:var(--fg); font-weight:650; }
.doc-tag { font-size:10.5px; font-weight:700; text-transform:uppercase; letter-spacing:.03em; border-radius:99px;
  padding:1px 7px; border:1px solid var(--faint); color:var(--mut); }
.doc-quote { font-size:12.5px; color:var(--mut); border-left:2px solid var(--line); padding:1px 0 1px 8px;
  margin:0 0 5px; cursor:pointer; overflow-wrap:anywhere; }
.doc-quote:hover { color:var(--fg); }
.doc-nbody { font-size:14.5px; overflow-wrap:anywhere; } .doc-nbody > :first-child { margin-top:0; }
.doc-nbody > :last-child { margin-bottom:0; }
.doc-reply { margin:7px 0 0 10px; padding-left:8px; border-left:2px solid var(--line); }
.doc-reply .doc-meta { margin-bottom:2px; }
.doc-acts { display:flex; gap:2px; flex-wrap:wrap; margin:5px -6px -2px; }
.doc-acts button { border:0; background:none; color:var(--mut); font-size:12.5px; font-weight:600; padding:5px 7px;
  min-height:30px; border-radius:7px; } .doc-acts button:active { background:var(--code); }
.doc-acts button.danger { color:var(--bad); }
.doc-compose { border:1px solid var(--acc); border-radius:10px; padding:9px 10px; background:var(--card); }
.doc-compose textarea { width:100%; min-height:70px; resize:vertical; font:inherit; color:inherit;
  background:var(--bg); border:1px solid var(--line); border-radius:8px; padding:7px 8px; -webkit-user-select:text; user-select:text; }
.doc-compose .row { display:flex; gap:8px; margin-top:8px; }
.doc-empty { color:var(--mut); font-size:13px; padding:6px 0; }
@media (min-width:860px) {
  #sheet .panel:has(.doc-view) { max-width:min(1040px, 100%); }
  .doc-cols { flex-direction:row; align-items:flex-start; }
  .doc-cols > .doc-body, .doc-cols > .doc-code { flex:1 1 58%; }
  .doc-cols .doc-rail { flex:1 1 42%; position:sticky; top:0; max-height:72vh; overflow-y:auto; }
}`);

  // ---- data
  let pluginOff = 0;   // the doc plugin said it isn't there: wait a minute before asking again (it may be loading)
  // The daemon has no such command: a plugin of your own replacing grovy's, or a daemon from before commands (it
  // answers a bare "not found") while the page is newer. Then the route.
  const noCmd = e => (e.code === "not_found" && /^no command/.test(e.message)) || (!e.code && /^not found$/i.test(e.message));
  // cmd: the command (grovy.call) doing what the route does, used for a session on this machine (commands don't
  // reach other machines yet); the route when it is on another, or the daemon has no such command (a doc.py of yours).
  async function viaCmd(cmd, args) {
    if (!cmd || String(args.session || "").includes(":")) return null;
    const {_, ...rest} = args;   // the route's cache-buster: a command is a POST, never cached
    try { const r = await grovy.call(cmd, rest); pluginOff = 0; return {r}; }
    catch (e) { if (!noCmd(e)) throw e; return null; }
  }
  async function call(path, body, cmd) {
    const got = body && await viaCmd(cmd, body);
    if (got) return got.r;
    try { const r = await grovy.api("/api/x/doc/" + path, body); pluginOff = 0; return r; }
    catch (e) { if (/not found/i.test(e.message) && !/no such/i.test(e.message)) pluginOff = Date.now() + 60000; throw e; }
  }
  // list and read are GET routes: their arguments go in the query string (a body would make it a POST, which 404s)
  const get = async (path, args, cmd) => {
    const got = await viaCmd(cmd, args);
    return got ? got.r : call(path + "?" + new URLSearchParams(args));
  };
  function age(t) {
    const s = Math.max(0, Date.now() / 1000 - (t || 0));
    if (!t) return "";
    if (s < 3600) return Math.max(1, Math.round(s / 60)) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    if (s < 86400 * 60) return Math.round(s / 86400) + "d ago";
    return new Date(t * 1000).toISOString().slice(0, 10);
  }
  const who = a => a === "claude" ? "Claude" : "You";

  // ---- anchoring: find a note's quoted passage in the rendered document and wrap it in <mark>. Matching collapses
  // runs of whitespace (the Markdown source wraps lines; the render re-flows them), and a repeated passage is
  // disambiguated by the little text stored before it. A passage that no longer appears is left "unanchored".
  function collapse(s) {       // {t: whitespace-collapsed, trimmed; orig[i]: index in s of t[i]} (spaces: any index)
    let t = "", space = false, started = false;
    const orig = [];
    for (let i = 0; i < s.length; i++) {
      if (/\s/.test(s[i])) { space = true; continue; }
      if (space && started) { t += " "; orig.push(i); }
      t += s[i]; orig.push(i); started = true; space = false;
    }
    return {t, orig};
  }
  function scan(container) {   // text nodes with their start offset in the concatenated text, and that full text
    const w = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    const nodes = []; let full = "";
    for (let n = w.nextNode(); n; n = w.nextNode()) { nodes.push({node: n, start: full.length}); full += n.nodeValue; }
    return {nodes, full};
  }
  function occurrence(hay, needle, prefix) {   // index of needle in hay, preferring one preceded by prefix; or -1
    if (!needle) return -1;
    const hits = [];
    for (let i = hay.indexOf(needle); i >= 0; i = hay.indexOf(needle, i + 1)) hits.push(i);
    if (!hits.length) return -1;
    if (prefix) {
      // `prefix` is collapsed+trimmed, so it never ends in a space; the haystack keeps the single space collapse put
      // between the prefix and the passage, so drop one trailing space from the window before comparing.
      const m = hits.find(i => { let b = hay.slice(0, i); if (b.endsWith(" ")) b = b.slice(0, -1); return b.endsWith(prefix); });
      if (m !== undefined) return m;
    }
    return hits[0];
  }
  function anchor(body, comments, onClick) {   // wrap each note's passage; returns Map(id -> [marks])
    const marks = new Map();
    for (const c of comments) {
      if (!c.quote) continue;
      const {nodes, full} = scan(body);         // re-scanned per note: an earlier wrap changed the tree
      const H = collapse(full), q = collapse(c.quote).t, pre = collapse(c.prefix || "").t.slice(-PREFIX_MAX);
      const at = occurrence(H.t, q, pre);
      if (at < 0 || !q) continue;
      const fs = H.orig[at], fe = H.orig[at + q.length - 1] + 1;   // original span: first to last matched char
      const made = [];
      for (const seg of nodes) {
        const ns = seg.start, ne = seg.start + seg.node.nodeValue.length;
        const a = Math.max(fs, ns), b = Math.min(fe, ne);
        if (a >= b) continue;
        try {
          const r = document.createRange(); r.setStart(seg.node, a - ns); r.setEnd(seg.node, b - ns);
          const m = h("mark", {class: "doc-hl", "data-id": c.id, onclick: () => onClick(c.id)});
          r.surroundContents(m); made.push(m);
        } catch (e) { /* a boundary we can't wrap: skip this piece */ }
      }
      if (made.length) marks.set(c.id, (marks.get(c.id) || []).concat(made));
    }
    return marks;
  }
  function flash(el) { if (!el) return; el.scrollIntoView({block: "center", behavior: "smooth"});
    el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1500); }

  // ---- the document view
  let session = null, path = null, state = null, compose = null;   // compose: {quote,prefix} to add, or {reply:id}, or null
  let editing = false, editDraft = null;   // editing a .tex in place; editDraft holds the textarea's text across renders
  let diskState = null, editBanner = null; // while editing: the re-read state when the file changed on disk, and the banner node
  let editSel = null;                      // caret/scroll to restore when the editor re-renders (e.g. back from the diff)

  function scroller() { return document.getElementById("sheetbody") || null; }

  async function reload(keepScroll) {
    const sc = keepScroll && scroller() ? scroller().scrollTop : 0;
    try { state = await get("read", {session, path, _: Date.now()}, "doc.get"); }
    catch (e) { return grovy.sheet(head(), note(e.message)); }
    try { render(); }
    catch (e) { return grovy.sheet(head(), note("Couldn't show the document: " + e.message, "doc-warn")); }
    if (keepScroll && scroller()) scroller().scrollTop = sc;
  }

  const note = (msg, cls = "doc-dim") => h("p", {class: cls}, msg);
  function head(extra, plain) {
    // `plain` (while editing) drops Files/Re-read: both would re-read and silently throw away the unsaved draft.
    return h("div", {class: "doc-head"},
      h("h2", {}, (editing ? "Editing · " : "Notes · "), h("span", {class: "path"}, path || "")),
      extra || null,
      plain ? null : h("button", {class: "doc-btn", onclick: open, title: "Back to the file list"}, "Files"),
      plain ? null : h("button", {class: "doc-btn", onclick: () => reload(true), title: "Re-read the file and notes from disk"}, "Re-read"));
  }

  function composeBox() {
    const ta = h("textarea", {placeholder: compose.reply ? "Reply…" : "Your note (Markdown)…"});
    const save = async () => {
      const body = ta.value.trim();
      if (!body) return grovy.say("Write something first.");
      try {
        if (compose.reply) await call("reply", {session, path, id: compose.reply, body}, "doc.reply.new");
        else await call("comment", {session, path, quote: compose.quote, prefix: compose.prefix, body}, "doc.comment.new");
      } catch (e) { return grovy.say(e.message); }
      compose = null; await reload(true);
    };
    const box = h("div", {class: "doc-compose"},
      compose.quote ? h("div", {class: "doc-quote"}, "“", compose.quote.slice(0, 160), compose.quote.length > 160 ? "…" : "", "”") : null,
      ta,
      h("div", {class: "row"},
        h("button", {class: "doc-btn pri", onclick: save}, compose.reply ? "Reply" : "Add note"),
        h("button", {class: "doc-btn", onclick: () => { compose = null; render(); }}, "Cancel")));
    setTimeout(() => ta.focus(), 0);
    return box;
  }

  function noteCard(c, anchored, scrollToMark) {
    const resolve = async () => {   // ephemeral: resolving a note just clears it (addressed, or not wanted)
      try { await call("remove", {session, path, id: c.id}, "doc.comment.remove"); } catch (e) { return grovy.say(e.message); }
      reload(true);
    };
    return h("div", {class: "doc-note " + c.author + (anchored ? "" : " orphan"), "data-id": c.id},
      h("div", {class: "doc-meta"}, h("b", {}, who(c.author)), h("span", {}, age(c.created)),
        !anchored && c.quote ? h("span", {class: "doc-tag", title: "Its passage isn't in the document any more"}, "unanchored") : null),
      c.quote ? h("div", {class: "doc-quote", onclick: () => scrollToMark(c.id), title: anchored ? "Show in the document" : "This passage isn't in the document any more"},
        "“", c.quote.slice(0, 200), c.quote.length > 200 ? "…" : "", "”") : null,
      h("div", {class: "doc-nbody"}, md(c.body, {widgets: false})),
      ...(c.replies || []).map(r => h("div", {class: "doc-reply"},
        h("div", {class: "doc-meta"}, h("b", {}, who(r.author)), h("span", {}, age(r.created))),
        h("div", {class: "doc-nbody"}, md(r.body, {widgets: false})))),
      h("div", {class: "doc-acts"},
        h("button", {onclick: () => { compose = {reply: c.id}; render(); }}, "Reply"),
        h("button", {onclick: resolve, title: "Clear this note — it's handled"}, "Resolve")));
  }

  function addNote() {
    const sel = window.getSelection();
    const body = document.querySelector(".doc-body");
    if (!sel || !sel.rangeCount || !sel.toString().trim() || !body) return grovy.say("Select some text in the document first, then tap Add note.");
    const r = sel.getRangeAt(0);
    if (!body.contains(r.commonAncestorContainer)) return grovy.say("Select text inside the document first.");
    const quote = sel.toString();
    let prefix = "";
    try { const pr = document.createRange(); pr.setStart(body, 0); pr.setEnd(r.startContainer, r.startOffset); prefix = pr.toString().slice(-PREFIX_MAX); }
    catch (e) { /* prefix is only a disambiguator */ }
    compose = {quote, prefix};
    render();
    const cb = document.querySelector(".doc-compose"); if (cb) cb.scrollIntoView({block: "center"});
  }

  const isTex = p => /\.(tex|latex)$/i.test(p || "");

  // ---- LaTeX syntax highlighting, by the vendored Prism (window.Prism, extensions/prism.js — the same library the
  // git file pane uses; its bundle includes the `latex` grammar). We call Prism.tokenize and build the spans ourselves
  // with h() — never innerHTML — so the file's (untrusted) text only ever becomes text nodes; Prism's token classes
  // map to the theme's colours in the CSS above. Like the file pane it caps size and line length and falls back to
  // plain text past them (Prism is ~O(line²)), and it never throws: worst case the .tex shows unhighlighted, still
  // selectable and with line numbers.
  const MAX_HL = 256 * 1024, MAX_LINE = 5000;
  function longestLine(t) {
    let max = 0, last = -1;
    for (let i = 0; i < t.length; i++) if (t[i] === "\n") { if (i - last - 1 > max) max = i - last - 1; last = i; }
    return Math.max(max, t.length - last - 1);
  }
  // Prism.tokenize returns a tree of strings and {type, content, alias} tokens; turn it into spans with h().
  function toNodes(x) {
    if (typeof x === "string") return [x];
    if (Array.isArray(x)) return x.flatMap(toNodes);
    const alias = x.alias ? (Array.isArray(x.alias) ? x.alias.join(" ") : x.alias) : "";
    return [h("span", {class: "token " + x.type + (alias ? " " + alias : "")}, ...toNodes(x.content))];
  }
  // Prism's latex grammar scans each `\begin{env}` of a verbatim/display-maths environment to its matching `\end{env}`
  // with a lazy `[\s\S]*?`. When many such environments are left *unclosed* (a broken file mid-edit, or a hostile
  // co-author's .tex pulled from Overleaf), each one re-scans to end-of-file: O(n²), which the size/line caps don't
  // bound (the lines are short). A well-formed document is balanced, so bail to plain only when there are far more of
  // these `\begin` than `\end` — that is the exact signal for the runaway, and it leaves balanced maths-heavy papers
  // highlighted at any size under the cap. (Measured: 15000 unclosed `\begin{verbatim}` = 5s tokenise; this guard
  // catches it in an O(n) prescan, while 1500 balanced `align`s stay fast and highlighted.)
  const TEX_ENV = /\\(begin|end)\s*\{\s*(?:verbatim|lstlisting|align|eqnarray|equation|gather|math|multline)\*?\s*\}/g;
  function texRunaway(text) {
    let open = 0, m, n = 0;
    TEX_ENV.lastIndex = 0;
    while ((m = TEX_ENV.exec(text))) { open += m[1] === "begin" ? 1 : -1; if (++n > 200000) break; }
    return open > 32;
  }
  function highlightTex(text) {
    const P = window.Prism;
    if (!text) return [];
    if (!P || !P.languages.latex) return [text];                               // Prism or its latex grammar missing
    if (text.length > MAX_HL || longestLine(text) > MAX_LINE) return [text];   // too big / too long a line: plain
    if (texRunaway(text)) return [text];                                       // many unclosed environments: O(n²)
    try { return toNodes(P.tokenize(text, P.languages.latex)); }
    catch (e) { return [text]; }                                              // never throw: worst case unhighlighted
  }
  // A line-number gutter (aria-hidden; not part of the document text, so note anchoring never scans it).
  const gutterText = n => Array.from({length: Math.max(1, n)}, (_, i) => i + 1).join("\n");
  const gutter = n => h("pre", {class: "doc-gutter", "aria-hidden": "true"}, gutterText(n));

  const actions = (...btns) => h("span", {style: "display:contents"}, ...btns.filter(Boolean));

  function render() {
    if (editing) return renderEdit();
    // LaTeX is shown verbatim, highlighted, beside a line-number gutter (a note's quote anchors to the source you
    // see — the gutter is aria-hidden and not part of .doc-body, so anchoring never scans the numbers). Markdown is
    // rendered. A trailing newline is dropped so the line count (and gutter) matches the visible lines.
    let body, bodyEl;
    if (isTex(path)) {
      const shown = (state.text || "").replace(/\n$/, "");
      body = h("pre", {class: "doc-body doc-tex"}, ...highlightTex(shown));
      bodyEl = h("div", {class: "doc-code"}, gutter(shown === "" ? 1 : shown.split("\n").length), body);
    } else {
      body = bodyEl = h("div", {class: "doc-body"}, md(state.text || "", {widgets: false}));
    }
    const comments = state.comments || [];
    const scrollToMark = id => { const m = document.querySelector(`.doc-body mark.doc-hl[data-id="${id}"]`); if (m) flash(m); };
    const marks = anchor(body, comments, id => {
      const card = document.querySelector(`.doc-rail .doc-note[data-id="${id}"]`); if (card) flash(card);
    });
    const anchored = c => marks.has(c.id);
    const rail = h("div", {class: "doc-rail"},
      compose ? composeBox() : null,
      state.notes_error ? note("Notes file problem: " + state.notes_error, "doc-warn") : null,
      state.truncated ? note("The document was truncated (it's large) — it can't be edited here until it fits.", "doc-warn") : null,
      !comments.length && !compose ? h("div", {class: "doc-empty"}, "No notes yet. Select a passage and tap Add note, or ask Claude to review this file.") : null,
      ...comments.map(c => noteCard(c, anchored(c), scrollToMark)));
    grovy.sheet(h("div", {class: "doc-view"},
      head(actions(
        state.editable ? h("button", {class: "doc-btn", onclick: startEdit, title: "Edit this file and save it to disk"}, "✎ Edit") : null,
        h("button", {class: "doc-btn pri", onclick: addNote, title: "Comment on the selected passage"}, "＋ Add note"))),
      h("div", {class: "doc-cols"}, bodyEl, rail)));
    sig = signature(state);
  }

  function startEdit() { editing = true; editDraft = state.text || ""; diskState = null; editBanner = null; editSel = null; render(); }

  // ---- saving, concurrent-change detection and the overwrite diff
  // `write` is optimistic-concurrency guarded: the page echoes the hash it opened (`state.sha`); the daemon refuses
  // (409) if the file changed underneath. Rather than a blind "overwrite?" we re-read the file and show a line diff of
  // what the overwrite would destroy, so the choice is informed. A save that carries no base hash is unconditional.
  async function writeText(text, base_sha) {
    const body = {session, path, text};
    if (base_sha) body.base_sha = base_sha;
    return call("write", body, "doc.set");
  }
  function endEdit() { editing = false; editDraft = null; diskState = null; editBanner = null; editSel = null; }
  // Still editing the same open document? Checked after every await before touching the editor, so a save or disk-read
  // that resolves after the user has cancelled or navigated away can't resurrect the editor (which liveRefresh would
  // then clobber) or render a diff over a closed sheet.
  const stillEditing = () => editing && docOpen() && session === grovy.session;
  function captureSel(ta) { if (ta) editSel = {s: ta.selectionStart, e: ta.selectionEnd, top: ta.scrollTop}; }

  // A line diff of old→new, used to show what overwriting would lose. Common head and tail lines are trimmed cheaply
  // (O(n)); the differing middle gets a real LCS diff when it's small, else it's shown as a whole-region replacement.
  // Two caps keep it bounded regardless of the (untrusted) on-disk file: `DIFF_LINES` is the most differing lines on
  // either side we'll build ops for at all (past it we only summarise — a thousands-of-lines diff is unreadable on a
  // phone anyway), and within that, `DIFF_CAP²` bounds the LCS table so the precise path never does more than ~360k
  // cell-ops. The table is one flat typed array, so cost is O(rows·cols), not one allocation per row — the earlier
  // array-of-arrays blew up (90 MB / 190 ms) on a lopsided middle (many rows × one column) whose product still fit
  // under the cap. Returns {ops [{t:" "|"-"|"+", line}] | null, start, removed, added}; ops===null means "too big".
  const DIFF_CAP = 600;      // max lines per side for a precise LCS (product ≤ DIFF_CAP² bounds the table)
  const DIFF_LINES = 3000;   // max differing lines per side we build any ops for; past it we summarise
  const DIFF_SHOW = 1500;    // diff lines rendered before truncating
  function lcsDiff(a, b) {
    const n = a.length, m = b.length, w = m + 1;
    const dp = new Uint32Array((n + 1) * w);   // flat: one allocation, O(n·m) cells (both are ≤ DIFF_CAP here)
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--)
      dp[i * w + j] = a[i] === b[j] ? dp[(i + 1) * w + j + 1] + 1 : Math.max(dp[(i + 1) * w + j], dp[i * w + j + 1]);
    const out = []; let i = 0, j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) { out.push({t: " ", line: a[i]}); i++; j++; }
      else if (dp[(i + 1) * w + j] >= dp[i * w + j + 1]) { out.push({t: "-", line: a[i]}); i++; }
      else { out.push({t: "+", line: b[j]}); j++; }
    }
    while (i < n) out.push({t: "-", line: a[i++]});
    while (j < m) out.push({t: "+", line: b[j++]});
    return out;
  }
  function lineDiff(oldText, newText) {
    // The editor's textarea normalises CRLF→LF, so a CRLF-on-disk file would otherwise diff as every line changed;
    // split on either so a line-ending-only difference is correctly seen as no change.
    const a = oldText.split(/\r?\n/), b = newText.split(/\r?\n/);
    let p = 0;
    while (p < a.length && p < b.length && a[p] === b[p]) p++;
    let ea = a.length, eb = b.length;
    while (ea > p && eb > p && a[ea - 1] === b[eb - 1]) { ea--; eb--; }
    const ma = a.slice(p, ea), mb = b.slice(p, eb);
    const r = {start: p, removed: ma.length, added: mb.length};
    if (ma.length > DIFF_LINES || mb.length > DIFF_LINES) return {...r, ops: null};   // too large to diff line-by-line
    r.ops = !ma.length && !mb.length ? []
      : ma.length * mb.length <= DIFF_CAP * DIFF_CAP ? lcsDiff(ma, mb)
      : [...ma.map(l => ({t: "-", line: l})), ...mb.map(l => ({t: "+", line: l}))];
    return r;
  }
  function diffView(theirs, mine) {
    const d = lineDiff(theirs, mine);
    if (d.ops === null) return h("div", {class: "doc-code"}, h("pre", {class: "doc-diff"},
      h("span", {class: "d ctx"}, "  " + d.removed + " lines on disk and " + d.added + " in your version differ —\n"
        + "  too much to show here. Overwriting replaces the whole file.")));
    const rows = d.ops.slice(0, DIFF_SHOW).map(o =>
      h("span", {class: "d " + (o.t === "+" ? "add" : o.t === "-" ? "del" : "ctx")},
        h("span", {class: "mk"}, o.t === " " ? "  " : o.t + " "), o.line));
    if (d.ops.length > DIFF_SHOW) rows.push(h("span", {class: "d ctx"}, "  … " + (d.ops.length - DIFF_SHOW) + " more lines"));
    return h("div", {class: "doc-code"}, h("pre", {class: "doc-diff"},
      d.start ? h("span", {class: "d ctx"}, "  … " + d.start + " unchanged line" + (d.start > 1 ? "s" : "") + " above") : null,
      ...rows,
      d.ops.length ? null : h("span", {class: "d ctx"}, "  (the files decode to the same text — an encoding or byte-order-mark difference)")));
  }
  // The overwrite/merge decision, shown instead of a blind confirm. `fresh` is the file as it is on disk now
  // (re-read); `mine` is the user's current text. The user picks: overwrite the file with their version, drop their
  // version for the file's, or go back to editing (their draft is kept in editDraft either way).
  function openConflict(fresh, mine) {
    if (!stillEditing()) return;   // the editor was closed while we re-read: don't render a diff over it
    const theirs = fresh.text || "";
    diskState = fresh;    // the known on-disk divergence; kept so "Back to editing" re-shows the banner
    editBanner = null;    // the editor's banner node is detached now: stop a late editDiskCheck writing into it
    const overwrite = async () => {
      try { await writeText(mine, null); }         // no base hash: unconditional, the user chose to clobber
      catch (e) { return grovy.say(e.message); }
      endEdit(); await reload(true);
    };
    const useTheirs = async () => {   // drops the draft: confirm when it isn't already the file's text (symmetric to Cancel)
      if (theirs !== mine && !(await grovy.ask("Discard your edits and load the file's version instead?"))) return;
      if (!stillEditing()) return;
      state = fresh; editDraft = theirs; diskState = null; editSel = null; renderEdit();
    };
    const back = () => { editDraft = mine; renderEdit(); };   // editSel kept: restores the caret/scroll from before the diff
    grovy.sheet(h("div", {class: "doc-view"},
      head(null, true),
      h("p", {class: "doc-warn"}, "The file changed on disk since you opened it — Claude or an Overleaf pull edited it."),
      h("div", {class: "doc-difflegend"},   // neutral: three choices share this legend, so it isn't framed for one
        h("span", {class: "del"}, h("b", {}, "−"), " on disk now"),
        h("span", {class: "add"}, h("b", {}, "+"), " in your version")),
      diffView(theirs, mine),
      h("div", {class: "doc-head"},
        h("button", {class: "doc-btn pri", onclick: overwrite, title: "Write your version, discarding the on-disk changes"}, "Overwrite the file"),
        h("button", {class: "doc-btn", onclick: useTheirs, title: "Load the file's version into the editor, dropping your edits"}, "Use the file"),
        h("button", {class: "doc-btn", onclick: back, title: "Keep editing your version"}, "Back to editing"))));
  }

  // While editing, the read-view live refresh is suppressed (it would clobber the draft), so a concurrent write would
  // otherwise only surface at Save. On each session event we re-read just to compare hashes and raise a banner — no
  // new polling (it rides the existing `update` event), and it never touches the textarea.
  function updateEditBanner() {
    if (!editBanner) return;
    if (diskState) {
      editBanner.replaceChildren(
        "This file changed on disk since you opened it (Claude or an Overleaf pull). Saving will show the differences first. ",
        h("button", {class: "doc-link", onclick: () => {
          const ta = document.querySelector(".doc-editor");
          const mine = ta ? ta.value : (editDraft || "");
          editDraft = mine;
          captureSel(ta);   // remember the caret for "Back to editing"
          if (diskState) openConflict(diskState, mine);
        }}, "Review changes"));
      editBanner.hidden = false;
    } else { editBanner.replaceChildren(); editBanner.hidden = true; }
  }
  async function editDiskCheck() {
    if (!editing || !docOpen() || session !== grovy.session || !state) return;
    let fresh;
    try { fresh = await get("read", {session, path, _: Date.now()}, "doc.get"); } catch (e) { return; }
    if (!editing || !docOpen() || session !== grovy.session) return;
    diskState = fresh.sha && fresh.sha !== state.sha ? fresh : null;
    updateEditBanner();
  }

  function renderEdit() {
    // The caret and typing live in a transparent textarea; a highlighted, read-only copy sits exactly under it and a
    // line-number gutter beside it. The textarea is the only scroller — on input we repaint the copy and gutter, and
    // on scroll we move them to match. All three share the font, line-height, padding and `white-space:pre` (the
    // textarea is `wrap=off`) so characters and line numbers line up.
    const paint = h("pre", {class: "doc-paint", "aria-hidden": "true"});
    const gut = h("pre", {class: "doc-gutter", "aria-hidden": "true"});
    const ta = h("textarea", {class: "doc-editor", spellcheck: "false", wrap: "off", autocapitalize: "off",
      autocorrect: "off", autocomplete: "off"});
    ta.value = editDraft != null ? editDraft : (state.text || "");
    // Tokenising the whole document costs O(doc) and on a big paper is tens of ms — too slow to run on every
    // keystroke. So each keystroke only mirrors the text *plain* (instant: the typed character shows at once, since
    // the textarea's own text is transparent) and updates the gutter; the colouring catches up a frame or two after
    // typing pauses. The trailing space keeps a final newline's empty line from collapsing in the copy.
    const lines = () => { gut.textContent = gutterText(ta.value.split("\n").length); };
    const mirror = () => { paint.textContent = ta.value + " "; };              // instant, uncoloured
    const recolor = () => { paint.replaceChildren(...highlightTex(ta.value), " "); };
    const sync = () => { paint.scrollTop = ta.scrollTop; paint.scrollLeft = ta.scrollLeft; gut.scrollTop = ta.scrollTop; };
    let hlTimer = 0;
    ta.oninput = () => {
      editDraft = ta.value;
      mirror(); lines(); sync();                                              // visible text + numbers, aligned, now
      clearTimeout(hlTimer);
      hlTimer = setTimeout(() => { hlTimer = 0; recolor(); sync(); }, 160);   // colour once typing settles
    };
    ta.onscroll = sync;
    recolor(); lines();                                                       // open already coloured
    const editor = h("div", {class: "doc-code doc-edit"}, gut, h("div", {class: "doc-ewrap"}, paint, ta));
    const leave = () => { clearTimeout(hlTimer); endEdit(); };
    const save = async () => {
      const mine = ta.value;
      try { await writeText(mine, state.sha); }
      catch (e) {
        if (!stillEditing()) return;                // user cancelled/left while the save was in flight
        if (/changed on disk/i.test(e.message)) {   // concurrent write: show the diff and let the user decide
          editDraft = mine;
          let fresh;
          try { fresh = await get("read", {session, path, _: Date.now()}, "doc.get"); } catch (_) { return grovy.say(e.message); }
          if (!stillEditing()) return;
          captureSel(ta); clearTimeout(hlTimer);     // remember where the caret was for "Back to editing"
          return openConflict(fresh, mine);
        }
        return grovy.say(e.message);
      }
      if (!stillEditing()) return;
      leave(); await reload(true);   // re-read: fresh hash, and notes re-anchored against the saved text
    };
    const cancel = async () => {
      if ((editDraft != null ? editDraft : "") !== (state.text || "") && !(await grovy.ask("Discard your edits?"))) return;
      leave(); render();
    };
    editBanner = h("p", {class: "doc-warn doc-conflict", hidden: true});
    grovy.sheet(h("div", {class: "doc-view"},
      head(actions(
        h("button", {class: "doc-btn pri", onclick: save, title: "Write your changes to the file"}, "Save"),
        h("button", {class: "doc-btn", onclick: cancel}, "Cancel")), true),
      editBanner,
      h("p", {class: "doc-editing"}, "Save writes it to disk. Push it to Overleaf from ⋯ → Overleaf."),
      editor));
    updateEditBanner();   // re-rendering the editor (e.g. back from the diff) keeps a still-current banner showing
    setTimeout(() => {
      ta.focus();
      if (editSel) { try { ta.setSelectionRange(editSel.s, editSel.e); } catch (_) {} ta.scrollTop = editSel.top; editSel = null; }
      sync();
    }, 0);
  }

  function openDoc(s, p) { session = s; path = p; state = null; compose = null; editing = false; editDraft = null; diskState = null; editBanner = null; editSel = null; reload(false); }

  // ---- live refresh (Claude -> me): Claude writing the sidecar is a tool call, which already fires an event on the
  // stream the page listens to; on that event we re-read and show the new notes. No background polling — it reacts to
  // the session doing something. It never interrupts you: skipped while you compose or have text selected, and it
  // re-renders only when the notes or text actually changed.
  let sig = "", liveTimer = 0;
  const signature = st => st ? (st.text || "").length + "|" + JSON.stringify(st.comments || []) : "";
  const docOpen = () => !!document.querySelector(".doc-view");
  function busy() {
    if (compose || editing) return true;   // never re-read over an open note or an in-progress edit
    const s = window.getSelection(), b = document.querySelector(".doc-body");
    return !!(s && !s.isCollapsed && s.rangeCount && b && b.contains(s.getRangeAt(0).commonAncestorContainer) && s.toString().trim());
  }
  async function liveRefresh() {
    if (!docOpen() || session !== grovy.session || busy()) return;
    let fresh;
    try { fresh = await get("read", {session, path, _: Date.now()}, "doc.get"); } catch (e) { return; }
    if (!docOpen() || session !== grovy.session || busy() || signature(fresh) === sig) return;
    const sc = scroller() ? scroller().scrollTop : 0;
    state = fresh;
    try { render(); } catch (e) { return; }
    if (scroller()) scroller().scrollTop = sc;
  }
  grovy.on("update", st => {   // st is the open session's state; debounce so a burst of tool calls refreshes once
    if (!st || st.name !== session || !docOpen() || liveTimer) return;
    // While editing we don't refresh (it would clobber the draft) — instead we check whether the file changed on disk
    // and raise a non-destructive banner; otherwise the read view refreshes in place.
    liveTimer = setTimeout(() => { liveTimer = 0; editing ? editDiskCheck() : liveRefresh(); }, 1200);
  });

  // Open a document straight in this pane when another built-in extension asks (⋯ → Overleaf's file list dispatches
  // this). A plain window CustomEvent keeps the two extensions decoupled — no shared handle. Ignored if doc is off.
  window.addEventListener("grovy:open-doc", e => {
    const d = (e && e.detail) || {};
    if (typeof d.path === "string" && d.path) openDoc(d.session || grovy.session, d.path);
  });

  // ---- entry: ⋯ → Document notes
  async function open() {
    const s = grovy.session;
    if (!s) return;
    if (Date.now() < pluginOff) return grovy.sheet(h("h2", {}, "Document notes"), note("The doc plugin isn't available."));
    grovy.sheet(h("h2", {}, "Document notes"), note("Loading…"));
    let r;
    try { r = await get("list", {session: s}, "doc.list"); }
    catch (e) { return grovy.sheet(h("h2", {}, "Document notes"), note(/not found/i.test(e.message) ? "The doc plugin isn't loaded." : e.message, "doc-warn")); }
    if (r.dir === null) return grovy.sheet(h("h2", {}, "Document notes"), note("grovy doesn't know this session's folder yet — once Claude has run, try again."));
    if (!r.files.length) return grovy.sheet(h("h2", {}, "Document notes"), note("No Markdown or LaTeX files (.md, .tex) under this session's folder."));
    const picker = grovy.picker({items: r.files, title: f => f.path, search: f => f.path,
      sub: f => f.count ? f.count + (f.count > 1 ? " notes" : " note") : "", onPick: f => openDoc(s, f.path)});
    grovy.sheet(h("h2", {}, "Document notes"),
      note("Pick a document to read and comment on." + (r.truncated ? " (Only the first files are listed.)" : "")),
      picker);
  }

  grovy.menu("Document notes", open, {section: "Conversation", sub: "Read, comment on, and edit (.tex) a document"});
}, {about: "Read a Markdown or LaTeX file the session works in, leave notes anchored to the text, and edit LaTeX in place (⋯ → Document notes)."});
