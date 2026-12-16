// Run by tests/test_unread.py: extensions/unread.js in plain node with a fake window.grovy and document.
// Marks only the unread, counts the others in the chip, reads the open session only in a visible page, redraws on change.
const fs = require("fs"), path = require("path");
const R = [];
const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));
const mk = (tag, attrs = {}, ...kids) => ({tag, attrs, kids: kids.flat(Infinity), setAttribute() {}, set hidden(v) { this.attrs.hidden = v; }, get hidden() { return !!this.attrs.hidden; }});
// ---- the real marksOf from index.html (the grovy.sessionMark hook): a mark's class can't smuggle anything in
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const m0 = html.indexOf("function marksOf("), m1 = html.indexOf("function sessCard(");
if (m0 < 0 || m1 < 0) { console.log("FAIL could not find marksOf in index.html"); process.exit(1); }
const FAILED = Symbol("failed");
const marksOf = (marks) => new Function("ext", "runExt", "FAILED", "h", html.slice(m0, m1) + "; return marksOf;")(
  {marks}, (w, fn, ...a) => { try { return fn(...a); } catch (e) { return FAILED; } }, FAILED, mk);
{
  const out = marksOf([() => ({text: "x", title: "t", class: "unread"}), () => ({text: "y", class: 'a" onclick="x'}), () => null,
    () => { throw new Error("boom"); }, () => "str"])({name: "a"});
  ok("marksOf: one span per mark, a bad one or a throwing one is skipped", out.length === 2, out.length);
  ok("marksOf: the class and title are used", out[0].attrs.class === "xmark unread" && out[0].attrs.title === "t", JSON.stringify(out[0].attrs));
  ok("marksOf: an unsafe class is dropped", out[1].attrs.class === "xmark", JSON.stringify(out[1].attrs));
}
let list = {}, open = null, calls = [], redraws = 0, mark = null, handlers = {}, chip = null, failSeen = false;
const header = {append: n => { chip = n; }};
global.document = {visibilityState: "visible", addEventListener(ev, fn) { handlers[ev] = fn; }};
global.location = {hash: ""};
const grovy = {h: mk, css() {}, slot: () => header, sessionMark: fn => { mark = fn; }, redraw: () => { redraws++; },
  on: (n, fn) => { handlers[n] = fn; }, get session() { return open; },
  api: async (p, body) => { calls.push([p, body]); if (failSeen && p.endsWith("seen")) throw new Error("no"); return p.endsWith("list") ? {unread: list} : {ok: true}; }};
let setup;
global.grovy = {extension: (name, fn) => { setup = fn; }};
new Function(fs.readFileSync(path.join(__dirname, "..", "extensions", "unread.js"), "utf8"))();
setup(grovy);
const realTimeout = setTimeout;
global.setTimeout = (fn, ms) => realTimeout(fn, ms / 20);   // the extension's 250 ms / 2 s become 12 ms / 100 ms
const wait = () => new Promise(r => realTimeout(r, 250));
(async () => {
  await wait();
  ok("nothing unread: no mark, chip hidden", mark({name: "a"}) === null && chip.hidden);
  list = {a: 10, "pc:b": 5};
  handlers.sessions([]); await wait();
  ok("the unread session is marked, others not", mark({name: "a"}).class === "unread" && mark({name: "c"}) === null);
  ok("a machine's session is marked by its hub name", !!mark({name: "pc:b"}));
  ok("the chip counts them and is shown", !chip.hidden && chip.kids[1].textContent === "2", JSON.stringify(chip));
  ok("the list was redrawn", redraws === 1, redraws);
  chip.onclick();
  ok("the chip opens the oldest", location.hash === "#/s/pc:b", location.hash);
  calls = [];
  open = "a"; document.visibilityState = "hidden";
  handlers.route("a"); await wait();
  ok("a hidden page doesn't read it", !calls.some(c => c[0].endsWith("seen")), JSON.stringify(calls));
  ok("the chip counts the others only", chip.kids[1].textContent === "1");
  document.visibilityState = "visible"; calls = [];
  handlers.visibilitychange(); await wait();
  const seen = calls.find(c => c[0].endsWith("seen"));
  ok("a visible page reads the open one, up to what it saw", seen && seen[1].name === "a" && seen[1].upto === 10, JSON.stringify(calls));
  calls = []; list = {};
  for (let i = 0; i < 20; i++) handlers.update({}); await wait();
  ok("a burst of updates is one look, not twenty", calls.filter(c => c[0].endsWith("list")).length <= 2, JSON.stringify(calls.length));
  list = {a: 10, "pc:b": 5};
  calls = [];
  handlers.route("a"); await wait();
  ok("a mark that stays is reported once, not in a loop", !calls.some(c => c[0].endsWith("seen")), JSON.stringify(calls));
  list = {a: 20, "pc:b": 5}; failSeen = true; calls = [];
  handlers.route("a"); await wait();
  ok("a read that failed was tried once, not in a loop", calls.filter(c => c[0].endsWith("seen")).length === 1, JSON.stringify(calls));
  failSeen = false; calls = [];
  handlers.route("a"); await wait();
  ok("a read that failed is tried again at the next look", calls.some(c => c[0].endsWith("seen") && c[1].upto === 20), JSON.stringify(calls));
  calls = [];
  handlers.remove([{name: "pc:b"}, {name: "never-marked"}]); await wait();
  const gone = calls.filter(c => c[0].endsWith("seen"));
  ok("a session removed from the list is read at once, one with no mark isn't", gone.length === 1 && gone[0][1].name === "pc:b" && gone[0][1].upto === 5, JSON.stringify(calls));
})().then(() => { console.log(R.join("\n")); process.exit(R.some(r => r.startsWith("FAIL")) ? 1 : 0); });
