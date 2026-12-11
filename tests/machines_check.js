// Run by tests/test_peers.py (TestMachinesPage): extensions/machines.js in plain node with a fake window.grovy and a fake DOM.
// The entry only shows where there is another machine; a graft on another release gets a clear warning; the sheet
// draws the sections other code registered with grovy.machineSettings. Prints "PASS ..." / "FAIL ...".
const fs = require("fs"), path = require("path");
const R = [];
const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));
const mk = (tag, attrs = {}, ...kids) => ({tag, attrs, kids: kids.flat(Infinity).filter(k => k != null && k !== false),
  classList: {remove() {}, add() {}}, replaceChildren(...k) { this.kids = k.flat(Infinity).filter(x => x != null && x !== false); }});
const text = n => typeof n === "string" ? n : (n.kids || []).map(text).join(" ");
let machines = [], sheets = [], menu = null, sections = [], opener = null, calls = [], cfg = {settings: [], readonly: []}, cfgErr = null;
const grovy = {h: mk, css() {}, machines: () => machines, machineSettings: () => sections, onOpenMachine: fn => { opener = fn; },
  menu: (label, run, o) => { menu = {label, run, o}; }, sheet: (...k) => sheets.push(k),
  api: async (p, body, opts) => {
    if (p === "/api/info") return {version: "v2.0.0", plugins: [{name: "git", builtin: true}], plugins_failed: ["bad"]};
    if (p === "/api/config") { calls.push([p, body, opts]); if (cfgErr) throw cfgErr; return cfg; }
    return {};
  }};
