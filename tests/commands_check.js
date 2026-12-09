// The page layer of commands (index.html "commands"): menu items as bindings to grovyd's commands, the palette's
// generated forms (domain picker, destructive confirm, errors, results), grovy.define / grovy.interactive / grovy.key
// with a command's name, and pins (grovyd's, migrated once from this browser's localStorage). Run by
// tests/test_frontend.py TestCommandsBrowser: added at the end of a copy of index.html (so this stub replaces fetch and
// EventSource before start-up uses them) and screenshot in headless Firefox. Every await below is on promises that
// settle in microtasks (the stubbed fetch answers at once), so all of it runs before the screenshot. The top-left pixel
// says the verdict: green when every check passed, red with the failures listed otherwise.
const posts = [], queries = [], gets = [];   // [path, body] of every POST; its query string; every GET path+query
const CMDS = {
  "session.list": {name: "session.list", doc: "This machine's sessions.", args: {type: "object", properties: {}},
                   read: true, destructive: false, columns: ["name", "state", "cwd"]},
  "session.get": {name: "session.get", doc: "One session.", destructive: false,
                  args: {type: "object", required: ["session"], properties: {session: {$ref: "grovy:session"}}}},
  "session.set": {name: "session.set", doc: "Change how grovy shows a session.", destructive: false,
                  args: {type: "object", required: ["session"], properties: {session: {$ref: "grovy:session"},
                         pinned: {type: "boolean", description: "kept at the top"}}}},
  "session.stop": {name: "session.stop", doc: "Stop a session.", destructive: true,
                   args: {type: "object", required: ["session"], properties: {session: {$ref: "grovy:session"}}}},
  "page.remove": {name: "page.remove", doc: "Delete a published page.", destructive: true,
                  args: {type: "object", required: ["page"], properties: {page: {$ref: "grovy:page"}}}},
  "ask.answer": {name: "ask.answer", doc: "Allow or refuse one call waiting for your OK.", destructive: false, user_only: true,
                 read: false, args: {type: "object", required: ["ask", "decision"], properties: {ask: {type: "string", maxLength: 64},
                 decision: {enum: ["allow", "deny"]}}}},
  "test.flag": {name: "test.flag", doc: "A required yes/no.", destructive: false,
                args: {type: "object", required: ["on"], properties: {on: {type: "boolean"}}}},
  "test.echo": {name: "test.echo", doc: "Says hi.", destructive: false, args: {type: "object", properties: {
                  n: {type: "integer"}, mode: {enum: ["a", "b"]}, opts: {type: "object"}}}},
};
let daemonIsOld = false;   // a grovyd older than the page (until restarted): no /api/cmd/*, no `pinned` in its list
const warned = []; const _warn = console.warn; console.warn = (...a) => { warned.push(a.join(" ")); _warn(...a); };
let haveSetCmd = true, askListFails = false, peerIsOld = false, hubIsOld = false, pcDown = false;   // hubIsOld: ignores ?machine=   // peerIsOld: pc's grovy has no forwarded commands   // false: an older grovyd without session.set (GET /api/cmd/session.set is a 404)
const reply = (code, d) => ({ok: code < 400, status: code, statusText: "x", headers: new Headers({"content-type": "application/json"}),
  json: async () => d, text: async () => JSON.stringify(d)});
