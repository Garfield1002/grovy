// Run by tests/test_rewind.py (TestPage): extensions/rewind.js, in plain node with a fake window.grovy and a fake DOM.
// A session of another machine or behind a gateway is "MACHINE:NAME": the request names it, the runner answers with
// its own local name, and the page opens and drafts into MACHINE:NAME. Prints "PASS ..." or "FAIL ...", exits 1 on a failure.
const fs = require("fs"), path = require("path");
const R = [];
const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));

const node = (tag, attrs = {}, ...kids) => ({tag, attrs, kids: kids.flat(), classes: new Set(String(attrs.class || "").split(" ")),
  classList: {contains(c) { return this.owner.classes.has(c); }}, append(...k) { this.kids.push(...k); },
  setAttribute() {}, querySelector(sel) { return sel === ".st" ? this.stamp || null : null; }});
const mk = (...a) => { const n = node(...a); n.classList.owner = n; return n; };
global.document = {createElementNS: () => ({setAttribute() {}, append() {}})};
global.location = {hash: ""};
const reg = {on: {}, menu: null}, posted = [], drafted = [];
let reply = {name: "t1-rw", text: "whole message"};
const grovy = {session: "laptop:t1", h: mk, css() {}, tip: n => n, on: (n, fn) => { reg.on[n] = fn; },
  contextMenu: (n, fn, o) => { n.menu = {fn, o}; }, ask: async () => true, say: m => { grovy.said = m; },
  api: async (p, body) => { posted.push([p, body]); return reply; }, draft: t => drafted.push(t)};
let setup;
global.grovy = {extension: (name, fn) => { setup = fn; }};
new Function(fs.readFileSync(path.join(__dirname, "..", "extensions", "rewind.js"), "utf8"))();
setup(grovy);

const message = () => { const m = mk("div", {class: "u"}); m.stamp = mk("span", {class: "st in"}); return m; };
const ev = {type: "UserPromptSubmit", ts: 1767261900, data: {prompt: "second"}};
(async () => {
  // the button is offered on a machine's session too (it used to be hidden for any name with a colon)
  const m = message();
  reg.on.render(m, ev);
  ok("icon on a MACHINE:NAME session", m.stamp.kids.length === 1);
  ok("right-click item appends to the message's own", m.menu && m.menu.o.append === true && m.menu.fn()[0].label === "Rewind to here");
  await m.menu.fn()[0].run();
  ok("the request names the whole session, as the page knows it", posted[0][0] === "/api/x/rewind/fork" && posted[0][1].session === "laptop:t1", JSON.stringify(posted));
  ok("it opens the runner's new session under the same machine", location.hash === "#/s/" + encodeURIComponent("laptop:t1-rw"), location.hash);
  reg.on.route("laptop:t1");   // another session: nothing is drafted
  ok("nothing drafted in another session", drafted.length === 0);
  reg.on.route("laptop:t1-rw");
  ok("the message is handed back there, whole", drafted.join() === "whole message", drafted.join());
  reg.on.route("laptop:t1-rw");
  ok("and only once", drafted.length === 1);

  // a session of this machine: the name is the runner's own, as before
  grovy.session = "t2"; reply = {name: "t2-rw"}; location.hash = "";
  const m2 = message();
  reg.on.render(m2, ev);
  await m2.menu.fn()[0].run();
  ok("a local session keeps plain names", location.hash === "#/s/t2-rw", location.hash);
  reg.on.route("t2-rw");
  ok("and the clipped prompt is used when no text comes back", drafted.at(-1) === "second", drafted.join());

  // two taps while the request is on its way start one session, not two
  let release; const slow = new Promise(r => { release = r; });
  posted.length = 0; grovy.session = "t2"; location.hash = "#/s/t2"; reply = {name: "t2-rw"};
  grovy.api = async (p, body) => { posted.push([p, body]); await slow; return reply; };
  const m4 = message();
  reg.on.render(m4, ev);
  const twice = [m4.menu.fn()[0].run(), m4.menu.fn()[0].run()];
  release();
  await Promise.all(twice);
  ok("two taps make one request", posted.length === 1, JSON.stringify(posted));

  // an answer that names no session (a machine's, not ours to trust) says so and does not move the page
  reply = {}; location.hash = "#/s/t2"; grovy.said = "";
  grovy.api = async (p, body) => { posted.push([p, body]); return reply; };
  await m4.menu.fn()[0].run();
  ok("an answer without a name stays put and says so", location.hash === "#/s/t2" && /unexpected/.test(grovy.said), location.hash + " " + grovy.said);
  reply = {name: "t2-rw2"};
  await m4.menu.fn()[0].run();
  ok("and the next tap works again", location.hash === "#/s/t2-rw2", location.hash);

  // a failure says so and does not move the page
  grovy.session = "laptop:t1"; location.hash = "#/s/laptop:t1";
  grovy.api = async () => { throw new Error("not found"); };
  const m3 = message();
  reg.on.render(m3, ev);
  await m3.menu.fn()[0].run();
  ok("a failed rewind stays put and says why", location.hash === "#/s/laptop:t1" && /not found/.test(grovy.said || ""), location.hash + " " + grovy.said);
  console.log(R.join("\n"));
  process.exit(R.some(l => l.startsWith("FAIL")) ? 1 : 0);
})();
