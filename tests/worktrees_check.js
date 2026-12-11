// Run by tests/test_worktrees.py (TestPage): the session list's grouping (orderSessions in index.html, with the Worktrees
// extension's sessionGroup) and the extension's New session step, in plain node with a fake window.grovy: no browser.
// Prints one line per check, "PASS ..." or "FAIL ...", and exits 1 if any failed.
const fs = require("fs"), path = require("path");
const root = path.join(__dirname, "..");
const R = [];
const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));

// ---- the real orderSessions / groupOf from index.html
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const from = html.indexOf("function groupOf(");
const to = html.indexOf("function sessCard(");
if (from < 0 || to < 0) { console.log("FAIL could not find groupOf/orderSessions in index.html"); process.exit(1); }
const ext = {groups: []}, FAILED = Symbol("failed");
let pins = new Set();
const runExt = (what, fn, ...a) => { try { return fn(...a); } catch (e) { return FAILED; } };
const pinnedSessions = () => pins;
const order = new Function("ext", "runExt", "FAILED", "pinnedSessions", html.slice(from, to) + "; return orderSessions;")(ext, runExt, FAILED, pinnedSessions);

// ---- the real machineHas: null (try the route) unless that graft's plugin list is known
const mh = html.match(/const machineHas = [\s\S]*?\};/);
if (!mh) { console.log("FAIL could not find machineHas in index.html"); process.exit(1); }
const realHas = list => new Function("machineList", mh[0] + "; return machineHas;")(list);
ok("machineHas: a graft whose plugins are still loading is unknown, not lacking",
  realHas([{name: "pc", api: 1, plugins: null}])("pc", "worktrees") === null);
ok("machineHas: a known list answers", realHas([{name: "pc", api: 1, plugins: ["git"]}])("pc", "worktrees") === false
  && realHas([{name: "pc", api: 1, plugins: ["worktrees"]}])("pc", "worktrees") === true);

// ---- the real extension, against a fake grovy that records what it registers
const reg = {groups: [], steps: [], on: {}}, fakeApi = {};
const h = (tag, attrs, ...kids) => ({tag, attrs: attrs || {}, kids: kids.flat()});
const calls = [];
const has = {pc: true};   // grovy.machineHas
const grovy = {h, machineHas: m => m == null ? null : (m in has ? has[m] : null),
  api: async (p, body, o) => { calls.push(p + (o && o.machine ? "@" + o.machine : "")); if (!(p in fakeApi)) throw new Error("no route " + p); return fakeApi[p]; },
  on: (n, fn) => { reg.on[n] = fn; }, sessionGroup: fn => reg.groups.push(fn), newSessionStep: fn => reg.steps.push(fn),
  picker: o => ({picker: o}), sheet: (...n) => { grovy.sheeted = n; }, closeSheet() {}, say: m => { grovy.said = m; }};
let setup;
global.grovy = {extension: (name, fn) => { setup = fn; }};
new Function(fs.readFileSync(path.join(root, "extensions", "worktrees.js"), "utf8"))();
setup(grovy);
ext.groups.push(...reg.groups);

const S = (name, cwd, repo, extra = {}) => ({name, cwd, repo, state: "idle", ...extra});
const main = {root: "/r/app", wt: false, name: null}, wt = n => ({root: "/r/app", wt: true, name: n});
const other = {root: "/r/other", wt: false, name: null};

// sessions of one repository come together, in list order, the rest indented under the first
let got = order([S("a", "/r/app", main), S("z", "/x", null), S("b", "/w/BCK-1", wt("BCK-1")), S("c", "/r/other", other), S("d", "/w/BCK-2", wt("BCK-2"))]);
ok("clustered", got.map(([s]) => s.name).join() === "a,b,d,z,c", got.map(([s]) => s.name).join());
ok("first at top level, rest nested", got.map(([, n]) => n).join() === "false,true,true,false,false", got.map(([, n]) => n).join());
const tag = n => got.find(([s]) => s.name === n)[2];
ok("worktree tagged with its folder name", tag("b").tag === "BCK-1" && tag("b").name === "app", JSON.stringify(tag("b")));
ok("main checkout tagged main when it has company", tag("a").tag === "main", JSON.stringify(tag("a")));
ok("a lone session is left alone", tag("c").tag === "" && tag("c").name === "", JSON.stringify(tag("c")));
ok("no repo: no group", tag("z") === undefined);

