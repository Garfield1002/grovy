// Rewind: a small ⟲ icon after the time and ticks of each message you sent (and "Rewind to here" in the right-click
// menu on a computer). It starts a new session from the conversation as it was just before that message and puts the
// message back in the box to edit. The original session is left as it was, and files are not restored (only the
// conversation is rewound).
//
// A built-in extension that uses only window.grovy; the work is done by plugins/rewind.py (/api/x/rewind/...).
grovy.extension("rewind", grovy => {
  const {h} = grovy;
  let pending = null;   // {name, text}: the message to hand back once the new session is open
  let busy = false;     // a rewind is on its way: another tap must not start a second new session
  // the icon sits in the message's own time-and-ticks line (no extra row); ::after makes the tap target bigger than it
  grovy.css(".rw{display:inline-flex;vertical-align:-2px;position:relative;margin-left:6px;padding:0;border:0;background:none;color:var(--mut);opacity:.75;cursor:pointer}" +
            ".rw::after{content:'';position:absolute;inset:-10px -8px}.rw:hover{opacity:1}");
  const icon = () => {   // Lucide's rotate-ccw, drawn as SVG (h() makes HTML elements only)
    const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
    for (const [k, v] of Object.entries({width: 13, height: 13, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
                                         "stroke-width": 2.2, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true"})) svg.setAttribute(k, v);
    for (const d of ["M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8", "M3 3v5h5"]) {
      const p = document.createElementNS(ns, "path"); p.setAttribute("d", d); svg.append(p);
    }
    return svg;
  };
  grovy.on("route", session => {
    if (!pending || session !== pending.name) return;
    const text = pending.text;
    pending = null;
    grovy.draft(text);
  });
  const rewind = async (session, e) => {
    // a session of another computer (or behind a gateway) is "MACHINE:NAME": grovy sends the request on to that
    // machine, which answers with the new session's own name; shown here it is MACHINE:NAME too
    const machine = session.slice(0, session.indexOf(":") + 1);
    if (busy || !await grovy.ask("Start a new session from the conversation as it was before this message? This session stays as it is, and files are not restored.", "Rewind")) return;
    if (busy) return;   // (another tap got through the question while this one was asked)
    busy = true;
    try {
      const r = await grovy.api("/api/x/rewind/fork", {session, prompt: e.data.prompt, ts: e.ts});
      if (!r || typeof r.name !== "string") throw new Error("unexpected answer");   // (a machine's answer is not ours to trust)
      pending = {name: machine + r.name, text: typeof r.text === "string" ? r.text : e.data.prompt};   // r.text: whole, never cut short
      location.hash = "#/s/" + encodeURIComponent(pending.name);
    } catch (err) { grovy.say("Couldn't rewind: " + err.message); }
    finally { busy = false; }
  };
  grovy.on("render", (node, e) => {
    if (e.type !== "UserPromptSubmit" || !e.data || !e.data.prompt || !node.classList.contains("u")) return;
    const session = grovy.session;
    if (!session) return;
    const stamp = node.querySelector(".st");
    if (stamp) {
      const b = h("button", {class: "rw", onclick: () => rewind(session, e)}, icon());
      stamp.append(grovy.tip(b, "Rewind to here: a new session from the conversation before this message"));
    }
    grovy.contextMenu(node, () => [{label: "Rewind to here", sub: "new session from the conversation before this message",
                                    run: () => rewind(session, e)}], {append: true});
  });
}, {about: "Rewind to a message: a new session from the conversation before it"});
