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
.gh-chip.warn { border-color:var(--warn); color:var(--warn); } .gh-chip.busy { border-color:var(--busy); color:var(--busy); }
.gh-head h2 { margin:0 0 4px; font-size:17px; overflow-wrap:anywhere; }
.gh-meta { font-size:13px; color:var(--mut); margin:0 0 10px; overflow-wrap:anywhere; }
.gh-meta code { font-size:12px; }
.gh-meta a { color:var(--acc); }
.gh-box { border:1px solid var(--line); border-radius:10px; background:var(--card); padding:8px 10px; margin:0 0 10px; }
.gh-box > summary { font-size:13.5px; font-weight:650; cursor:pointer; }
.gh-box .gh-body { font-size:14px; overflow-wrap:anywhere; margin-top:6px; }
.gh-check { display:flex; gap:6px; font-size:13px; padding:2px 0; } .gh-check a { color:var(--acc); }
.gh-btns { display:flex; gap:8px; flex-wrap:wrap; margin:8px 0; align-items:center; }
.gh-btn { border:1px solid var(--line); background:var(--card); border-radius:99px; padding:7px 14px; font-size:13px;
  font-weight:600; color:var(--fg); min-height:36px; }
.gh-btn:active { background:var(--code); } .gh-btn:disabled { opacity:.5; }
.gh-btn.pri { border-color:var(--acc); color:var(--acc); } .gh-btn.ok { border-color:var(--ok); color:var(--ok); }
.gh-btn.bad { border-color:var(--bad); color:var(--bad); }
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
.gh-file > summary .a { color:var(--ok); } .gh-file > summary .d { color:var(--bad); }
.gh-diff { font:12px/1.45 ui-monospace,monospace; background:var(--code); overflow-x:auto; }
.gh-ln { display:flex; white-space:pre; min-width:max-content; cursor:pointer; }
.gh-ln .n { flex:none; width:3.2em; text-align:right; padding-right:6px; color:var(--mut); opacity:.7; user-select:none; -webkit-user-select:none; }
.gh-ln .c { padding-right:10px; }
.gh-ln.a { background:color-mix(in srgb, var(--ok) 13%, transparent); } .gh-ln.d { background:color-mix(in srgb, var(--bad) 13%, transparent); }
.gh-ln.h { color:var(--busy); cursor:default; }
.gh-under { padding:2px 8px 4px 6.8em; background:var(--bg); }
a.ghpr, span.ghpr { color:var(--acc); cursor:pointer; text-decoration:underline dotted; text-underline-offset:3px; }`);

  // ---- talking to the plugin
  let pluginOff = 0;   // the plugin said it isn't there: wait a minute before asking again (it may be loading)
  async function call(path, body) {
    try { const r = await grovy.api("/api/x/github/" + path, body); pluginOff = 0; return r; }
    catch (e) { if (/not found/i.test(e.message) && !/no such|github:/i.test(e.message)) pluginOff = Date.now() + 60000; throw e; }
  }
  const get = (path, args) => call(path + "?" + new URLSearchParams(Object.assign({_: Date.now()}, args)));
  const note = (msg, cls = "gh-dim") => h("p", {class: cls}, msg);
  const offMsg = e => /not found/i.test(e.message) && !/github:/i.test(e.message)
    ? "The GitHub plugin isn't loaded (restart grovy after updating)." : e.message;
  const ago = t => {
    const s = (Date.now() - Date.parse(t)) / 1000;
    if (!isFinite(s)) return "";
    return s < 3600 ? Math.max(1, Math.round(s / 60)) + " min ago" : s < 86400 ? Math.round(s / 3600) + " h ago"
      : Math.round(s / 86400) + " d ago";
  };
  const safeUrl = u => typeof u === "string" && /^https:\/\//.test(u) ? u : null;
  const ext = (url, text) => safeUrl(url) ? h("a", {href: url, target: "_blank", rel: "noopener noreferrer"}, text) : null;
  const pane = (...nodes) => grovy.sheet({pane: true}, ...nodes);
  const on = (cond, name) => cond ? {[name]: ""} : {};   // h() sets any attribute it's given, false included
  const chip = (text, tone) => h("span", {class: "gh-chip" + (tone ? " " + tone : "")}, text);
  const checkChip = c => !c ? null : c.fail ? chip("✗ " + c.fail + " failing", "bad")
    : c.pending ? chip("● " + c.pending + " running", "warn") : c.pass ? chip("✓ checks", "ok") : null;
  const reviewChip = r => r === "APPROVED" ? chip("approved", "ok") : r === "CHANGES_REQUESTED" ? chip("changes requested", "bad")
    : r === "REVIEW_REQUIRED" ? chip("review required", "warn") : null;
  const openSession = name => { grovy.closeSheet(); location.hash = "#/s/" + name; };

  function prRow(p, ctx) {
    return h("button", {class: "gh-row", onclick: () => openPR(ctx(p), p.number)},
      h("div", {class: "t"}, "#" + p.number + " " + p.title),
      h("div", {class: "s"}, p.draft ? chip("draft") : null, checkChip(p.checks), reviewChip(p.review),
        (p.sessions || []).length ? chip("Claude reviewing", "busy") : null,
        [p.slug, p.author, p.updated && ago(p.updated)].filter(Boolean).join(" · ")));
  }

  // ---- the inbox (⚙ → GitHub pull requests, Alt+G)
  async function openInbox() {
    const title = h("h2", {}, "Pull requests");
    if (Date.now() < pluginOff) return pane(title, note("The GitHub plugin isn't available."));
    pane(title, note("Loading…"));
    let r;
    try { r = await get("inbox", {}); } catch (e) { return pane(title, note(offMsg(e), "gh-warn")); }
    const byRepo = p => ({repo: p.repo});
    const sec = (name, list, empty) => [h("div", {class: "gh-sec"}, name + (list.length ? " · " + list.length : "")),
      list.length ? h("div", {class: "gh-list"}, ...list.map(p => prRow(p, byRepo))) : note(empty)];
    pane(title, ...sec("Review requested", r.review_requested, "Nothing waits on your review."),
      ...sec("On your projects' repos", r.projects,
        r.repos.length ? "No open pull requests on " + r.repos.length + (r.repos.length > 1 ? " repositories." : " repository.")
          : "None of your projects has a github.com remote."),
      r.skipped && r.skipped.length ? note("Not searched (not github.com): " + r.skipped.join(", ")) : null,
      h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: openInbox}, "Refresh")));
  }

  // ---- the session's repository (⋯ → GitHub)
  async function openRepo() {
    const s = grovy.session;
    if (!s) return;
    const title = h("h2", {}, "GitHub");
    if (Date.now() < pluginOff) return pane(title, note("The GitHub plugin isn't available."));
    pane(title, note("Loading…"));
    let r;
    try { r = await get("prs", {session: s}); } catch (e) { return pane(title, note(offMsg(e), "gh-warn")); }
    if (r.repo === null) return pane(title, note("grovy doesn't know this session's folder yet — once Claude has run, try again."));
    if (r.repo === false) return pane(title, note("This session's folder isn't a clone of a GitHub repository."));
    if (r.review_of) return openPR({session: s}, r.review_of);
    pane(h("h2", {}, r.repo.slug), h("div", {class: "gh-meta"}, ext(r.url, "Open on GitHub")),
      r.prs.length ? h("div", {class: "gh-list"}, ...r.prs.map(p => prRow(p, () => ({session: s}))))
        : note("No open pull requests."),
      h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: openRepo}, "Refresh"),
        h("button", {class: "gh-btn", onclick: openInbox}, "All pull requests")));
  }

  // ---- one pull request
  function parseDiff(text) {
    const files = [];
    let f = null, old = 0, nw = 0, header = false;
    for (const l of text.split("\n")) {
      if (l.startsWith("diff --git ")) { f = {path: null, oldPath: null, lines: []}; files.push(f); header = true; continue; }
      if (!f) continue;
      if (header) {
        if (l.startsWith("--- ")) f.oldPath = l.startsWith("--- a/") ? l.slice(6) : null;
        else if (l.startsWith("+++ ")) f.path = l.startsWith("+++ b/") ? l.slice(6) : f.oldPath;
        else if (l.startsWith("@@")) header = false;
        if (header) continue;
      }
      const m = l.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (m) { old = +m[1]; nw = +m[2]; f.lines.push({k: "h", text: l}); continue; }
      if (l[0] === "+") f.lines.push({k: "a", text: l, n: nw++, side: "RIGHT"});
      else if (l[0] === "-") f.lines.push({k: "d", text: l, o: old++, side: "LEFT"});
      else if (l[0] === " ") f.lines.push({k: "c", text: l, o: old++, n: nw++, side: "RIGHT"});
    }
    for (const x of files) if (!x.path) x.path = x.oldPath || "?";
    return files;
  }

  async function openPR(ctx, number) {
    const title = h("h2", {}, "#" + number);
    pane(title, note("Loading…"));
    let p;
    try { p = await get("pr", Object.assign({number}, ctx)); } catch (e) { return pane(title, note(offMsg(e), "gh-warn")); }
    if (!p.repo || !p.repo.full) return pane(title, note("This session's folder isn't a clone of a GitHub repository."));
    ctx = {repo: p.repo.full};   // from here on the repository is named outright (a review session can end meanwhile)
    const draft = Object.assign({body: "", comments: []}, p.draft_review || {});
    let saveTimer = null;
    const saveDraft = () => {
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => call("draft", Object.assign({number, body: draft.body, comments: draft.comments,
        commit: draft.commit || undefined}, ctx)).catch(e => grovy.say("The draft wasn't saved: " + e.message)), 500);
    };
    const open = p.state === "OPEN";
    const reload = () => openPR(ctx, number);

    // header
    const stateChip = p.state === "MERGED" ? chip("merged", "busy") : p.state === "CLOSED" ? chip("closed", "bad")
      : p.draft ? chip("draft") : chip("open", "ok");
    const head = h("div", {class: "gh-head"}, h("h2", {}, "#" + p.number + " " + p.title),
      h("div", {class: "gh-meta"}, stateChip, reviewChip(p.review), checkChip(p.check_counts),
        p.repo.slug + " · " + (p.author || "?") + " · ", h("code", {}, (p.fork ? p.fork + ":" : "") + p.head),
        " → ", h("code", {}, p.base), " · +" + (p.additions || 0) + " −" + (p.deletions || 0) + " · ",
        ext(p.url, "GitHub")));

    // checks, description, conversation
    const checks = p.checks.length ? h("details", Object.assign({class: "gh-box"}, on(p.check_counts.fail > 0, "open")),
      h("summary", {}, "Checks: " + ["pass", "fail", "pending", "skip"].filter(k => p.check_counts[k])
        .map(k => p.check_counts[k] + " " + {pass: "passed", fail: "failing", pending: "running", skip: "skipped"}[k]).join(", ")),
      ...p.checks.map(c => h("div", {class: "gh-check"},
        h("span", {}, {pass: "✓", fail: "✗", pending: "●", skip: "–"}[c.state]),
        c.url ? ext(c.url, c.name) : h("span", {}, c.name)))) : null;
    const desc = h("details", Object.assign({class: "gh-box"}, on(p.body && p.body.length < 1500, "open")),
      h("summary", {}, "Description"), h("div", {class: "gh-body"}, p.body ? grovy.md(p.body) : note("No description.")));
    const talk = (p.reviews.length || p.comments.length) ? h("details", {class: "gh-box"},
      h("summary", {}, "Reviews and comments (" + (p.reviews.length + p.comments.length + p.more_comments) + ")"),
      ...p.reviews.map(v => h("div", {class: "gh-cmt"}, h("span", {class: "who"}, (v.author || "?") + " · " +
        (v.state || "").toLowerCase().replace(/_/g, " ")), v.body ? grovy.md(v.body) : null)),
      p.more_comments ? note(p.more_comments + " older comments on GitHub") : null,
      ...p.comments.map(c => h("div", {class: "gh-cmt"}, h("span", {class: "who"}, (c.author || "?") + " · " + ago(c.at)),
        grovy.md(c.body)))) : null;

    // Claude
    const claudeBox = h("div", {class: "gh-box"});
    const drawClaude = () => {
      const kids = [h("div", {style: "font-weight:650;font-size:13.5px"}, "Claude")];
      for (const name of p.sessions) kids.push(h("div", {class: "gh-btns"}, h("code", {}, name),
        h("button", {class: "gh-btn", onclick: () => openSession(name)}, "Open"),
        h("button", {class: "gh-btn bad", onclick: async () => {
          if (!(await grovy.ask(`Close ${name}? Its session and worktree go; the draft review stays.`))) return;
          try { await call("close", {session: name}); } catch (e) { return grovy.say(e.message); }
          reload();
        }}, "Close")));
      if (p.closed_sessions && p.closed_sessions.length) kids.push(note("Closed now that the PR is " + p.state.toLowerCase() + ": " + p.closed_sessions.join(", ")));
      if (open && p.local) kids.push(h("div", {class: "gh-btns"}, h("button", {class: "gh-btn pri", onclick: askClaude},
        p.sessions.length ? "Review again (fresh session)" : "Ask Claude to review")));
      else if (open) kids.push(note("To have Claude review it, clone " + p.repo.slug + " as one of your projects (＋ → New project)."));
      claudeBox.replaceChildren(...kids);
    };
    async function askClaude(confirm) {
      let r;
      try { r = await call("ask", Object.assign({number, head: p.head_sha}, ctx, confirm === true ? {confirm: true} : {})); }
      catch (e) { return grovy.say(e.message); }
      if (r.risky) {
        const ok = await grovy.ask("This PR changes files Claude Code loads when it starts, and can act on: " +
          r.risky.join(", ") + ". Hooks and MCP servers in them run commands on this computer; CLAUDE.md is read as " +
          "your own instructions. Start the review session anyway?");
        return ok ? askClaude(true) : null;
      }
      if (r.started && await grovy.ask(`${r.started} is reviewing #${number}. Open it now?` +
        (r.left && r.left.length ? ` (${r.left.join(", ")} is still working: it closes once it's done.)` : "")))
        return openSession(r.started);
      reload();
    }

    // the draft review
    const lineComments = h("div", {});
    const summary = h("textarea", {class: "gh-text", placeholder: "Summary of your review (markdown)"});
    summary.value = draft.body || "";
    summary.addEventListener("input", () => { draft.body = summary.value; saveDraft(); });
    const drawDraft = () => {
      lineComments.replaceChildren(...draft.comments.map(c => h("div", {class: "gh-cmt mine"},
        h("button", {class: "x", "aria-label": "Remove", onclick: () => removeComment(c.id)}, "✕"),
        h("span", {class: "who"}, (c.by === "claude" ? "Claude" : "You") + " · " + c.path + ":" + c.line +
          (c.side === "LEFT" ? " (old)" : "")), c.body)));
    };
    const removeComment = id => { draft.comments = draft.comments.filter(c => c.id !== id); saveDraft(); drawDraft(); drawDiffMarks(); };
    async function post(event) {
      const n = draft.comments.length;
      const what = {approve: "Approve", comment: "Comment on", request_changes: "Request changes on"}[event];
      if (!(await grovy.ask(`${what} #${number} on GitHub, as you? Posts the summary` +
        (n ? ` and ${n} line comment${n > 1 ? "s" : ""}` : "") + ` on commit ${p.head_sha.slice(0, 7)}.`))) return;
      try { await call("review", Object.assign({number, event, head: p.head_sha, body: draft.body, comments: draft.comments}, ctx)); }
      catch (e) { return grovy.say(e.message); }
      clearTimeout(saveTimer);
      reload();
    }
    const stale = draft.commit && draft.commit !== p.head_sha;
    const reviewBox = open ? h("div", {class: "gh-box"},
      h("div", {style: "font-weight:650;font-size:13.5px;margin-bottom:6px"}, "Your review (draft until you post it)"),
      stale ? h("p", {class: "gh-warn"}, `Claude's comments are on ${draft.commit.slice(0, 7)}; the PR has moved to ` +
        `${p.head_sha.slice(0, 7)} since, so some lines may have shifted. Review again for a fresh look.`) : null,
      summary, lineComments,
      note("Tap a line in the diff below to comment on it."),
      h("div", {class: "gh-btns"},
        h("button", {class: "gh-btn ok", onclick: () => post("approve")}, "Approve"),
        h("button", {class: "gh-btn", onclick: () => post("comment")}, "Comment"),
        h("button", {class: "gh-btn bad", onclick: () => post("request_changes")}, "Request changes"))) : null;

    // merge
    let mergeBox = null;
    if (open && p.methods.length) {
      const sel = h("select", {class: "gh-sel"}, ...p.methods.map(m => h("option", {value: m},
        {squash: "Squash and merge", merge: "Merge commit", rebase: "Rebase and merge"}[m])));
      if (p.method) sel.value = p.method;
      const del = h("input", {type: "checkbox"});
      del.checked = !!p.delete_branch;
      const warnings = () => [p.draft && "it's a draft", p.check_counts.fail && p.check_counts.fail + " check(s) failing",
        p.check_counts.pending && p.check_counts.pending + " check(s) still running",
        p.review !== "APPROVED" && p.review && "it isn't approved", p.mergeable === "CONFLICTING" && "it has conflicts"].filter(Boolean);
      async function merge(auto) {
        const w = warnings().filter(x => !(auto && /running/.test(x)));
        if (!(await grovy.ask((auto ? `Merge #${number} when its checks pass` : `Merge #${number} now`) +
          ` (${sel.selectedOptions[0].textContent.toLowerCase()}, ${p.head} → ${p.base}), only if it's still at ` +
          `${p.head_sha.slice(0, 7)}?` + (del.checked ? " The branch is deleted on GitHub." : "") +
          (w.length ? "\n\nCareful: " + w.join("; ") + "." : "")))) return;
        let r;
        try { r = await call("merge", Object.assign({number, method: sel.value, head: p.head_sha, delete_branch: del.checked, auto}, ctx)); }
        catch (e) { return grovy.say(e.message); }
        grovy.say((auto ? "GitHub merges it once the checks pass." : "Merged.") + (r.notes.length ? " " + r.notes.join("; ") + "." : ""));
        reload();
      }
      mergeBox = h("div", {class: "gh-box"}, h("div", {style: "font-weight:650;font-size:13.5px"}, "Merge"),
        p.auto_merge ? note("Merge when ready is on: GitHub merges it once its checks pass.") : null,
        warnings().length ? h("p", {class: "gh-warn"}, "Careful: " + warnings().join("; ") + ".") : null,
        h("div", {class: "gh-btns"}, sel, h("label", {class: "gh-dim"}, del, " delete branch")),
        h("div", {class: "gh-btns"}, h("button", {class: "gh-btn pri", onclick: () => merge(false)}, "Merge"),
          p.check_counts.pending && !p.auto_merge ? h("button", {class: "gh-btn", onclick: () => merge(true)}, "Merge when ready") : null));
    }

    // files and diff
    const others = new Map();   // "path:SIDE:line" -> [inline comments by others]
    for (const c of p.inline) { const k = c.path + ":" + c.side + ":" + c.line; if (!others.has(k)) others.set(k, []); others.get(k).push(c); }
    const diffBox = h("div", {});
    const rows = new Map();   // "path:SIDE:line" -> the row's "under" container
    function drawDiffMarks() {
      for (const [k, under] of rows) {
        const mine = draft.comments.filter(c => c.path + ":" + c.side + ":" + c.line === k);
        under.replaceChildren(...(others.get(k) || []).map(c => h("div", {class: "gh-cmt"},
          h("span", {class: "who"}, c.author || "?"), c.body)),
          ...mine.map(c => h("div", {class: "gh-cmt mine"}, h("span", {class: "who"}, (c.by === "claude" ? "Claude" : "You") + " · draft"), c.body)));
        under.hidden = !under.children.length;
      }
    }
    function composer(under, path, side, line) {
      if (under.querySelector("textarea")) return;
      const t = h("textarea", {class: "gh-text", placeholder: `Comment on ${path}:${line}`});
      const box = h("div", {}, t, h("div", {class: "gh-btns"},
        h("button", {class: "gh-btn pri", onclick: () => {
          if (!t.value.trim()) return;
          draft.comments.push({id: Math.random().toString(36).slice(2, 10), path, line, side, body: t.value.trim(), by: "you"});
          saveDraft(); drawDraft(); drawDiffMarks();
        }}, "Add to review"),
        h("button", {class: "gh-btn", onclick: () => { box.remove(); under.hidden = !under.children.length; }}, "Cancel")));
      under.hidden = false;
      under.append(box);
      t.focus();
    }
    function fileNode(f) {
      const add = f.lines.filter(l => l.k === "a").length, del = f.lines.filter(l => l.k === "d").length;
      const d = h("details", {class: "gh-file"}, h("summary", {}, f.path + " ", h("span", {class: "a"}, "+" + add), " ",
        h("span", {class: "d"}, "−" + del)));
      d.addEventListener("toggle", () => {
        if (!d.open || d.children.length > 1) return;
        const box = h("div", {class: "gh-diff"});
        for (const l of f.lines) {
          if (l.k === "h") { box.append(h("div", {class: "gh-ln h"}, h("span", {class: "n"}, ""), h("span", {class: "n"}, ""), h("span", {class: "c"}, l.text))); continue; }
          const line = l.side === "LEFT" ? l.o : l.n, k = f.path + ":" + l.side + ":" + line;
          const under = h("div", {class: "gh-under", hidden: ""});
          rows.set(k, under);
          const row = h("div", {class: "gh-ln " + l.k, onclick: () => open && composer(under, f.path, l.side, line)},
            h("span", {class: "n"}, l.o != null ? String(l.o) : ""), h("span", {class: "n"}, l.n != null ? String(l.n) : ""),
            h("span", {class: "c"}, l.text));
          box.append(row, under);
        }
        d.append(box);
        drawDiffMarks();
      });
      const marked = [...others.keys(), ...draft.comments.map(c => c.path + ":")].some(k => k.startsWith(f.path + ":"));
      if (marked || f.lines.length < 80) d.open = true;
      return d;
    }
    async function loadDiff() {
      diffBox.replaceChildren(note("Loading the diff…"));
      let r;
      try { r = await get("diff", Object.assign({number}, ctx)); } catch (e) { return diffBox.replaceChildren(note(e.message, "gh-warn")); }
      const files = parseDiff(r.diff);
      diffBox.replaceChildren(h("div", {class: "gh-sec"}, "Files · " + (p.changed_files || files.length)),
        ...(r.truncated ? [h("p", {class: "gh-warn"}, "The diff is too long to show whole: the rest is on GitHub.")] : []),
        ...files.map(fileNode));
    }

    drawClaude(); drawDraft();
    pane(head, open ? null : note(p.state === "MERGED" ? "Merged " + ago(p.merged) + "." : "Closed " + ago(p.closed) + "."),
      checks, desc, talk, claudeBox, reviewBox, mergeBox, diffBox,
      h("div", {class: "gh-btns"}, h("button", {class: "gh-btn", onclick: reload}, "Refresh"),
        h("button", {class: "gh-btn", onclick: openInbox}, "All pull requests")));
    loadDiff();
  }

  // ---- #123 and PR links in Claude's replies
  const PR_URL = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/pull\/(\d+)(?:[/?#].*)?$/;
  const NUM = /(^|[\s(\[,;:])#(\d{1,6})(?=$|[\s).,;:!?\]])/g;
  const known = new Map();   // session -> Map(number -> {title, state} | null); forgotten when another session opens
  grovy.on("route", () => known.clear());   // a #number that wasn't a PR yet may be one by the time you come back
  grovy.on("render", node => {
    if (Date.now() < pluginOff) return;
    for (const a of node.querySelectorAll("a[href]")) {
      const m = (a.getAttribute("href") || "").match(PR_URL);
      if (!m || a.dataset.ghpr) continue;
      a.dataset.ghpr = "1";
      a.classList.add("ghpr");
      a.addEventListener("click", e => {
        if (e.ctrlKey || e.metaKey || e.shiftKey) return;   // still opens on GitHub when asked to
        e.preventDefault();
        openPR({repo: `github.com/${m[1]}/${m[2]}`}, m[3]);
      });
    }
    const s = grovy.session;
    if (!s) return;
    const hits = [];   // [text node, [numbers]]
    const walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, {acceptNode: t =>
      t.parentElement && t.parentElement.closest("pre, a, button, .ghpr, textarea") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT});
    for (let t; (t = walk.nextNode());) {
      const nums = [...t.data.matchAll(NUM)].map(m => m[2]);
      if (nums.length) hits.push([t, nums]);
    }
    if (!hits.length) return;
    if (!known.has(s)) known.set(s, new Map());
    const cache = known.get(s);
    const want = [...new Set(hits.flatMap(x => x[1]))].filter(n => !cache.has(n));
    const apply = () => {
      for (const [t, _] of hits) {
        if (!t.parentNode) continue;
        const parts = [];
        let last = 0;
        for (const m of t.data.matchAll(NUM)) {
          const info = cache.get(m[2]);
          if (!info) continue;
          const at = m.index + m[1].length;
          parts.push(t.data.slice(last, at), h("span", {class: "ghpr", title: info.title, role: "link", tabindex: "0",
            onclick: () => openPR({session: s}, m[2])}, "#" + m[2]));
          last = at + 1 + m[2].length;
        }
        if (parts.length) t.replaceWith(...parts, t.data.slice(last));
      }
    };
    if (!want.length) return apply();
    call("resolve", {session: s, numbers: want}).then(r => {
      for (const n of want) cache.set(n, (r.found || {})[n] || null);
      apply();
    }).catch(() => {});
  });

  grovy.menu("GitHub", openRepo, {section: "Conversation", sub: "Pull requests: review and merge"});
  grovy.menu("GitHub pull requests", openInbox, {where: "home", sub: "Waiting on your review, and on your projects"});
  grovy.key("Alt+G", openInbox, {label: "GitHub pull requests"});
}, {about: "Review and merge GitHub pull requests: ⚙ → GitHub pull requests (Alt+G), ⋯ → GitHub; Claude can draft the review."});
