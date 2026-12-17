// Run by tests/test_frontend.py: folderGroups (index.html), the "group sessions by folder" list, in plain node.
const fs = require("fs"), path = require("path");
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const a = html.indexOf("function folderGroups("), b = html.indexOf("function folderHeader(");
if (a < 0 || b < 0) { console.log("FAIL could not find folderGroups"); process.exit(1); }
const base = p => (p || "?").split("/").filter(Boolean).pop() || p;
const groups = new Function("base", html.slice(a, b) + "; return folderGroups;")(base);
let bad = 0;
const ok = (n, c) => { console.log((c ? "PASS " : "FAIL ") + n); if (!c) bad = 1; };
const S = (name, cwd, extra = {}) => ({name, cwd, ...extra});
// pinned block first (b), then a, then a second session of folder /x/a, then c
const g = groups([[S("b1", "/x/b"), false], [S("a1", "/x/a"), false], [S("a1w", "/x/a/wt", {issue: {root: "/x/a"}}), true],
  [S("c1", "/x/c"), false], [S("a2", "/x/a"), false], [S("m1", "/x/a", {machine: "pc"}), false]]);
ok("one group per folder, in first-seen order", g.map(x => x.label).join() === "b,a,c,pc: a");
ok("a folder's blocks are gathered, children stay under their head", g[1].entries.map(e => e[0].name).join() === "a1,a1w,a2");
const w = groups([[S("wt", "/x/r/wt", {repo: {root: "/x/r", wt: true}}), false], [S("main", "/x/r", {repo: {root: "/x/r"}}), true]]);
ok("a repo's worktree and main sessions share one group, by repo root", w.length === 1 && w[0].dir === "/x/r");
ok("the same folder on another machine is its own group", g[3].entries.length === 1);
process.exit(bad);
