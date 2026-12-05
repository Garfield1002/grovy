// Run by tests/test_peers.py (TestMachinesPage): extensions/machines.js in plain node with a fake window.grovy and a fake DOM.
// The entry only shows where there is another machine; a graft on another release gets a clear warning; the sheet
// draws the sections other code registered with grovy.machineSettings. Prints "PASS ..." / "FAIL ...".
const fs = require("fs"), path = require("path");
const R = [];
const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));
const mk = (tag, attrs = {}, ...kids) => ({tag, attrs, kids: kids.flat(Infinity).filter(k => k != null && k !== false)});
const text = n => typeof n === "string" ? n : (n.kids || []).map(text).join(" ");
let machines = [], sheets = [], menu = null, sections = [];
const grovy = {h: mk, css() {}, machines: () => machines, machineSettings: () => sections,
  menu: (label, run, o) => { menu = {label, run, o}; }, sheet: (...k) => sheets.push(k),
  api: async p => p === "/api/info" ? {version: "v2.0.0", plugins: [{name: "git", builtin: true}], plugins_failed: ["bad"]} : {}};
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
  console.log(R.join("\n"));
  process.exit(R.some(l => l.startsWith("FAIL")) ? 1 : 0);
})();
