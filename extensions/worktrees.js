// Worktrees: git worktrees as first-class places to work. ＋ → New session lists main checkouts only; after picking one
// you choose where in it to start: the main checkout, one of its worktrees (wherever it lives), or a new worktree
// (named, from a base branch, with the git-ignored files that .worktreeinclude lists copied in). The session list
// puts a repository's sessions together and tags each with its worktree. Worktrees can be removed from the same
// place, or when their session is removed from the list, asking first about anything that would be lost.
//
// A built-in extension that uses only window.grovy; the work is done by plugins/worktrees.py (/api/x/worktrees/...).
// Where new worktrees go: ~/.config/grovy/worktrees.json (see the plugin's docstring). To turn it off:
// grovy.disable("worktrees") in custom.js, or ⚙ → Extensions.
grovy.extension("worktrees", grovy => {
  const {h} = grovy;
  const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
  const base = p => p.replace(/\/+$/, "").split("/").pop() || p;
  const ago = t => {
    const s = Math.max(0, Date.now() / 1000 - t);
    return s < 90 ? "now" : s < 5400 ? Math.round(s / 60) + "m" : s < 129600 ? Math.round(s / 3600) + "h" : Math.round(s / 86400) + "d";
  };
  // m: the machine the repository is on (a graft's name; null: this one). Its plugin checks and does everything.
  const api = (route, body, m) => grovy.api("/api/x/worktrees/" + route, body, m ? {machine: m} : undefined);
  const has = m => grovy.machineHas(m || null, "worktrees") !== false;
  // sessions running in a place: for the main checkout by the session's repo (a worktree nested in it isn't "in main"),
  // for a worktree by folder
  const live = (all, path, main, m) => all.filter(s => s.state !== "exited" && s.cwd && (s.machine || null) === (m || null) &&
    (main ? s.repo && !s.repo.wt && s.repo.root === path : s.cwd === path || s.cwd.startsWith(path.replace(/\/+$/, "") + "/")));
  const names = ss => ss.map(s => s.name).join(", ");

  // ---- the session list: one block per repository, the worktree named on each card
  grovy.sessionGroup((s, all) => {
    const r = s.repo;
    if (!r || !r.root) return null;
    if (r.wt) return {key: r.root, name: base(r.root), tag: r.name};
    const mates = all.filter(x => x.repo && x.repo.root === r.root && (x.machine || "") === (s.machine || "")).length;
    return mates > 1 ? {key: r.root, name: base(r.root), tag: "main"} : {key: r.root};
  });

  // ---- ＋ New session: where in the repository?
  async function load(folder, m) {
    const [info, sessions] = await Promise.all([api("list?path=" + encodeURIComponent(folder.path), undefined, m), grovy.api("/api/sessions")]);
    return {info, all: sessions.sessions};
  }
  grovy.newSessionStep(async (folder, ctx) => {
    if (!has(ctx.machine)) return null;   // that machine has no worktrees plugin
    let got;
    try { got = await load(folder, ctx.machine); } catch (e) { return null; }   // not a git repository, or git failed: start in the folder as before
    return where(folder, got.info, got.all, ctx);
  });
  async function reshow(folder, ctx) {   // the step again, freshly read (after a worktree was removed, say)
    try {
      const {info, all} = await load(folder, ctx.machine);
      grovy.sheet(h("button", {class: "more", onclick: ctx.back}, "‹ Back"), ...where(folder, info, all, ctx));
    } catch (e) { grovy.say(e.message); }
  }

  function where(folder, info, all, ctx) {
    const here = [{kind: "main", path: info.repo, title: base(info.repo), branch: info.main.branch, dirty: info.main.dirty, mtime: 1e12},
      ...info.worktrees.filter(w => !w.missing).map(w => ({kind: "wt", path: w.path, title: w.name, branch: w.branch, dirty: w.dirty,
        mtime: w.mtime, detached: w.detached, issue: w.issue}))];
    const sub = x => [x.kind === "main" ? "main checkout" : null, x.branch ? "⎇ " + x.branch : x.detached ? "detached HEAD" : null,
      x.kind === "wt" ? ago(x.mtime) : null, x.dirty ? x.dirty + " uncommitted" : null, x.issue ? "issue" : null,
      live(all, x.path, x.kind === "main", ctx.machine).length ? "session " + names(live(all, x.path, x.kind === "main", ctx.machine)) : null].filter(Boolean).join(" · ");
    const start = x => {
      const running = live(all, x.path, x.kind === "main", ctx.machine);
      if (!running.length) return ctx.done(x.path);
      grovy.sheet(h("h2", {}, x.title), h("p", {class: "note"}, `A session is already running here: ${names(running)}.`),
        h("div", {class: "row"}, h("button", {class: "btn", onclick: () => ctx.done(x.path)}, "Start another here"),
          ...running.map(s => h("button", {class: "btn allow", onclick: () => { grovy.closeSheet(); location.hash = "#/s/" + encodeURIComponent(s.name); }},
            "Open " + s.name))));
    };
    return [h("h2", {}, "New session"), h("p", {class: "note", style: "margin:-6px 0 10px"}, `Where in ${base(info.repo)}?`),
      h("button", {class: "btn", style: "width:100%;margin:0 0 10px", onclick: () => create(folder, info, ctx)}, "＋ New worktree…"),
      grovy.picker({items: here, title: x => x.title, sub, recent: x => x.mtime, placeholder: "Filter worktrees…", onPick: start}),
      info.worktrees.some(w => !w.missing && !w.issue)
        ? h("button", {class: "more", style: "margin-top:10px", onclick: () => removal(folder, info, all, ctx)}, "Remove a worktree…") : null];
  }

  // ---- a new worktree
  function create(folder, info, ctx) {
    const name = h("input", {class: "field", placeholder: "name, also the branch (letters, digits, . _ -)", autocapitalize: "off", autocorrect: "off"});
    const baseSel = h("select", {class: "field"}, ...[info.default, ...info.branches.filter(b => b !== info.default)].filter(Boolean)
      .map(b => h("option", {value: b}, b + (b === info.default ? " (default)" : ""))));
    const hint = h("div", {class: "note"});
    const go = h("button", {class: "btn allow", disabled: ""}, "Create and continue");
    const note = h("div", {class: "note"});
    const exists = () => info.branches.includes(name.value);
    const where_ = () => info.location.replace("{name}", name.value);
    const check = () => {
      go.disabled = !(NAME_RE.test(name.value) && !name.value.includes("..") && !name.value.endsWith(".lock"));
      baseSel.disabled = exists();
      hint.textContent = !name.value ? `New worktrees go in ${info.location}`
        : exists() ? `The branch ${name.value} exists: it is checked out in ${where_()}`
        : `${where_()}, a new branch off ${baseSel.value}`;
    };
    name.oninput = baseSel.onchange = check;
    go.onclick = async () => {
      go.disabled = true; note.className = "note"; note.textContent = "Making the worktree…";
      try {
        const r = await api("create", {path: info.repo, name: name.value, base: exists() ? undefined : baseSel.value}, ctx.machine);
        if (r.problems.length && !await grovy.ask(   // read first: New session draws over it, and closing it would cancel that
          `${r.copied} file${r.copied === 1 ? "" : "s"} copied from .worktreeinclude; not copied: ${r.problems.join("; ")}`, "Continue")) return;
        ctx.done(r.path);
      } catch (e) { note.className = "errline"; note.textContent = e.message; check(); }
    };
    check();
    grovy.sheet(h("button", {class: "more", onclick: () => reshow(folder, ctx)}, "‹ Back"),
      h("h2", {}, "New worktree"), h("div", {class: "lbl"}, "Name"), name, h("div", {class: "lbl"}, "Based on"), baseSel,
      hint, note, h("div", {class: "row"}, go));
    name.focus();
  }

  // ---- removing one: what would be lost is listed first, and nothing is lost without a tap on Remove
  function removal(folder, info, all, ctx) {
    grovy.sheet(h("button", {class: "more", onclick: () => reshow(folder, ctx)}, "‹ Back"), h("h2", {}, "Remove a worktree"),
      grovy.picker({items: info.worktrees.filter(w => !w.missing && !w.issue), title: w => w.name,
        sub: w => [w.branch ? "⎇ " + w.branch : "detached HEAD", w.dirty ? w.dirty + " uncommitted" : null,
          live(all, w.path, false, ctx.machine).length ? "session " + names(live(all, w.path, false, ctx.machine)) : null].filter(Boolean).join(" · "),
        recent: w => w.mtime, placeholder: "Filter worktrees…", onPick: w => confirmRemoval(folder, w, ctx)}));
  }

  // ctx: back to the step's list afterwards; without it (after a session was removed) the sheet just closes
  // Returns once the sheet is closed by its buttons (dismissing it by tapping outside leaves the promise pending).
  async function confirmRemoval(folder, w, ctx, quiet, machine) {
    const m = ctx ? ctx.machine : machine;
    let c, closed;
    const waited = new Promise(r => { closed = r; });
    try { c = await api("remove", {path: w.path, check: true}, m); } catch (e) { return quiet ? null : grovy.say(e.message); }
    const finish = () => { if (ctx) reshow(folder, ctx); else grovy.closeSheet(); closed(); };
    const lost = [];
    const n = (k, one, many) => `${k} ${k === 1 ? one : many}`;
    const k = c.risks;
    if (k.uncommitted === "unknown") lost.push("git can't say whether there is uncommitted work: assume there is");
    else if (k.uncommitted) lost.push(`${n(k.uncommitted, "uncommitted file is", "uncommitted files are")} deleted for good`);
    if (k.ignored === "unknown") lost.push("git can't list the ignored files (.env, local data...) here: they are deleted too");
    else if (k.ignored) lost.push(`${n(k.ignored, "ignored file or folder (.env, node_modules...) is", "ignored files or folders (.env, node_modules...) are")} deleted for good`);
    if (k.submodules === "unknown") lost.push("git can't list the submodules here: work inside them is deleted too");
    else if (k.submodules) lost.push(`${n(k.submodules, "submodule is", "submodules are")} checked out here: whatever is uncommitted inside them is deleted too`);
    if (k.detached) lost.push(`${n(k.detached, "commit exists", "commits exist")} only here, on a detached HEAD: no branch keeps them, they are lost`);
    if (k.unmerged) lost.push(`${n(k.unmerged, "commit exists", "commits exist")} only here (kept on the branch ${c.branch}, which stays)`);
    for (const s of c.sessions) lost.push(`session ${m ? m + ":" + s : s} is running here and will be stopped`);
    const canDelete = !!c.branch && c.branch !== c.default;
    const tick = h("input", {type: "checkbox"}); tick.checked = !k.unmerged;
    const note = h("div", {class: "note"});
    const go = h("button", {class: "btn " + (lost.length ? "deny" : "allow")}, "Remove");   // red when something is lost
    go.onclick = async () => {
      go.disabled = true; note.className = "note"; note.textContent = "Removing…";
      try {
        if (c.sessions.length) {   // look again before stopping anything: a refused removal must not cost the sessions
          const again = await api("remove", {path: w.path, check: true}, m);
          if (again.seen !== c.seen || JSON.stringify(again.risks) !== JSON.stringify(c.risks)) {
            go.disabled = false; note.className = "errline"; note.textContent = "What would be lost has changed: look again.";
            return;
          }
        }
        // the plugin names sessions as that machine knows them; the page's names carry the machine
        for (const s of c.sessions) await grovy.api(`/api/sessions/${encodeURIComponent(m ? m + ":" + s : s)}/kill`, {});
        const r = await api("remove", {path: w.path, confirm: c.risks, seen: c.seen, delete_branch: canDelete && tick.checked}, m);
        grovy.say(`Removed ${w.name}.` + (canDelete && tick.checked && r.branch_kept ? ` The branch ${r.branch} was kept: ${r.branch_kept}` : ""));
        finish();
      } catch (e) { go.disabled = false; note.className = "errline"; note.textContent = e.message; }
    };
    grovy.sheet(h("h2", {}, `Remove ${w.name}?`),
      h("p", {class: "note", style: "margin:-6px 0 10px"}, w.path),
      lost.length ? h("div", {class: "warnline"}, ...lost.flatMap((t, i) => i ? [h("br"), t] : [t]))
        : h("p", {style: "margin:0 0 12px"}, "Nothing is lost: no uncommitted work, no ignored files, and every commit is in another branch."),
      canDelete ? h("label", {class: "toggle"}, tick, `Also delete the branch ${c.branch} if it is fully merged`) : null,
      note, h("div", {class: "row"}, h("button", {class: "btn", onclick: finish}, "Cancel"), go));
    if (!ctx) await waited;
  }

  // ---- removing a worktree's session from the list: offer to delete its worktree (and branch) too, asking as above
  grovy.on("remove", async ss => {
    const seen = new Set();
    for (const s of ss) {   // one worktree at a time: each sheet waits for its answer
      const p = s.cwd;   // where the session is (the same folder s.repo was worked out from); the plugin finds the worktree's root
      const m = s.machine || null;
      if (s.issue || !s.repo || !s.repo.wt || !p || !has(m) || seen.has(m + s.repo.name + s.repo.root)) continue;
      seen.add(m + s.repo.name + s.repo.root);
      try { await confirmRemoval(s.repo.root, {path: p, name: s.repo.name || base(p)}, null, true, m); }
      catch (e) { grovy.say(e.message); }
    }
  });
}, {about: "Git worktrees: choose or make one when starting a session; a repository's sessions listed together."});
