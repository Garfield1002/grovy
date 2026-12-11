// SDK sessions: model, effort and permission mode of a running session, from its ⋯ menu ("Model and permissions"),
// and a quiet line above the message box with its permission mode, model and effort. A terminal session
// has these in its terminal, so nothing shows for one. Written only against window.grovy; turn it off in ⚙ → Extensions.
grovy.extension("sdk-settings", grovy => {
  const {h} = grovy;
  grovy.css(`
.modeline { display:block; width:100%; margin:0 0 2px; padding:0 2px; border:0; background:none; color:var(--mut);
  font-size:12px; text-align:left; cursor:pointer; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.modeline[hidden] { display:none; }
.modeline.plan b { color:var(--warn); } .modeline.auto b, .modeline.acceptEdits b { color:var(--ok); }
.sdkopt .sub { display:block; font-weight:400; }`);
  const MODES = {default: ["Default", "Asks before edits and commands"], acceptEdits: ["Accept edits", "Edits files without asking; commands still ask"],
    plan: ["Plan", "Reads and plans; changes nothing until you approve the plan"], auto: ["Auto", "A classifier approves what looks safe"]};
  const modeName = m => (MODES[m] || [m])[0];
  // The machine must know the route: this one always does, another (pc:NAME) says so in its /api/info features.
  const supported = () => {
    const m = grovy.machineOf(grovy.session);
    if (m == null) return true;
    const e = grovy.machines().find(x => x.name === m);
    return !!(e && Array.isArray(e.features) && e.features.includes("sdk-settings"));
  };
  const isSdk = s => !!s && s.kind === "sdk" && s.state !== "exited" && supported();

  const pill = h("button", {class: "modeline", hidden: "", title: "Model and permissions", onclick: () => sheet()});
  grovy.slot("composer").append(pill);
  grovy.on("route", () => { pill.hidden = true; });
  grovy.on("update", st => {
    const m = isSdk(st) && st.meta;
    pill.hidden = !m || !(m.mode || m.model);
    if (pill.hidden) return;
    pill.className = "modeline " + (m.mode || "default");
    pill.replaceChildren(...[m.mode && h("b", {}, modeName(m.mode)), m.model, m.effort].filter(Boolean)
      .flatMap((x, i) => i ? [" · ", x] : [x]));
  });

  async function sheet() {
    const session = grovy.session, base = "/api/sessions/" + encodeURIComponent(session) + "/settings";
    const body = h("div", {}, h("div", {class: "sys"}, "Loading…"));
    grovy.sheet(h("h2", {}, "Model and permissions"), body);
    const draw = d => {
      const opt = (label, sub, on, run, off) => h("button", {class: "item sdkopt" + (on ? " cur" : ""), ...(off ? {disabled: ""} : {}),
        onclick: run}, h("span", {}, (on ? "✓ " : "") + label, sub ? h("span", {class: "sub"}, sub) : null));
      const set = async patch => {
        try { const r = await grovy.api(base, patch); draw(r.modes ? r : await grovy.api(base)); } catch (e) { grovy.say(e.message); }
      };
      const fast = d.fast || {};
      body.replaceChildren(
        h("div", {class: "sect first"}, "Permission mode"),
        ...d.modes.map(m => opt(modeName(m), (MODES[m] || [])[1], m === d.mode, () => set({mode: m}))),
        h("div", {class: "sect"}, "Model"),
        ...d.models.map(m => opt(m.name, m.description, m.resolved === d.model, () => set({model: m.value}))),
        h("div", {class: "note", style: "color:var(--mut);font-size:13px;padding:6px 4px"}, "A new model is used from the next message."),
        ...(d.efforts.length ? [h("div", {class: "sect"}, "Effort"),
          ...d.efforts.map(e => opt(e, "", e === d.effort, () => set({effort: e})))] : []),
        h("div", {class: "sect"}, "Fast mode"),
        opt("Fast mode " + (fast.on ? "on" : "off"), "Claude doesn't offer fast mode to sessions run by grovy's web backend", false, null, true));
    };
    try { draw(await grovy.api(base)); }
    catch (e) { body.replaceChildren(h("div", {class: "errline"}, e.message)); }
  }

  grovy.menu("Model and permissions", sheet, {section: "Session", sub: "Model, effort, permission mode", when: isSdk});
}, {about: "Model, effort and permission mode of a web (SDK) session, in its ⋯ menu"});
