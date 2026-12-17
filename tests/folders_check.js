// Run by tests/test_frontend.py: folderGroups (index.html), the "group sessions by folder" list, in plain node.
const fs = require("fs"), path = require("path");
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const a = html.indexOf("function folderGroups("), b = html.indexOf("// what a card says");
if (a < 0 || b < 0) { console.log("FAIL could not find folderGroups"); process.exit(1); }
const base = p => (p || "?").split("/").filter(Boolean).pop() || p;
const c = html.indexOf("function cardWhere("), d = html.indexOf("function folderHeader(");
const {folderGroups: groups, cardWhere, endedNames} = new Function("base", html.slice(a, b) + html.slice(c, d) + "; return {folderGroups, cardWhere, endedNames};")(base);
let bad = 0;
const ok = (n, c) => { console.log((c ? "PASS " : "FAIL ") + n); if (!c) bad = 1; };
const S = (name, cwd, extra = {}) => ({name, cwd, ...extra});
// orderBlocks' blocks: pinned block first (b), then a with its issue session, then c, then a second session of
// folder /x/a, then the same folder on another machine
const g = groups([[[S("b1", "/x/b"), false]], [[S("a1", "/x/a"), false], [S("a1w", "/x/a/wt", {issue: {root: "/x/a"}}), true]],
  [[S("c1", "/x/c"), false]], [[S("a2", "/x/a"), false]], [[S("m1", "/x/a", {machine: "pc"}), false]]]);
ok("one group per folder, in first-seen order", g.map(x => x.label).join() === "b,a,c,pc: a");
ok("a folder's blocks are gathered, children stay under their head", g[1].entries.map(e => e[0].name).join() === "a1,a1w,a2");
const w = groups([[[S("wt", "/x/r/wt", {repo: {root: "/x/r", wt: true}}), false], [S("main", "/x/r", {repo: {root: "/x/r"}}), true]]]);
ok("a repo's worktree and main sessions share one group, by repo root", w.length === 1 && w[0].dir === "/x/r");
ok("the same folder on another machine is its own group", g[3].entries.length === 1);
// an issue session whose root project has no session of its own comes last, alone: it belongs to its root's folder,
// not to the group before it
const o = groups([[[S("a1", "/x/a"), false]], [[S("c1", "/x/c"), false]], [[S("zi", "/x/z-wt", {issue: {root: "/x/z"}}), true]]]);
ok("a lone issue session gets its root's group, not the previous one's", o.map(x => x.label + ":" + x.entries.map(e => e[0].name)).join() === "a:a1,c:c1,z:zi");
const j = x => x.join("");
ok("card: folder not repeated under its header", j(cardWhere(S("a", "/x/a"), null, "/x/a")) === "");
ok("card: a different folder still shows", j(cardWhere(S("a", "/x/a/w"), null, "/x/a")) === "w · ");
ok("card: the tag shows, the repo name doesn't", j(cardWhere(S("a", "/x/a"), {name: "a", tag: "main"}, "/x/a")) === "⎇ main · ");
ok("card: a custom extension's name stays", j(cardWhere(S("a", "/x/a"), {name: "Client A", tag: "prod"}, "/x/a")) === "Client A ⎇ prod · ");
ok("card: ungrouped list is as before", j(cardWhere(S("a", "/x/a"), null, null)) === "a · ");
const E = (n, cwd, state) => [[S(n, cwd, {state}), false]];
const gs = groups([E("a1", "/x/a", "exited"), E("a2", "/x/a", "idle"), E("b1", "/x/b", "exited")]);
ok("remove-all skips folded folders", endedNames(gs, new Set()).join() === "a1,b1" && endedNames(gs, new Set([gs[1].key])).join() === "a1");
process.exit(bad);