window.fetch = async (path, opt = {}) => {
  const u = new URL(path, "http://x"), body = opt.body ? JSON.parse(opt.body) : undefined;
  if (opt.method === "POST") { posts.push([decodeURIComponent(u.pathname), body]); queries.push(u.search); }
  else gets.push(u.pathname + u.search);
  if (daemonIsOld && u.pathname.startsWith("/api/cmd")) return reply(404, {error: "not found"});
  if (u.pathname === "/api/sessions") return reply(200, {sessions: [{name: "alpha", cwd: "/home/u/a", state: "idle", pinned: false},
    {name: "beta", cwd: "/home/u/b", state: "exited", pinned: true}, {name: "pc:delta", cwd: "/d", state: "idle", pinned: true}], now: Date.now() / 1000, peers: []});
  if (u.pathname === "/api/pages") return reply(200, {pages: [{id: "p1", title: "Notes", version: 1, updated: 0, session: "alpha"}]});
  if (u.pathname === "/api/cmd") {
    const m = hubIsOld ? null : u.searchParams.get("machine");
    if (m && pcDown) return reply(503, {error: {code: "unavailable", message: "pc is offline"}});
    if (m && peerIsOld) return reply(404, {error: {code: "not_found", message: "pc: its grovy is older", data: {machine: m, older: true}}});
    return reply(200, {commands: Object.values(CMDS), types: {"grovy:session": {doc: "a session's name"},
      "grovy:page": {doc: "a page"}}, ...(m ? {machine: m} : {})});
  }
  if (u.pathname === "/api/cmd-complete") {
    const all = u.searchParams.get("type") === "grovy:session" ? ["alpha", "beta"] : ["alpha/notes"];
    return reply(200, {result: all.filter(x => x.startsWith(u.searchParams.get("prefix") || ""))});
  }
  const m = u.pathname.match(/^\/api\/cmd\/(.+)$/);
  if (m && opt.method !== "POST") return m[1] === "session.set" && haveSetCmd ? reply(200, CMDS["session.set"])
    : reply(404, {error: {code: "not_found", message: "no command"}});
  if (m) {
    const name = decodeURIComponent(m[1]);
    if (peerIsOld && [body.session, body.page].some(v => String(v).startsWith("pc:")))
      return reply(404, {error: {code: "not_found", message: "pc: its grovy is older", data: {machine: "pc", older: true}}});
    if (name === "session.get" && body.session !== "alpha") return reply(404, {error: {code: "not_found", message: `no session '${body.session}'`}});
    if (name === "session.set" && body.session === "gone") return reply(404, {error: {code: "not_found", message: "no session 'gone'"}});
    if (name === "session.set" && body.session === "pc:off") return reply(404, {error: {code: "not_found", message: "no session 'pc:off'"}});
    if (name === "session.set" && body.session === "busy") return reply(503, {error: {code: "unavailable", message: "try later"}});
    if (name === "test.echo") return reply(200, {result: "hi"});
    if (name === "ask.list") return askListFails ? reply(500, {error: {code: "failed", message: "boom"}})
      : reply(200, {result: [{id: "a1", who: "session bob", command: "session.stop",   // the asker orders the keys
        args: {text: "x".repeat(150), session: "prod", fn: "x => [\n  " + "y".repeat(300) + "\n]", name: "<img>\u202Eevil"},
        fns: ["fn"], note: "changed \u2066x\u2069", resources: [["grovy:session", "prod"]]}]});
    if (name === "session.list") return reply(200, {result: [{name: "alpha", state: "idle", cwd: "/a", extra: 1}]});
    if (name === "session.set") return reply(200, {result: {session: body.session, pinned: !!body.pinned}});
    if (name === "session.restart" && !body.force) return reply(409, {error: {code: "conflict", message: "not now: Claude is working"}});
    if (name === "test.gone") return reply(404, {error: {code: "not_found", message: "no command 'test.gone'"}});
    return reply(200, {result: {status: "ok"}});
  }
  return reply(200, {status: "ok", events: [], commands: []});
};
window.EventSource = function () { this.close = () => {}; };
try { localStorage.setItem("grovy-pins:sessions", JSON.stringify(["alpha", "gone"])); } catch (e) {}

// an extension's page command (named after it), a key bound to it by name, and a custom.js-level one
grovy.extension("rtest", g => {
  g.define("hello", args => { window.helloRan = (window.helloRan || 0) + 1; window.helloArgs = args; }, {doc: "Say hello"});
  g.key("Alt+Q", "rtest.hello");
  g.key("Alt+Y", "no.such");   // a typo: warned about once the command list is in
  g.define("defs", args => { window.defArgs = args; }, {args: {type: "object", properties: {
    n: {type: "integer", default: 3}, s: {type: "string", maxLength: 3}}}});
});
grovy.define("my.thing", () => 42, {doc: "A thing"});
grovy.define("opt.thing", () => { window.optRan = true; }, {args: {type: "object", properties: {x: {type: "string"}}}});

