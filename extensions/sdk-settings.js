// SDK sessions: model, effort and permission mode of a running session, from its ⋯ menu ("Model and permissions"),
// and the current permission mode in a small badge above the message box when it isn't the default. A terminal session
// has these in its terminal, so nothing shows for one. Written only against window.grovy; turn it off in ⚙ → Extensions.
grovy.extension("sdk-settings", grovy => {
  const {h} = grovy;
  grovy.css(`
.modepill { display:block; margin:0 0 4px; padding:2px 10px; border:1px solid var(--line); border-radius:99px; background:var(--card);
  color:var(--fg); font-size:12px; font-weight:600; cursor:pointer; }
.modepill[hidden] { display:none; }
.modepill.plan { border-color:var(--warn); } .modepill.auto, .modepill.acceptEdits { border-color:var(--ok); }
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

  const pill = h("button", {class: "modepill", hidden: "", onclick: () => sheet()});
  grovy.slot("composer").append(pill);
  grovy.on("route", () => { pill.hidden = true; });
  grovy.on("update", st => {
    const mode = isSdk(st) && st.meta && st.meta.mode;
    pill.hidden = !mode || mode === "default";
    if (!pill.hidden) { pill.className = "modepill " + mode; pill.textContent = modeName(mode) + " mode"; }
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
