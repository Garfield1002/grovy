// Help: short in-app guides to grovy's features, in ⚙ → Help. A reading pane per topic, drawn from markdown the way
// replies are (grovy.md), so a guide is just prose. It starts with the issue loop and is meant to grow a topic at a
// time: add an entry to TOPICS and it shows up (with one topic Help opens straight to it; with several it lists them).
//
// A built-in extension that uses only window.grovy. To turn it off: grovy.disable("help") in custom.js.
grovy.extension("help", grovy => {
  const {h, md} = grovy;
  grovy.css(`
.help-head { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:0 40px 10px 0; }
.help-head h2 { margin:0; }
.help-back { display:inline-flex; align-items:center; gap:4px; padding:6px 14px; border:1px solid var(--line);
  border-radius:99px; background:var(--card); color:var(--fg); font:inherit; font-size:14px; font-weight:600;
  min-height:36px; cursor:pointer; }
.help-blurb { color:var(--mut); font-size:13px; margin:2px 0 14px; }`);

  // One entry per topic. `body` is markdown (bold, lists, `code`, --- rules), drawn like a reply by grovy.md; `blurb`
  // is the one dimmed line under its title on the topic list (shown once there's more than one topic).
  // `needsSessions`: about a feature a gateway hides (TRUNK_HIDDEN in grovyd.py), so it isn't offered there.
  // (none today: issues, projects and report work on a gateway by naming a machine)
  const TOPICS = [
    {
      title: "The issue loop",
      blurb: "File a small fix; Claude lands it on its own branch for you to merge.",
      body: `grovy can take a small fix from start to finish on its own. An **issue** is one change, made in a copy of your project — its own branch and folder, its own Claude session — so your main branch isn't touched until you say so.

1. **Start it.** ＋ → **New issue**, or press **Alt+N**. Pick the project and say what to fix in a line — "the clock shows twice above my messages" — then tap **Start**. grovy branches off your default branch and opens a session with Claude already on it.
2. **Let it work.** It's an ordinary session: watch Claude, answer its questions, steer it. When the fix is ready Claude **commits** it on the issue's own branch — nothing reaches your main branch yet.
3. **Finish it.** In that session, ⋯ → **Finish issue**. You see the commits, and one tap **merges** them into your main branch (fast-forward) and cleans everything up: session, branch and folder. Or discard it, and nothing is left behind.

---

**Something wrong with grovy itself?** Press **Alt+R** (or hold two fingers on the screen), paint over what you don't like, add a line about it, and grovy files it as an issue in grovy's own project — the same loop, aimed at grovy.`,
    },
  ];

  const shown = TOPICS.filter(t => !(grovy.trunkOnly && t.needsSessions));

  function openTopic(t, withBack) {
    grovy.sheet({pane: true},
      h("div", {class: "help-head"},
        withBack ? h("button", {class: "help-back", onclick: openHelp}, "← All topics") : null,
        h("h2", {}, t.title)),
      h("div", {class: "md"}, md(t.body)));
  }

  function openHelp() {
    if (shown.length === 1) return openTopic(shown[0], false);   // nothing to pick yet: straight to the one topic
    grovy.sheet({pane: true}, h("h2", {}, "Help"),
      ...shown.map(t => h("button", {class: "item", onclick: () => openTopic(t, true)},
        h("div", {}, h("div", {}, t.title), h("div", {class: "help-blurb", style: "margin:2px 0 0"}, t.blurb)))));
  }

  if (shown.length) grovy.menu("Help", openHelp, {where: "home", section: "grovy", sub: "Short guides to grovy's features"});
}, {about: "⚙ → Help: short guides to grovy's features, starting with the issue loop"});
