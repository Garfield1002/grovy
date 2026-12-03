// Rewind: "⟲ Rewind to here" under each message you sent. It starts a new session from the conversation as it was
// just before that message and puts the message back in the box to edit. The original session is left as it was, and
// files are not restored (only the conversation is rewound).
//
// A built-in extension that uses only window.grovy; the work is done by plugins/rewind.py (/api/x/rewind/...).
grovy.extension("rewind", grovy => {
  const {h} = grovy;
  let pending = null;   // {name, text}: the message to hand back once the new session is open
  grovy.css(".rw{background:none;border:0;color:var(--mut);font-size:12px;padding:2px 6px;cursor:pointer;opacity:.7}.rw:hover{opacity:1}");
  grovy.on("route", session => {
    if (!pending || session !== pending.name) return;
    const text = pending.text;
    pending = null;
    grovy.draft(text);
  });
  grovy.on("render", (node, e) => {
    if (e.type !== "UserPromptSubmit" || !e.data || !e.data.prompt || !node.classList.contains("u")) return;
    const session = grovy.session;
    if (!session || session.includes(":")) return;   // (another computer's session, "pc:NAME", has no transcript here)
    node.append(h("button", {class: "rw", title: "Start a new session from the conversation before this message", onclick: async () => {
      if (!await grovy.ask("Start a new session from the conversation as it was before this message? This session stays as it is, and files are not restored.", "Rewind")) return;
      try {
        const r = await grovy.api("/api/x/rewind/fork", {session, prompt: e.data.prompt, ts: e.ts});
        pending = {name: r.name, text: typeof r.text === "string" ? r.text : e.data.prompt};   // r.text: whole, never cut short
        location.hash = "#/s/" + encodeURIComponent(r.name);
      } catch (err) { grovy.say("Couldn't rewind: " + err.message); }
    }}, "⟲ Rewind to here"));
  });
}, {about: "Rewind to a message: a new session from the conversation before it"});