// a pin raises the whole block; the same folder on two machines is not one project
pins = new Set(["c"]);
got = order([S("a", "/r/app", main), S("b", "/w/x", wt("x")), S("c", "/r/other", other)]);
ok("pinned block first", got.map(([s]) => s.name).join() === "c,a,b", got.map(([s]) => s.name).join());
pins = new Set();
got = order([S("a", "/r/app", main), S("p:a", "/r/app", main, {machine: "p"})]);
ok("machines kept apart", got.every(([, n]) => !n), JSON.stringify(got.map(([, n]) => n)));

// an issue session (its worktree is one too) joins its repository's block; without the extension the old nesting stays
const issue = S("issue-x", "/r/app/.claude/worktrees/issue-x", wt("issue-x"), {issue: {root: "/r/app", branch: "issue-x", base: "main"}});
got = order([S("a", "/r/app", main), S("m", "/m", null), issue]);
ok("issue in the block", got.map(([s]) => s.name).join() === "a,issue-x,m", got.map(([s]) => s.name).join());
ext.groups.length = 0;
got = order([S("a", "/r/app", main), S("b", "/w/x", wt("x")), issue]);
ok("without the extension: as before", got.map(([s]) => s.name).join() === "a,issue-x,b" && got[2][2] === undefined, JSON.stringify(got.map(([s, n]) => [s.name, n])));
ext.groups.push(...reg.groups);
ext.groups.unshift(() => { throw new Error("boom"); });
ok("a failing hook is skipped", order([S("a", "/r/app", main)]).length === 1);
ext.groups.shift();