addEventListener("DOMContentLoaded", async () => {
 const R = [], ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));
 const ticks = async (n = 60) => { for (let i = 0; i < n; i++) await null; };
 const $$ = sel => [...document.querySelectorAll(sel)];
 const h2 = () => (document.querySelector("#sheetbody h2") || {}).textContent;
 const btn = t => $$("#sheetbody button").find(b => b.textContent === t);
 const last = () => posts[posts.length - 1] || [];
 const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
 try {
  // ---- pins: this browser's old ones handed to grovyd once, then the key is gone
  for (let i = 0; i < 5000 && localStorage.getItem("grovy-pins:sessions") !== null; i++) await null;
  ok("migrates pins", posts.some(p => p[0] === "/api/cmd/session.set" && same(p[1], {session: "alpha", pinned: true})), JSON.stringify(posts));
  ok("migration tries every name", posts.some(p => p[1] && p[1].session === "gone"));
  ok("old key removed", localStorage.getItem("grovy-pins:sessions") === null);
  posts.length = 0;
  haveSetCmd = false;   // a page newer than its grovyd: keep them for next time
  localStorage.setItem("grovy-pins:sessions", '["alpha"]');
  await migratePins();
  ok("older grovyd: kept", localStorage.getItem("grovy-pins:sessions") === '["alpha"]' && !posts.length, JSON.stringify(posts));
  localStorage.removeItem("grovy-pins:sessions"); haveSetCmd = true;
  // review fix: only a pin that is definitely gone is dropped (this machine's not_found); another machine's is kept
  // whatever its hub says (offline, or not listing it right now), and so is one refused for now
  localStorage.setItem("grovy-pins:sessions", '["pc:delta", "pc:off", "alpha", "gone", "busy"]');
  await migratePins();
  ok("pins: kept what isn't definitely gone", localStorage.getItem("grovy-pins:sessions") === '["pc:off","busy"]',
     localStorage.getItem("grovy-pins:sessions"));
  // third review: ...but not forever: a name refused 5 times (a machine gone for good) is dropped, with its count
  ok("pins: refusals counted", localStorage.getItem("grovy-pins:tries") === '{"pc:off":1,"busy":1}',
     localStorage.getItem("grovy-pins:tries"));
  for (let i = 0; i < 3; i++) await migratePins();
  ok("pins: kept until the 5th refusal", localStorage.getItem("grovy-pins:sessions") === '["pc:off","busy"]');
  await migratePins();
  ok("pins: dropped after 5 refusals", localStorage.getItem("grovy-pins:sessions") === null
     && localStorage.getItem("grovy-pins:tries") === null, localStorage.getItem("grovy-pins:tries"));
  localStorage.removeItem("grovy-pins:sessions"); posts.length = 0;
  ok("a key bound to no command is warned about", warned.some(w => /no\.such/.test(w)) && !warned.some(w => /rtest\.hello/.test(w)),
     JSON.stringify(warned));
  const order = orderSessions([{name: "a", cwd: "/a"}, {name: "b", cwd: "/b", pinned: true}]).map(([s]) => s.name);
  ok("pinned first (from grovyd)", same(order, ["b", "a"]), order.join());

  // ---- bindings: the ⋯ menu's items name commands
  const items = sessionCmds("alpha", {state: "idle", pinned: false});
  const item = l => items.find(i => i.label === l);
  ok("pin is session.set", item("Pin session") && item("Pin session").cmd === "session.set" &&
     same(item("Pin session").args, {session: "alpha", pinned: true}));
  ok("unpin when pinned", sessionCmds("alpha", {state: "idle", pinned: true}).some(i => i.label === "Unpin session" &&
     i.args.pinned === false));
  const stop = item("Stop session");
  ok("stop is session.stop", stop && stop.cmd === "session.stop" && !stop.run);
  let p = runEntry(stop);
  ok("stop asks first", /Stop session "alpha"\?/.test(document.querySelector("#sheetbody p").textContent));
  ok("nothing sent before yes", !posts.length);
  btn("Stop").click(); await p;
  ok("stop calls the command", same(last(), ["/api/cmd/session.stop", {session: "alpha"}]), JSON.stringify(last()));
  const resume = sessionCmds("beta", {state: "exited"}).find(i => i.label === "Resume session");
  await runEntry(resume);
  ok("resume calls the command", same(last(), ["/api/cmd/session.resume", {session: "beta"}]), JSON.stringify(last()));
  const rm = sessionCmds("beta", {state: "exited"}).find(i => i.label === "Remove from list");
  p = runEntry(rm); btn("Remove").click(); await p;
  ok("remove calls session.remove", same(last(), ["/api/cmd/session.remove", {session: "beta"}]), JSON.stringify(last()));
  // another machine's session: the command, which the hub forwards there
  p = runEntry(sessionCmds("pc:gamma", {state: "idle"}).find(i => i.label === "Stop session")); btn("Stop").click(); await p;
  ok("peer stop: the command", same(last(), ["/api/cmd/session.stop", {session: "pc:gamma"}]), JSON.stringify(last()));
  // ... and the older route, which the hub forwards too, when that machine's grovy is older
  peerIsOld = true;
  p = runEntry(sessionCmds("pc:gamma", {state: "idle"}).find(i => i.label === "Stop session")); btn("Stop").click(); await p;
  ok("older peer stop: route", same(last(), ["/api/sessions/pc:gamma/kill", {}]), JSON.stringify(last()));
  peerIsOld = false;
  p = deletePage("p1", "Notes");
  ok("page delete asks", /Delete the page "Notes"/.test(document.querySelector("#sheetbody p").textContent));
  btn("Delete").click(); await p;
  ok("page delete is page.remove", same(last(), ["/api/cmd/page.remove", {page: "p1"}]), JSON.stringify(last()));
  await runEntry(item("Pin session"));
  ok("pin calls session.set", same(last(), ["/api/cmd/session.set", {session: "alpha", pinned: true}]));
  // rename opens grovy's own form for session.rename
  await runEntry(item("Rename"));
  ok("rename: its own form", h2() === "Rename alpha", h2());
  closeSheet();
  // phase 7: Update session is session.restart through grovy's own form; "update anyway" is a second, explicit yes
  const upd = sessionCmds("alpha", {state: "idle", outdated: true}).find(i => i.label === "Update session");
  posts.length = 0;
  p = runEntry(upd); await ticks();
  ok("update asks first", /Update "alpha"\?/.test(document.querySelector("#sheetbody p").textContent) && !posts.length);
  btn("Update").click(); await ticks(200);
  ok("update calls session.restart", same(posts[0], ["/api/cmd/session.restart", {session: "alpha"}]), JSON.stringify(posts));
  ok("busy: asks again", !!btn("Update anyway") && posts.length === 1, JSON.stringify(posts));
  btn("Update anyway").click(); await p; await ticks(200);
  ok("update anyway: force", same(last(), ["/api/cmd/session.restart", {session: "alpha", force: true}]), JSON.stringify(posts));
  posts.length = 0;
  p = runEntry(upd); await ticks(); btn("Update").click(); await ticks(200);
  btn("Cancel") ? btn("Cancel").click() : closeSheet(); await p; await ticks(200);
  ok("no to anyway: no force", posts.length === 1 && !posts[0][1].force, JSON.stringify(posts));
  // prompts, interrupt, cancel: commands here, the older route for another machine's (the hub forwards it)
  await sendPrompt("alpha", "hi", false);
  ok("send is prompt.send", same(last(), ["/api/cmd/prompt.send", {session: "alpha", text: "hi"}]), JSON.stringify(last()));
  await sendPrompt("alpha", "hi", true);
  ok("type anyway: force", same(last(), ["/api/cmd/prompt.send", {session: "alpha", text: "hi", force: true}]));
  await sendPrompt("pc:gamma", "hi", false);
  ok("peer send: older route", same(last(), ["/api/sessions/pc:gamma/prompts", {text: "hi", force: false}]), JSON.stringify(last()));
  await cmdOrRoute("test.gone", {x: 1}, "/api/old", {y: 2});
  ok("older grovyd: the route", same(posts.slice(-2), [["/api/cmd/test.gone", {x: 1}], ["/api/old", {y: 2}]]), JSON.stringify(posts.slice(-2)));
  let refused = null;
  try { await cmdOrRoute("session.restart", {session: "alpha"}, "/api/never", {}); } catch (e) { refused = e; }
  ok("a refusal never tries the route", refused && refused.code === "conflict" && last()[0] !== "/api/never");

  // ---- generated forms
  await runCommand("session.set");
  await ticks();
  ok("form title", h2() === "session.set", h2());
  const sessIn = document.querySelector('#sheetbody [data-arg="session"] input');
  ok("domain field", !!sessIn);
  const chips = () => $$('#sheetbody [data-arg="session"] .cmdchips button').map(b => b.textContent);
  ok("picker suggests", same(chips(), ["alpha", "beta"]), chips().join());
  sessIn.value = "b"; sessIn.dispatchEvent(new Event("input")); await ticks();
  ok("picker narrows", same(chips(), ["beta"]), chips().join());
  $$('#sheetbody [data-arg="session"] .cmdchips button')[0].click(); await ticks();
  ok("chip fills", sessIn.value === "beta", sessIn.value);
  const pin = document.querySelector('#sheetbody [data-arg="pinned"] select');
  ok("boolean is a choice, unset by default", pin && pin.value === "", pin && pin.value);
  pin.value = "true";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("form calls", same(last(), ["/api/cmd/session.set", {session: "beta", pinned: true}]), JSON.stringify(last()));
  ok("object result: a sheet", h2() === "session.set" && $$("#sheetbody .kv2").length === 2, h2());

  // destructive: asks, and a No goes back to the form, filled in as it was
  posts.length = 0;
  await runCommand("page.remove");
  await ticks();
  const pg = document.querySelector('#sheetbody [data-arg="page"] input');
  pg.value = "p1";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("destructive asks", /Run page\.remove\?/.test((document.querySelector("#sheetbody p") || {}).textContent || ""));
  btn("Cancel").click(); await ticks();
  ok("no: back to the form", h2() === "page.remove" && document.querySelector('#sheetbody [data-arg="page"] input').value === "p1");
  ok("no: nothing ran", !posts.length, JSON.stringify(posts));
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  btn("Run").click(); await ticks();
  ok("yes: runs", same(last(), ["/api/cmd/page.remove", {page: "p1"}]), JSON.stringify(last()));

  // an error stays in the form: message and code
  await runCommand("session.get"); await ticks();
  const sg = document.querySelector('#sheetbody [data-arg="session"] input');
  sg.value = "zz";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  const err = (document.querySelector("#sheetbody .errline") || {}).textContent || "";
  ok("error shown with code", err.includes("no session 'zz'") && err.includes("(not_found)"), err);

  // field kinds, a JSON box's mistakes, a scalar result as a toast
  await runCommand("test.echo"); await ticks();
  ok("number field", !!document.querySelector('#sheetbody [data-arg="n"] input[type=number]'));
  ok("enum field", $$('#sheetbody [data-arg="mode"] option').map(o => o.textContent).join() === "—,a,b");
  const js = document.querySelector('#sheetbody [data-arg="opts"] textarea.json');
  ok("json box", !!js);
  js.value = "{oops"; document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("bad json said", /opts: not valid JSON/.test((document.querySelector("#sheetbody .errline") || {}).textContent));
  js.value = '{"a": 1}'; document.querySelector('#sheetbody [data-arg="n"] input').value = "3";
  document.querySelector('#sheetbody [data-arg="mode"] select').value = "1";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("typed values", same(last(), ["/api/cmd/test.echo", {n: 3, mode: "b", opts: {a: 1}}]), JSON.stringify(last()));
  ok("scalar: toast", ($("toast") || {}).textContent === "test.echo: hi" && !sheetOpen(), ($("toast") || {}).textContent);
  // no arguments: runs at once; a list is a table with the command's columns
  await runCommand("session.list"); await ticks();
  ok("table", $$("#sheetbody th").map(t => t.textContent).join() === "name,state,cwd", $$("#sheetbody th").map(t => t.textContent).join());
  closeSheet();

  // ---- review fixes
  // a required choice never starts on a value: Run without one is refused (ask.answer would have allowed a call)
  posts.length = 0;
  await runCommand("ask.answer"); await ticks();
  const dec = document.querySelector('#sheetbody [data-arg="decision"] select');
  ok("required enum starts blank", dec && dec.value === "" && dec.options[0].textContent === "choose…", dec && dec.value);
  document.querySelector('#sheetbody [data-arg="ask"] input').value = "a1";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("no choice: refused", /decision: needs a value/.test((document.querySelector("#sheetbody .errline") || {}).textContent) && !posts.length,
     JSON.stringify(posts));
  document.querySelector('#sheetbody [data-arg="decision"] select').value = "0";
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  const said = (document.querySelector("#sheetbody p") || {}).textContent || "";
  ok("ask.answer confirms, naming the call", /decision: allow/.test(said) && /session bob asks to run session\.stop/.test(said), said);
  const blocks = $$("#sheetbody pre.cmdargs").map(p => p.textContent.split("\n"));
  const call = blocks[1] || [];
  ok("decided call: target first, each argument on its own line", call[0] === "grovy:session: prod" &&
     call.includes("session: prod") && call.indexOf("session: prod") < call.findIndex(l => l.startsWith("text: ")), JSON.stringify(call));
  // review fixes: a reordering control is written out, never obeyed; short arguments (a rule's name) before long
  // ones; a function's text in full, not cut at 160
  ok("bidi controls written out", !/[\u202E\u2066\u2069]/.test(said) && call.includes("name: <img>⟨U+202E⟩evil") &&
     /changed ⟨U\+2066⟩x⟨U\+2069⟩/.test(said), JSON.stringify(call));
  ok("short before long", call.indexOf("name: <img>⟨U+202E⟩evil") < call.findIndex(l => l.startsWith("text: ")) &&
     call.findIndex(l => l.startsWith("fn: ")) > call.findIndex(l => l.startsWith("text: ")), JSON.stringify(call));
  ok("a function in full", call.some(l => l === "  " + "y".repeat(300)), JSON.stringify(call));
  btn("Cancel").click(); await ticks();
  askListFails = true;
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("lookup failed: said", /Couldn't look up this call/.test((document.querySelector("#sheetbody p") || {}).textContent || ""));
  btn("Cancel").click(); await ticks(); askListFails = false;
  ok("ask.answer: nothing without yes", !posts.some(p => p[0] === "/api/cmd/ask.answer"), JSON.stringify(posts));
  closeSheet();
  await runCommand("test.flag"); await ticks();
  const fl = document.querySelector('#sheetbody [data-arg="on"] select');
  ok("required boolean starts blank", fl && fl.value === "" && fl.options[0].textContent === "choose…");
  closeSheet();
  // a destructive confirm names its target
  await runCommand("session.stop", {session: "alpha"}); await ticks();
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("confirm names the session", /session: alpha/.test((document.querySelector("#sheetbody p") || {}).textContent || ""));
  closeSheet();
  // a page command with only optional arguments shows its form
  await runCommand("opt.thing"); await ticks();
  ok("optional-only page command: form", h2() === "opt.thing" && !window.optRan, h2());
  closeSheet();
  let core = ""; try { grovy.define("session.mine", () => {}); } catch (e) { core = e.message; }
  ok("core noun refused", /grovy's own noun/.test(core), core);
  // another machine's pin: from the session.set answer, and from the list on its own
  await runEntry(pinCmd("pc:gamma", {}));
  ok("pc pin noted", sessionCmds("pc:gamma", {state: "idle"}).some(i => i.label === "Unpin session"));
  pinSet = new Set();
  await loadPins();
  ok("pc pins loaded", sessionCmds("pc:delta", {state: "idle", pinned: false}).some(i => i.label === "Unpin session"));
  // the palette lists and runs the open session's machine's commands (registries per machine)
  const wasView = view; view = "pc:gamma"; gets.length = 0;
  await runCommand("test.echo", {}, {machine: "pc"}); await ticks();
  ok("palette asks pc's registry", gets.includes("/api/cmd?machine=pc"), JSON.stringify(gets));
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("runs on pc", last()[0] === "/api/cmd/test.echo" && queries[queries.length - 1] === "?machine=pc", queries.join());
  await runCommand("session.set", {}, {machine: "pc"}); await ticks();
  ok("pc's picker", gets.some(g => g.startsWith("/api/cmd-complete?") && g.endsWith("&machine=pc")), JSON.stringify(gets));
  ok("pc's session preset", (document.querySelector('#sheetbody [data-arg="session"] input') || {}).value === "pc:gamma");
  closeSheet();
  // pc's form stays pc's even if the list is reloaded (another machine's) before it is sent; its title says so
  await runCommand("test.echo", {}, {machine: "pc"}); await ticks();
  ok("form title names pc", h2() === "test.echo on pc", h2());
  await loadCmdList(); await ticks();
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("sent where it was opened", queries[queries.length - 1] === "?machine=pc", queries.join());
  // the confirm names the machine
  p = runCommand("session.stop", {session: "pc:gamma"}, {machine: "pc"}); await ticks();
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("confirm names pc", /Run session\.stop on pc\?/.test((document.querySelector("#sheetbody p") || {}).textContent || ""),
     (document.querySelector("#sheetbody p") || {}).textContent);
  btn("Cancel").click(); await ticks(); closeSheet(); await p;
  // pc's list can't be had: a command picked from it never runs on this machine instead
  pcDown = true; posts.length = 0;
  await runCommand("session.list", {}, {machine: "pc"}); await ticks();
  ok("pc down: nothing ran here", !posts.length, JSON.stringify(posts));
  ok("pc down: said", /pc isn't reachable/.test((document.querySelector("#sheetbody p") || {}).textContent || ""),
     (document.querySelector("#sheetbody p") || {}).textContent);
  closeSheet(); pcDown = false;
  // a key runs on this machine even with pc's session open (only the palette follows the open session)
  await runCommand("test.echo"); await ticks();
  document.querySelector("#sheetbody form").requestSubmit(); await ticks();
  ok("a key: this machine", cmdOn === null && queries[queries.length - 1] === "", queries.join());
  // pc's grovy can't take forwarded commands (it has /api/cmd but no /api/peer/...): this machine's list, and a
  // Stop picked in the palette still reaches pc's session through the older route
  peerIsOld = true;
  await loadCmdList("pc");
  ok("older peer: this machine's list", cmdOn === null);
  const stopEntry = commandEntries().find(c => c.label === "session.stop");   // from this machine's list: runs here
  p = (async () => { await loadCmdList(); return runCommand("session.stop", {session: "pc:gamma"}); })();
  await ticks();
  ok("older peer: the entry is this machine's", !!stopEntry);
  document.querySelector("#sheetbody form").requestSubmit(); await ticks(); btn("Run").click(); await p; await ticks();
  ok("older peer: palette stop via the route", same(last(), ["/api/sessions/pc:gamma/kill", {}]), JSON.stringify(last()));
  await callCmd("session.stop", {session: "pc:gamma"}, "pc").catch(() => {});
  ok("machine set: the route all the same", same(last(), ["/api/sessions/pc:gamma/kill", {}]), JSON.stringify(last()));
  peerIsOld = false;
  // a hub older than this page sends its own list for ?machine=: not taken for pc's
  hubIsOld = true;
  await loadCmdList("pc");
  ok("older hub: not called pc's", cmdOn === null);
  hubIsOld = false;
  closeSheet();
  view = wasView; await loadCmdList();
  ok("back to this machine's", cmdOn === null);
  // an interactive that fails is said
  grovy.interactive("test.flag", async () => { throw Object.assign(new Error("nope"), {code: "denied"}); });
  await runCommand("test.flag"); await ticks();
  ok("interactive failure said", /nope \(denied\)/.test((document.querySelector("#sheetbody p") || {}).textContent || ""));
  closeSheet();

  // ---- review fix: a page command's arguments get its schema's defaults and checks, as grovyd's do
  await submitCmd(pageCmds.get("rtest.defs"), {s: "ab"}); await ticks();
  ok("page command: defaults", same(window.defArgs, {s: "ab", n: 3}), JSON.stringify(window.defArgs));
  window.defArgs = null;
  await submitCmd(pageCmds.get("rtest.defs"), {s: "abcd"}); await ticks();
  ok("page command: checked", window.defArgs === null && /s: at most 3 characters/.test((document.querySelector("#sheetbody p") || {}).textContent || ""),
     (document.querySelector("#sheetbody p") || {}).textContent);
  closeSheet();
  await submitCmd(pageCmds.get("rtest.defs"), {n: "x"}); await ticks();
  ok("page command: typed", window.defArgs === null, JSON.stringify(window.defArgs));
  closeSheet();

  // ---- review fix: a grovyd older than the page (it reloads at once, grovyd only when restarted) answers a bare
  // "not found" for /api/cmd/*: the bindings go through the older routes, and pins show this browser's old ones
  daemonIsOld = true; posts.length = 0;
  p = runEntry(sessionCmds("alpha", {state: "idle"}).find(i => i.label === "Stop session")); btn("Stop").click(); await p;
  ok("older grovyd: stop via the route", same(last(), ["/api/sessions/alpha/kill", {}]), JSON.stringify(posts));
  await runEntry(sessionCmds("beta", {state: "exited"}).find(i => i.label === "Resume session"));
  ok("older grovyd: resume via the route", same(last(), ["/api/sessions/beta/resume", {}]), JSON.stringify(last()));
  p = runEntry(sessionCmds("beta", {state: "exited"}).find(i => i.label === "Remove from list")); btn("Remove").click(); await p;
  ok("older grovyd: remove via the route", same(last(), ["/api/sessions/beta/forget", {}]), JSON.stringify(last()));
  p = deletePage("p1", "Notes"); btn("Delete").click(); await p;
  ok("older grovyd: page delete via the route", same(last(), ["/api/pages/p1/delete", {}]), JSON.stringify(last()));
  posts.length = 0;
  await runEntry(sessionCmds("alpha", {state: "idle"}).find(i => i.label === "Pin session"));
  ok("older grovyd: pin says to restart", /restart grovy/.test((document.querySelector("#sheetbody p") || {}).textContent || "")
     && posts.length === 1, (document.querySelector("#sheetbody p") || {}).textContent);
  closeSheet();
  localStorage.setItem("grovy-pins:sessions", '["beta"]');
  const oldList = [{name: "alpha", cwd: "/a"}, {name: "beta", cwd: "/b"}];
  ok("older grovyd: this browser's pins show", same(orderSessions(oldList).map(([x]) => x.name), ["beta", "alpha"]) &&
     sessionCmds("beta", {state: "idle"}).length && (notePins(oldList), isSessionPinned("beta", oldList[1])));
  localStorage.removeItem("grovy-pins:sessions"); notePins([]);
  daemonIsOld = false;

  // ---- grovy.define, grovy.interactive, grovy.key with a name
  ok("extension's command is named after it", pageCmds.has("rtest.hello") && pageCmds.has("my.thing"), [...pageCmds.keys()].join());
  let bad = ""; try { grovy.define("Bad Name", () => {}); } catch (e) { bad = e.message; }
  ok("bad name refused", /isn't a command name/.test(bad), bad);
  await runCommand("rtest.hello", {x: 1});
  ok("page command runs", window.helloRan === 1 && same(window.helloArgs, {x: 1}));
  document.body.dispatchEvent(new KeyboardEvent("keydown", {key: "q", code: "KeyQ", altKey: true, bubbles: true, cancelable: true}));
  await ticks();
  ok("key runs it by name", window.helloRan === 2, String(window.helloRan));
  let got = null;
  grovy.interactive("session.stop", (a, {form}) => { got = a; return "mine"; });
  await runCommand("session.stop", {session: "alpha"});
  ok("interactive replaces the form", same(got, {session: "alpha"}) && !sheetOpen());

  // ---- the palette: commands only when searched, page ones always, All commands…
  palette(); await ticks();
  const rows = () => $$("#sheetbody .cmdrow").map(r => r.textContent);
  ok("no daemon commands unsearched", !rows().some(t => t.includes("session.stop")), rows().join(" | "));
  ok("page command listed", rows().some(t => t.includes("my.thing")), rows().join(" | "));
  ok("All commands entry", rows().some(t => t.includes("All commands")));
  const q = document.querySelector("#sheetbody input.field");
  q.value = "session.st"; q.dispatchEvent(new Event("input"));
  ok("searched: found", rows().some(t => t.startsWith("session.stop")), rows().join(" | "));
  q.value = "comm"; q.dispatchEvent(new Event("input"));
  ok("section name not searched", !rows().some(t => t.includes("session.stop")), rows().join(" | "));
  q.value = "extensions"; q.dispatchEvent(new Event("input"));
  ok("grovy's items before commands", rows()[0].startsWith("Extensions"), rows().join(" | "));
  closeSheet();

  // ---- merge of phases 4 and 5: the palette follows a command list that changed since the last opening
  grovy.define("late.thing", () => 1, {doc: "A page command a plugin later takes over"});
  palette(); await ticks(); closeSheet();
  CMDS["git.pull"] = {name: "git.pull", doc: "Pull (a plugin loaded after the first opening).", destructive: false,
                      user_only: true, args: {type: "object", properties: {}}};
  CMDS["late.thing"] = {name: "late.thing", doc: "grovyd's own late.thing", destructive: false, args: {type: "object", properties: {}}};
  palette(); await ticks();
  const q2 = document.querySelector("#sheetbody input.field");
  q2.value = "git.pull"; q2.dispatchEvent(new Event("input"));
  ok("a command loaded since the last opening is listed", rows().some(t => t.startsWith("git.pull")), rows().join(" | "));
  q2.value = "late.thing"; q2.dispatchEvent(new Event("input"));
  ok("a daemon command hides a page command of the same name at once",
     rows().filter(t => t.startsWith("late.thing")).length === 1 && rows().some(t => t.includes("grovyd's own")), rows().join(" | "));
  closeSheet();
  delete CMDS["git.pull"]; delete CMDS["late.thing"];
  const f = cmdField("number", {type: ["integer", "string"]}, true);
  ok("a type list with string is a text box, not a JSON one",
     !!f.node.querySelector("input:not([type=number]), textarea:not(.json)") && !f.node.querySelector("textarea.json"));
 } catch (e) { ok("threw", false, e && e.stack || e); }

 const fails = R.filter(r => !r.startsWith("PASS"));
 const v = document.createElement("pre"); v.id = "verdict";
 v.style.cssText = "position:fixed;inset:0;z-index:2147483647;margin:0;padding:8px;font-size:12px;background:" + (fails.length ? "#ff0000" : "#00ff00");
 v.textContent = fails.length ? fails.join("\n") : "ok " + R.length; document.body.append(v);
 document.title = fails.length ? "FAIL" : "PASS";
});
