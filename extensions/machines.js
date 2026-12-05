// ⚙ → Machines: the machines behind this page (a gateway's grafts; on a trunk that runs sessions too, "this computer"
// as well), each with its state, grovy version and plugins, and a warning when a graft runs another release than this
// trunk. Tap one for its sheet (Machines → NAME). Not shown on a one-machine grovy with no peers.
//
// The sheet is the home of per-machine settings: other code adds a section with grovy.machineSettings(fn).
// Read-only for now: a graft is updated on its own machine (`grovy update`), never from here.
grovy.extension("machines", grovy => {
  const {h} = grovy;
  const label = m => m.local ? "This computer" : m.name;
  const dot = {online: "●", connecting: "◌", stale: "▲", offline: "○"};

  // this trunk's own /api/info (a graft's comes with grovy.machines())
  const mine = async () => { try { return await grovy.api("/api/info"); } catch (e) { return null; } };

  function warning(m, trunk) {
    if (m.local || !m.skew) return null;
    const t = trunk && trunk.version ? "this trunk runs " + trunk.version : "this trunk is on another release";
    return h("p", {class: "warnline"}, m.api === 0 || !m.version
      ? m.name + " runs an older grovy than this trunk. Update it on that machine with `grovy update`."
      : m.name + " runs grovy " + m.version + ", " + t + ": update the older one with `grovy update` on its own machine.");
  }

  const kv = (k, v) => h("div", {class: "mch-kv"}, h("span", {}, k), h("span", {}, v));

  async function machineSheet(m) {
    const i = await mine();   // this trunk's version for the warning; for "This computer", all of what it has
    const plugins = m.local ? (i ? i.plugins.map(p => p.name) : null) : m.plugins;
    const version = m.local ? (i && i.version) : m.version;
    // info is that machine's own /api/info: the trunk's for "This computer"; a graft's isn't read here (null)
    const sections = grovy.machineSettings().map(fn => { try { return fn(m, m.local ? i : null); } catch (e) { return null; } }).filter(Boolean);
    grovy.sheet(h("h2", {}, "Machines → " + label(m)),
      ...[warning(m, i)].filter(Boolean),
      h("div", {class: "mch-rows"},
        kv("State", m.state),
        kv("grovy", version || (m.api === 0 ? "older (no version info)" : "unknown")),
        kv("Plugins", plugins ? (plugins.join(", ") || "none") : "unknown"),
        ...(m.local && i && i.plugins_failed.length ? [kv("Failed plugins", i.plugins_failed.join(", "))] : [])),
      ...sections);
  }

  function list() {
    const ms = grovy.machines();
    grovy.sheet(h("h2", {}, "Machines"), ...ms.map(m => h("button", {class: "item", onclick: () => machineSheet(m)},
      h("span", {}, (dot[m.state] || "?") + " " + label(m)),
      h("span", {class: "sub"}, m.local ? "" : [m.version || (m.api === 0 ? "older grovy" : ""), m.skew ? "⚠ other version" : ""].filter(Boolean).join(" · ")))));
  }

  // only where there is a machine besides this one
  grovy.menu("Machines", list, {where: "home", section: "grovy", when: () => grovy.machines().some(m => !m.local)});
  grovy.css(`
.mch-rows { margin:10px 0; }
.mch-kv { display:flex; justify-content:space-between; gap:12px; padding:5px 0; border-top:1px solid var(--line); font-size:14px; }
.mch-kv span:last-child { color:var(--mut); overflow-wrap:anywhere; text-align:right; }`);
}, {about: "List the machines behind this page: version, plugins, and a warning when one needs updating"});