// ---- the New session step
(async () => {
  const step = reg.steps[0];
  const info = {repo: "/r/app", default: "main", branches: ["main", "feat"], location: "/w/app/{name}", main: {branch: "main", dirty: 0},
    worktrees: [{path: "/w/app/feat", name: "feat", branch: "feat", dirty: 2, mtime: 1, missing: false},
                {path: "/w/app/gone", name: "gone", branch: "gone", dirty: null, mtime: 1, missing: true}]};
  fakeApi["/api/x/worktrees/list?path=%2Fr%2Fapp"] = info;
  fakeApi["/api/sessions"] = {sessions: [S("s1", "/w/app/feat/src", wt("feat")), S("s2", "/w/app/old", wt("old"), {state: "exited"})]};
  // a peer's repository: the step is shown, every call carries the machine, session names carry it too
  fakeApi["/api/sessions"] = {sessions: [S("s1", "/w/app/feat/src", wt("feat")), S("pc:s9", "/w/app/feat/src", wt("feat"), {machine: "pc"})]};
  calls.length = 0;
  const pcPicked = [];
  const pcNodes = await step({path: "/r/app"}, {machine: "pc", done: p => pcPicked.push(p), back() {}});
  const pcPk = pcNodes.find(n => n && n.picker).picker;
  ok("peer: the step renders and the list call carries the machine", calls.includes("/api/x/worktrees/list?path=%2Fr%2Fapp@pc"), calls.join());
  ok("peer: only that machine's sessions count as running there", pcPk.sub(pcPk.items[1]).includes("session pc:s9") && !pcPk.sub(pcPk.items[1]).includes("s1,"), pcPk.sub(pcPk.items[1]));
  fakeApi["/api/x/worktrees/remove"] = {risks: {}, seen: "x", sessions: ["s9"], branch: "feat", default: "main"};
  grovy.sheeted = null; calls.length = 0;
  const offered = reg.on.remove([S("pc:q", "/w/app/feat", wt("feat"), {machine: "pc"})]);   // offered, check goes to pc
  await new Promise(r => setTimeout(r, 20));
  ok("peer: removing its session offers the worktree through that machine", calls.join() === "/api/x/worktrees/remove@pc" && JSON.stringify(grovy.sheeted).includes("session pc:s9 is running here"), calls.join() + JSON.stringify(grovy.sheeted));
  fakeApi["/api/sessions/pc%3As9/kill"] = {};
  const rm = (node, label) => { if (!node || typeof node !== "object") return null;
    if (node.onclick && node.kids.includes(label)) return node.onclick;   // set as a property, not an attribute
    for (const k of node.kids || []) { const r = rm(k, label); if (r) return r; } return null; };
  calls.length = 0;
  await rm({kids: grovy.sheeted}, "Remove")();
  await offered;
  ok("peer: the session is stopped by its prefixed name, the removal goes to the machine", calls.join() === "/api/x/worktrees/remove@pc,/api/sessions/pc%3As9/kill,/api/x/worktrees/remove@pc", calls.join());
  has.pc = false; grovy.sheeted = null; calls.length = 0;
  ok("peer without the plugin: no step, no offer", await step({path: "/r/app"}, {machine: "pc"}) === null && !calls.length);
  await reg.on.remove([S("pc:q", "/w/app/feat", wt("feat"), {machine: "pc"})]);
  ok("peer without the plugin: no removal offer", !grovy.sheeted && !calls.length, calls.join());
  has.pc = true;
  fakeApi["/api/sessions"] = {sessions: [S("s1", "/w/app/feat/src", wt("feat")), S("s2", "/w/app/old", wt("old"), {state: "exited"})]};
  const picked = [];
  const nodes = await step({path: "/r/app"}, {machine: null, done: p => picked.push(p), back() {}});
  const pk = nodes.find(n => n && n.picker).picker;
  ok("main checkout and live worktrees listed, a missing one not", pk.items.map(i => i.title).join() === "app,feat", pk.items.map(i => i.title).join());
  ok("running session shown", pk.sub(pk.items[1]).includes("session s1") && pk.sub(pk.items[1]).includes("2 uncommitted"), pk.sub(pk.items[1]));
  pk.onPick(pk.items[0]);
  ok("a free place starts at once", picked.join() === "/r/app", picked.join());
  pk.onPick(pk.items[1]);
  ok("a place with a session asks (open / start another)", picked.length === 1 && JSON.stringify(grovy.sheeted).includes("Start another here")
    && JSON.stringify(grovy.sheeted).includes("Open s1"));
  // removing a worktree's session offers to delete the worktree (not for an issue's or a main checkout's)
  fakeApi["/api/x/worktrees/remove"] = {risks: {uncommitted: 2}, seen: "x", sessions: [], branch: "feat", default: "main"};
  const wts = (n, extra) => S(n, "/w/app/feat/pkg/web", wt("feat"), {...extra});
  grovy.sheeted = null; calls.length = 0;
  await reg.on.remove([wts("i", {issue: {root: "/r/app"}}), S("m", "/r/app", main, {start_cwd: "/r/app"})]);
  ok("no offer for issue or main sessions", !grovy.sheeted && !calls.length, calls.join());
  const press = (node, label) => { if (!node || typeof node !== "object") return null;
    if (node.attrs && node.attrs.onclick && node.kids.includes(label)) return node.attrs.onclick;
    for (const k of node.kids || []) { const r = press(k, label); if (r) return r; } return null; };
  const cancel = () => press({kids: grovy.sheeted || []}, "Cancel");
  const pending = reg.on.remove([wts("a"), wts("b"), wts("c", {repo: wt("other"), cwd: "/w/app/other"})]);
  await new Promise(r => setTimeout(r, 20));
  ok("offer for a subfolder session, once per worktree", calls.length === 1 && JSON.stringify(grovy.sheeted).includes("Remove feat?")
    && JSON.stringify(grovy.sheeted).includes("2 uncommitted files are deleted for good"), calls.join());
  cancel()();   // the next worktree is offered only after this one is answered
  await new Promise(r => setTimeout(r, 20));
  ok("then the next worktree", calls.length === 2 && JSON.stringify(grovy.sheeted).includes("Remove other?"), calls.join());
  cancel()();
  await pending;
  ok("index.html tells extensions", html.includes('emit("remove"'));
  delete fakeApi["/api/x/worktrees/list?path=%2Fr%2Fapp"];
  ok("not a repository: no step", await step({path: "/r/app"}, {machine: null}) === null);
  console.log(R.join("\n"));
  process.exit(R.some(l => l.startsWith("FAIL")) ? 1 : 0);
})();
