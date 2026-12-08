// Issues: one small fix, in a session of its own. ＋ → New issue (home screen), or Alt+N: pick a project, say what to fix;
// grovy makes a branch off the default branch in a git worktree of its own and starts Claude there with your words.
// ⋯ → Finish issue (in that session): see its commits, then merge them (fast-forward, done by grovy) and close it
// all (session, worktree, branch), or discard it.
//
// A built-in extension that uses only window.grovy; the work is grovy's own (grovylib/issues.py, /api/issues).
// To turn it off: grovy.disable("issues") in custom.js.
grovy.extension("issues", grovy => {
  const {h} = grovy;
  grovy.css(`
.iss-c { font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace; background:var(--bg); border-radius:8px; padding:8px 10px;
  margin:0 0 12px; white-space:pre-wrap; overflow-wrap:anywhere; max-height:14em; overflow:auto; }
.iss-meta { font-size:13px; color:var(--mut); margin:2px 0 12px; overflow-wrap:anywhere; }
.iss-meta b { color:var(--fg); font-family:ui-monospace,monospace; font-weight:600; }
.iss-back { display:inline-flex; align-items:center; gap:5px; max-width:100%; margin:0 0 12px; padding:5px 13px 5px 11px;
  border:1px solid var(--line); border-radius:99px; background:var(--card); color:var(--fg); font:inherit; font-size:13.5px;
  font-weight:600; min-height:32px; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
.iss-back .chev { flex:none; font-size:18px; line-height:1; color:var(--mut); }
/* title and back pill share a row (the ✕ lives in the top-right, so leave it room) */
.iss-head { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:0 40px 14px 0; }
.iss-head h2 { margin:0; } .iss-head .iss-back { margin:0; min-width:0; }`);
  const base = p => p.replace(/\/+$/, "").split("/").pop() || p;
  const buttons = (...b) => h("div", {style: "display:flex;gap:10px;flex-wrap:wrap"}, ...b);
  const btn = (label, cls, run) => h("button", {class: "btn " + cls, onclick: run}, label);
  // grovy's commands (issue.new/finish/set/remove); the older route for another machine's session, or for a grovyd
  // older than the command (the page reloads at once, grovyd only when restarted)
  const noCmd = e => (e.code === "not_found" && /^no command/.test(e.message)) || (!e.code && /^not found$/i.test(e.message));
  async function run(cmd, args, path, body, session) {
    if (session && session.includes(":")) return grovy.api(path, body);
    try { return await grovy.call(cmd, args); } catch (e) { if (!noCmd(e)) throw e; }
    return grovy.api(path, body);
  }
  function home(msg) {   // the home screen closes any open sheet as it opens: say msg once it's there
    if (location.hash === "#/" || location.hash === "") { if (msg) grovy.say(msg); return; }
    if (msg) addEventListener("hashchange", () => grovy.say(msg), {once: true});
    location.hash = "#/";
  }

  async function newIssue() {
    let projects;
    try { projects = (await grovy.api("/api/issues/projects")).projects; } catch (e) { return grovy.say(e.message); }
    if (!projects.length) return grovy.say("No project to start an issue in: an issue needs a git repository Claude " +
      "already trusts (run claude once in it on the computer, and accept its trust prompt).");
    // On a phone, two steps, so neither screen overflows: first pick the project, then describe the issue (the text
    // box wants the room, and the keyboard eats half the viewport). A wide screen (a PC) has room for both on one
    // sheet, so there they go together. With only one project there's nothing to pick either way, so the issue step
    // opens straight away.
    const several = projects.length > 1, wide = matchMedia("(min-width: 1000px)").matches;
    const single = several && wide;   // both the project and the issue on one sheet
    let picked = several ? null : projects[0], busy = false;   // one issue per tap, even if the text or project changes
    const ask = h("input", {type: "checkbox"});
    const note = h("div", {class: "note"});
    const start = h("button", {class: "btn allow", disabled: ""}, "Start");
    const next = h("button", {class: "btn allow", disabled: ""}, "Next");
    // The message box, as its own component: same formatting, 📎 attachments and ✕; Ctrl/Cmd+Enter starts the issue,
    // like it sends a message. Attachments upload before the session exists (staging), and the first message names them.
    const box = grovy.promptBox({
      placeholder: "What to fix, e.g. “the time shown twice above my messages”",
      upload: async f => {
        const r = await fetch("/api/issues/attachments", {method: "POST", body: f,
          headers: {"Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(f.name)}});
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || r.statusText);
        return {path: j.path, size: j.size};
      },
      onInput: () => valid(), onAttachments: () => valid(),
      onSubmit: () => { if (!start.disabled) start.click(); },
    });
    const valid = () => { start.disabled = busy || box.hasBusy() || !(picked && (box.input.value.trim() || box.attachments().length)); };
    const list = grovy.picker({
      items: projects, title: p => base(p.path), sub: p => `from ${p.base} · ${p.path}`, recent: p => p.recent,
      selected: picked, placeholder: "Search projects…", onPick: p => { picked = p; next.disabled = false; valid(); }});
    next.onclick = () => issueStep();
    start.onclick = async () => {
      busy = true; valid(); note.className = "note"; note.textContent = "Making the worktree, starting Claude…";
      const words = box.outgoingText();   // the words plus any "Attached: <path>" lines, as the message box composes them
      try {
        const r = await run("issue.new", {path: picked.path, text: words, ask: ask.checked}, "/api/issues",
                            {path: picked.path, text: words, ask: ask.checked});
        grovy.closeSheet();
        // couldn't be queued: once the session is open, put it in the message box to send yourself
        if (!r.queued) addEventListener("hashchange", () => grovy.draft(words), {once: true});
        location.hash = "#/s/" + encodeURIComponent(r.name);
      } catch (e) {
        if (!note.isConnected) grovy.say("The issue didn't start: " + e.message);   // the sheet was closed meanwhile
        else { note.className = "errline"; note.textContent = e.message; }
      } finally { busy = false; valid(); }
    };
    const meta = () => h("p", {class: "iss-meta", style: "margin-top:0"}, "A branch in a worktree of its own, a " +
      "session for it. When Claude has committed the fix, ⋯ → Finish issue merges it and cleans up.");
    const projectStep = () => grovy.sheet(h("h2", {}, "New issue"), meta(),
      h("div", {class: "lbl"}, "Project"), list, h("div", {class: "row"}, next));
    function issueStep() {
      // On a multi-project issue the chosen project rides along as a back pill, inlined with the title to save a
      // row: it names the pick and taps back to change it. With one project there's no pill, so the title stands
      // on its own above the explanatory line.
      const head = several
        ? h("div", {class: "iss-head"},
            h("button", {class: "iss-back", onclick: projectStep}, h("span", {class: "chev"}, "‹"), base(picked.path)),
            h("h2", {}, "New issue"))
        : h("h2", {}, "New issue");
      grovy.sheet(head, several ? null : meta(),
        h("div", {class: "lbl"}, "The issue"), box.el,
        h("label", {class: "toggle"}, ask, "Ask before running tools"), note, h("div", {class: "row"}, start));
      valid();
      box.focus();
    }
    function singleStep() {
      // A wide screen fits the project picker and the issue box on one sheet (the picker's list scrolls at 38vh), so
      // there's no project step to step back from and no back pill: title, picker, box, Ask and Start all together.
      grovy.sheet(h("h2", {}, "New issue"), meta(),
        h("div", {class: "lbl"}, "Project"), list,
        h("div", {class: "lbl"}, "The issue"), box.el,
        h("label", {class: "toggle"}, ask, "Ask before running tools"), note, h("div", {class: "row"}, start));
      valid();
      box.focus();
    }
    valid();
    if (single) singleStep(); else if (several) projectStep(); else issueStep();
  }
  // Alt+N opens the same sheet from anywhere (shown beside the item in the ＋ menu, with a keyboard)
  grovy.menu("New issue", newIssue, {where: "new", sub: "A quick fix in a worktree of its own", key: "Alt+N"});

  const draftRebase = base => `Rebase this branch onto ${base}, run the tests, and fix anything that breaks.`;
  async function finishSheet(session) {
    let st;
    try { st = await grovy.api("/api/issues/" + encodeURIComponent(session)); } catch (e) { return grovy.say(e.message); }
    const what = h("p", {class: "iss-meta"}, h("b", {}, st.branch), " → ", h("b", {}, st.base), " · ",
      `${st.ahead} commit${st.ahead === 1 ? "" : "s"}`, st.behind ? ` · ${st.base} has ${st.behind} new` : "");
    const commits = st.commits.length ? h("div", {class: "iss-c"}, st.commits.join("\n")) : null;
    const draft = text => () => { grovy.closeSheet(); grovy.draft(text); };
    let why = null, fix = null;
    if (st.error) why = st.error;
    else if (st.dirty.length) {
      why = "There are uncommitted changes in the issue's worktree:";
      fix = btn("Ask Claude to commit", "allow", draft("Commit your changes on this branch (run the tests first)."));
    } else if (!st.ahead) why = "Nothing to merge yet: there are no commits on the issue's branch.";
    else if (st.behind) {
      // grovy rebases it (no Claude). Only a rebase that conflicts falls back to asking Claude.
      why = `${st.base} has moved on since this issue started (${st.behind} new commit${st.behind === 1 ? "" : "s"}): ` +
        `${st.branch} is rebased onto it before merging. grovy does this when it's automatic; a conflict needs Claude.`;
      fix = btn(`Rebase onto ${st.base}`, "allow", async () => {
        fix.disabled = true; fix.textContent = "Rebasing…";
        try {
          await run("issue.set", {issue: session, rebase: true}, `/api/issues/${encodeURIComponent(session)}/rebase`, {}, session);
          // now caught up with the base: reopen with the Merge button, unless the user left the sheet meanwhile
          if (fix.isConnected) finishSheet(session);
        } catch (e) {   // couldn't do it on its own (a conflict, usually): hand it to Claude
          grovy.sheet(h("h2", {}, "Finish issue"), what, commits, h("p", {style: "margin:0 0 10px"}, e.message),
            buttons(btn("Ask Claude to rebase", "allow", draft(draftRebase(st.base))),
              discard, btn("Close", "", grovy.closeSheet)));
        }
      });
    }
    const discard = btn("Discard", "deny", async () => {
      const sure = await grovy.ask(`Discard ${st.branch}? Its session stops, and its worktree and branch are ` +
        "deleted, commits and uncommitted changes included.", "Discard", {danger: true});
      if (!sure) return;
      try {
        const r = await run("issue.remove", {issue: session}, `/api/issues/${encodeURIComponent(session)}/discard`, {}, session);
        home(r.message === "discarded" ? "" : "Issue discarded, but " + r.message.replace(/^discarded; /, ""));
      } catch (e) { grovy.say(e.message); }
    });
    if (why) return grovy.sheet(h("h2", {}, "Finish issue"), what, commits, h("p", {style: "margin:0 0 10px"}, why),
      st.dirty.length ? h("div", {class: "iss-c"}, st.dirty.join("\n")) : null,
      buttons(...(fix ? [fix] : []), discard, btn("Close", "", grovy.closeSheet)));
    const close = btn("Close", "", grovy.closeSheet);
    const merge = btn(`Merge into ${st.base}`, "allow", async () => {
      const all = [merge, discard, close];
      all.forEach(b => { b.disabled = true; }); merge.textContent = "Merging…";
      try {
        // only the commits shown here: if Claude committed again since, grovy refuses and you look again
        const r = await run("issue.finish", {issue: session, tip: st.tip}, `/api/issues/${encodeURIComponent(session)}/finish`,
                            {tip: st.tip}, session);
        home("Issue finished: " + r.message + ".");
      } catch (e) { grovy.say(e.message); }
    });
    grovy.sheet(h("h2", {}, "Finish issue"), what, commits,
      h("p", {class: "iss-meta"}, `Fast-forwards ${st.base} to these commits, then stops the session and deletes ` +
        "its worktree and branch. Nothing is pushed."),
      buttons(merge, discard, close));
  }
  grovy.menu("Finish issue", finishSheet,
    {where: "session", section: "Session", when: state => !!(state && state.issue && !state.issue.tag)});
  // The palette's issue.* commands open these sheets: what they need (the commit you reviewed) is what they show
  grovy.interactive("issue.new", () => newIssue());
  for (const name of ["issue.finish", "issue.set", "issue.remove"])
    grovy.interactive(name, (a, {form}) => a.issue || grovy.session ? finishSheet(a.issue || grovy.session) : form());

  // When Claude's last answer in an issue session reads like it's wrapped up, offer two shortcuts just above the
  // message box: a review pass before merging, and the Finish-issue sheet itself. The "looks finished" test is a
  // rough grep of that answer (grovy keeps the first ~200 chars as s.activity when a turn ends) — it's only a
  // shortcut, so a false positive or miss costs nothing; the real merge still goes through the sheet above.
  const DONE_RE = /\b(done|finish|merg|complete|ready)/i;
  const review = baseBranch => `Before I finish this issue, run an adversarial review of the work on this branch. ` +
    `Launch a subagent to review the full diff against ${baseBranch} with fresh, critical eyes: have it hunt for ` +
    `correctness bugs, missed edge cases, regressions and anything out of step with the codebase, and report only ` +
    `real problems — most serious first, no rubber-stamping. Then tell me what it found and fix anything that matters.`;
  grovy.css(`
.iss-bar { display:flex; gap:8px; margin:0 0 8px; }
.iss-bar[hidden] { display:none; }
.iss-bar .btn { flex:1; min-height:38px; font-size:13px; }`);
  let open = null;   // {name, base} when the open session is an issue whose last answer looks finished, else null
  const reviewBtn = btn("Review", "", () => { if (open) grovy.draft(review(open.base)); });
  const finishBtn = btn("Finish issue", "allow", () => { if (open) finishSheet(open.name); });
  const bar = h("div", {class: "iss-bar", hidden: ""}, reviewBtn, finishBtn);
  grovy.slot("composer").append(bar);
  grovy.on("route", () => { open = null; bar.hidden = true; });
  grovy.on("update", s => {
    const show = !!(s.issue && !s.issue.tag && s.accepts_input && DONE_RE.test(s.activity || ""));
    open = show ? {name: s.name, base: s.issue.base} : null;
    bar.hidden = !show;
  });
}, {about: "＋ → New issue (Alt+N), ⋯ → Finish issue"});
