// ⚙ → Machines: the machines behind this page (a gateway's grafts; on a trunk that runs sessions too, "this computer"
// as well), each with its state, grovy version and plugins, and a warning when a graft runs another release than this
// trunk. Tap one for its sheet (Machines → NAME). Not shown on a one-machine grovy with no peers.
//
// The sheet is the home of per-machine settings: other code adds a section with grovy.machineSettings(fn).
// Its settings (idle, default model...) are that machine's own /api/config document, drawn generically: a toggle for a
// bool, a number field for an int, a select for a choice, whatever the machine lists; what it lists as read-only is
// shown greyed (change it there with `grovy setup`). A graft is updated on its own machine (`grovy update`), never here.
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

  // The settings document of one machine: {settings: [{key, type, value, label, help?, min?, max?, choices?, free?}],
  // readonly: [{key, label, value}]}. The machine validates what is saved; its refusal is shown under the field.
  function drawSettings(m, box, doc) {
    const mach = m.local ? undefined : {machine: m.name};
    const row = x => {
      const err = h("p", {class: "warnline hidden"});
      const save = async value => {
        try { drawSettings(m, box, await grovy.api("/api/config", {key: x.key, value}, mach)); }
        catch (e) {   // back to the machine's value: the control must not show what wasn't saved
          if (ctl.type === "checkbox") ctl.checked = x.value === true; else ctl.value = x.value;
          err.textContent = "Not saved: " + e.message; err.classList.remove("hidden");
        }
      };
      let ctl;
      if (x.type === "bool") {
        ctl = h("input", {type: "checkbox"});
        ctl.checked = x.value === true;
        ctl.onchange = () => save(ctl.checked);
        return h("div", {}, h("label", {class: "toggle ext"}, ctl, h("div", {}, h("div", {}, x.label),
          x.help ? h("div", {class: "sub"}, x.help) : null)), err);
      }
      if (x.type === "int") {
        ctl = h("input", {type: "number", min: x.min, max: x.max, step: 1, value: x.value ?? "", class: "field", style: "width:7em"});
        ctl.onchange = () => save(ctl.value === "" ? null : Number(ctl.value));
      } else if (x.type === "choice") {
        const ch = x.choices || [];
        ctl = h("select", {class: "field"}, ...(ch.some(c => c.value === x.value) ? [] : [h("option", {value: x.value}, x.value)]),
          ...ch.map(c => h("option", {value: c.value}, c.label)));
        ctl.value = x.value;
        ctl.onchange = () => save(ctl.value);
      } else return null;   // a type this page doesn't know (a newer machine): left out
      return h("div", {class: "mch-field"}, h("div", {}, x.label), ctl, x.help ? h("div", {class: "sub"}, x.help) : null, err);
    };
    const ro = doc.readonly || [];
    box.replaceChildren(
      ...(doc.settings || []).map(row).filter(Boolean),
      ...(doc.settings && doc.settings.length ? [] : [h("p", {class: "sub"}, "Nothing to set on this machine from here.")]),
      ...(ro.length ? [h("div", {class: "lbl"}, "Not changeable from here"),
        ...ro.map(r => h("div", {class: "mch-kv mch-ro"}, h("span", {}, r.label), h("span", {}, r.value === true ? "yes" : r.value === false ? "no" : String(r.value)))),
        h("p", {class: "sub"}, "Change these on " + (m.local ? "this computer" : m.name) + " itself (grovy setup).")] : []));
  }

  function settingsBox(m) {
    const box = h("div", {class: "mch-set"}, h("p", {class: "sub"}, "Loading settings…"));
    grovy.api("/api/config", undefined, m.local ? undefined : {machine: m.name}).then(doc => drawSettings(m, box, doc), e => {
      const old = m.api === 0 || (e.status === 404 && !/no machine named/.test(e.message));
      box.replaceChildren(h("p", {class: "warnline"}, old ? "This machine's grovy is too old to be configured from here." : e.message));
    });
    return box;
  }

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
      h("div", {class: "lbl"}, "Settings on " + label(m)), settingsBox(m),
      ...sections);
  }

  function list() {
    const ms = grovy.machines();
    grovy.sheet(h("h2", {}, "Machines"), ...ms.map(m => h("button", {class: "item", onclick: () => machineSheet(m)},
      h("span", {}, (dot[m.state] || "?") + " " + label(m)),
      h("span", {class: "sub"}, m.local ? "" : [m.version || (m.api === 0 ? "older grovy" : ""), m.skew ? "⚠ other version" : ""].filter(Boolean).join(" · ")))));
  }

  // from other features (Idle, Model): the sheet of one machine; with no name, the only machine's or the list
  grovy.onOpenMachine((...a) => {   // a name (null: this computer), or none
    const ms = grovy.machines();
    const m = a.length ? ms.find(x => x.name === a[0]) : ms.length === 1 ? ms[0] : null;
    return m ? machineSheet(m) : list();
  });

  // only where there is a machine besides this one
  grovy.menu("Machines", list, {where: "home", section: "grovy", sub: "Idle timeout, default model, versions",
                                when: () => grovy.machines().some(m => !m.local)});
  grovy.css(`
.mch-rows { margin:10px 0; }
.mch-kv { display:flex; justify-content:space-between; gap:12px; padding:5px 0; border-top:1px solid var(--line); font-size:14px; }
.mch-ro { opacity:.55; }
.mch-field { margin:12px 0; }
.mch-field .field { margin-top:6px; }
.mch-set .sub { font-size:13px; color:var(--mut); }
.mch-kv span:last-child { color:var(--mut); overflow-wrap:anywhere; text-align:right; }`);
}, {about: "List the machines behind this page: version, plugins, and a warning when one needs updating"});
