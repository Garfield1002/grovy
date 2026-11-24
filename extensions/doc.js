// Document notes: ⋯ → Document notes lets you read a Markdown or LaTeX file the session works in and leave comments on
// it, anchored to the passage you select. You write the document yourself in your own editor; grovy never changes it.
// A `.tex` file is shown as its raw source — in a code pane with syntax highlighting and a line-number gutter, so
// notes still anchor to the text you see; Markdown is rendered. LaTeX files are also editable in place: tap Edit to
// open the same highlighted pane as an editor, change the source, Save (grovy writes the file — the one thing it writes). A
// save is refused if the file changed on disk meanwhile, so you never silently clobber Claude's or an Overleaf pull's
// edit. Push the saved file to Overleaf from ⋯ → Overleaf. Markdown stays read-only — you write it in your own editor.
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
  async function call(path, body) {
    try { const r = await grovy.api("/api/x/doc/" + path, body); pluginOff = 0; return r; }
    catch (e) { if (/not found/i.test(e.message) && !/no such/i.test(e.message)) pluginOff = Date.now() + 60000; throw e; }
  }
  // list and read are GET routes: their arguments go in the query string (a body would make it a POST, which 404s)
  const get = (path, args) => call(path + "?" + new URLSearchParams(args));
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

  function scroller() { return document.getElementById("sheetbody") || null; }

  async function reload(keepScroll) {
    const sc = keepScroll && scroller() ? scroller().scrollTop : 0;
    try { state = await get("read", {session, path, _: Date.now()}); }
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
        if (compose.reply) await call("reply", {session, path, id: compose.reply, body});
        else await call("comment", {session, path, quote: compose.quote, prefix: compose.prefix, body});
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
      try { await call("remove", {session, path, id: c.id}); } catch (e) { return grovy.say(e.message); }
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

  function startEdit() { editing = true; editDraft = state.text || ""; render(); }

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
    const leave = () => { editing = false; editDraft = null; clearTimeout(hlTimer); };
    const save = async (force) => {
      const body = {session, path, text: ta.value};
      if (!force) body.base_sha = state.sha;
      try { await call("write", body); }
      catch (e) {
        if (!force && /changed on disk/i.test(e.message)) {
          if (await grovy.ask("The file changed on disk since you opened it (Claude or an Overleaf pull edited it). Overwrite it with your version?")) return save(true);
          return;
        }
        return grovy.say(e.message);
      }
      leave(); await reload(true);   // re-read: fresh hash, and notes re-anchored against the saved text
    };
    const cancel = async () => {
      if ((editDraft != null ? editDraft : "") !== (state.text || "") && !(await grovy.ask("Discard your edits?"))) return;
      leave(); render();
    };
    grovy.sheet(h("div", {class: "doc-view"},
      head(actions(
        h("button", {class: "doc-btn pri", onclick: () => save(false), title: "Write your changes to the file"}, "Save"),
        h("button", {class: "doc-btn", onclick: cancel}, "Cancel")), true),
      h("p", {class: "doc-editing"}, "Save writes it to disk. Push it to Overleaf from ⋯ → Overleaf."),
      editor));
    setTimeout(() => { ta.focus(); sync(); }, 0);
  }

  function openDoc(s, p) { session = s; path = p; state = null; compose = null; editing = false; editDraft = null; reload(false); }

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
    try { fresh = await get("read", {session, path, _: Date.now()}); } catch (e) { return; }
    if (!docOpen() || session !== grovy.session || busy() || signature(fresh) === sig) return;
    const sc = scroller() ? scroller().scrollTop : 0;
    state = fresh;
    try { render(); } catch (e) { return; }
    if (scroller()) scroller().scrollTop = sc;
  }
  grovy.on("update", st => {   // st is the open session's state; debounce so a burst of tool calls refreshes once
    if (!st || st.name !== session || !docOpen() || liveTimer) return;
    liveTimer = setTimeout(() => { liveTimer = 0; liveRefresh(); }, 1200);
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
    try { r = await get("list", {session: s}); }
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