const tick = () => new Promise(r => setTimeout(r, 0));
const find = (n, f) => { if (f(n)) return n; for (const k of n.kids || []) { if (typeof k === "object") { const r = find(k, f); if (r) return r; } } return null; };
let setup;
global.grovy = {extension: (name, fn) => { setup = fn; }};
new Function(fs.readFileSync(path.join(__dirname, "..", "extensions", "machines.js"), "utf8"))();
setup(grovy);
(async () => {
  machines = [{name: null, state: "online", local: true}];
  ok("hidden with no other machine", !menu.o.when());
  machines = [{name: "pc", state: "online", local: false, version: "v1.0.0", api: 1, plugins: ["git"], skew: true}];
  ok("shown with a graft", menu.o.when());
  machines.unshift({name: null, state: "online", local: true});
  menu.run();
  const list = text(mk("div", {}, sheets[0]));
  ok("the list names this computer and the graft", /This computer/.test(list) && /pc/.test(list), list);
  ok("the list flags the other version", /other version/.test(list), list);
  const infos = [];
  sections = [(m, i) => { infos.push(i); return m.local ? null : mk("div", {}, "section for " + m.name); }];
  const btn = sheets[0].slice(1)[1];   // the graft's row
  await btn.attrs.onclick();
  const sheet = text(mk("div", {}, sheets[1]));
  ok("the sheet is titled Machines → NAME", /Machines → pc/.test(sheet), sheet);
  ok("it warns with both versions and the fix", /pc runs grovy v1\.0\.0, this trunk runs v2\.0\.0/.test(sheet) && /grovy update/.test(sheet), sheet);
  ok("it lists the plugins", /git/.test(sheet), sheet);
  ok("a registered section is drawn", /section for pc/.test(sheet), sheet);
  ok("a graft's section never gets this trunk's /api/info as its own", infos.length === 1 && infos[0] === null, JSON.stringify(infos));
  machines[1] = {name: "old", state: "online", local: false, version: null, api: 0, plugins: null, skew: true};
  menu.run();
  await sheets[2].slice(1)[1].attrs.onclick();
  ok("an older graft says so", /older grovy/.test(text(mk("div", {}, sheets[3]))), text(mk("div", {}, sheets[3])));
  // ---- the settings document of a machine, drawn generically
  cfg = {settings: [
    {key: "idle.on", type: "bool", value: true, default: false, label: "Stop idle sessions", help: "after a while"},
    {key: "idle.minutes", type: "int", value: 30, default: 30, label: "Idle for (minutes)", min: 1, max: 1440},
    {key: "model.default", type: "choice", value: "opus-x", default: "", label: "Default model", free: true,
     choices: [{value: "", label: "Claude Code's default"}, {value: "claude-haiku-5-5", label: "Haiku 5.5"}]},
    {key: "future", type: "matrix", value: 1, label: "From a newer grovy"}],
    readonly: [{key: "terminal", label: "Terminal access", value: true}, {key: "notify", label: "Notification command", value: false}]};
  machines = [{name: null, state: "online", local: true}, {name: "pc", state: "online", local: false, version: "v2.0.0", api: 1, plugins: [], skew: false}];
  calls = [];
  const draw = async m => { sheets.length = 0; await opener(m); await tick(); return sheets[0]; };
  let sh = await draw("pc");
  let t = text(mk("div", {}, sh));
  ok("it reads that machine's config", calls[0][0] === "/api/config" && calls[0][1] === undefined && calls[0][2].machine === "pc", JSON.stringify(calls));
  ok("settings are labelled with the machine", /Settings on pc/.test(t), t);
  ok("a bool, an int and a choice are drawn", /Stop idle sessions/.test(t) && /Idle for/.test(t) && /Default model/.test(t), t);
  ok("an unknown type is left out", !/newer grovy/.test(t), t);
  const box = find(mk("div", {}, sh), n => n.attrs && n.attrs.type === "checkbox");
  const num = find(mk("div", {}, sh), n => n.attrs && n.attrs.type === "number");
  const sel = find(mk("div", {}, sh), n => n.tag === "select");
  ok("the number field carries the bounds", num.attrs.min === 1 && num.attrs.max === 1440, JSON.stringify(num.attrs));
  ok("a value not among the choices is still offered", sel.kids.some(o => o.attrs.value === "opus-x") && sel.kids.length === 3);
  ok("read-only items are greyed, as yes/no, with the way to change them", /Terminal access\s+yes/.test(t) && /Notification command\s+no/.test(t)
    && /grovy setup/.test(t) && find(mk("div", {}, sh), n => /mch-ro/.test((n.attrs || {}).class || "")), t);
  calls = [];
  num.value = "45"; await num.onchange(); await tick();
  ok("saving sends {key, value} to that machine", calls[0][0] === "/api/config" && JSON.stringify(calls[0][1]) === '{"key":"idle.minutes","value":45}' && calls[0][2].machine === "pc", JSON.stringify(calls));
  box.checked = false; await box.onchange(); await tick();
  ok("a toggle saves a boolean", JSON.stringify(calls[1][1]) === '{"key":"idle.on","value":false}', JSON.stringify(calls));
  const bad = new Error("pc: minutes must be a whole number from 1 to 1440");
  cfgErr = bad;
  const num2 = find(mk("div", {}, sh), n => n.attrs && n.attrs.type === "number");   // drawn again after each save
  num2.value = "0"; await num2.onchange(); await tick();
  const errNode = find(mk("div", {}, sh), n => /Not saved/.test(n.textContent || ""));
  ok("a refusal is shown under the field", errNode && /whole number/.test(errNode.textContent), String(errNode && errNode.textContent));
  cfgErr = null;
  calls = [];
  sh = await draw(null);   // this computer: no machine option
  ok("this computer's own settings are asked without a machine", calls[0][2] === undefined, JSON.stringify(calls));
  cfgErr = Object.assign(new Error("pc: not found"), {status: 404});
  sh = await draw("pc");
  ok("an older graft says it can't be configured from here", /too old to be configured from here/.test(text(mk("div", {}, sh))), text(mk("div", {}, sh)));
  cfgErr = new Error("pc is offline");
  sh = await draw("pc");
  ok("another failure shows its message", /pc is offline/.test(text(mk("div", {}, sh))));
  cfgErr = null;
  machines = [{name: "pc", state: "online", local: false, version: "v2.0.0", api: 1, plugins: [], skew: false}];
  sheets.length = 0; await opener(); await tick();
  ok("with one machine and no name, its sheet opens", /Machines → pc/.test(text(mk("div", {}, sheets[0]))));
  machines.push({name: "pd", state: "online", local: false, version: "v2.0.0", api: 1, plugins: [], skew: false});
  sheets.length = 0; await opener(); await tick();
  ok("with several, the list opens", /^\s*Machines\s+/.test(text(mk("div", {}, sheets[0]))) && !/Machines → /.test(text(mk("div", {}, sheets[0]))));
  console.log(R.join("\n"));
  process.exit(R.some(l => l.startsWith("FAIL")) ? 1 : 0);
})();
