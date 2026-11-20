"""Voice mode (extensions/voice.js), run in node."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + ROOT, ...)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestVoice(unittest.TestCase):
    """extensions/voice.js, run in node with fake speech recognition, speech, timers and grovy."""
    HARNESS = r"""
let clock = 1e6, timers = [], tid = 0;
globalThis.setTimeout = (fn, ms) => { timers.push({fn, at: clock + (ms || 0), id: ++tid}); return tid; };
globalThis.clearTimeout = id => { const t = timers.find(t => t.id === id); if (t) t.fn = null; };
Date.now = () => clock;
function tick(ms) {
  clock += ms;
  for (;;) {
    const t = timers.filter(t => t.fn && t.at <= clock).sort((a, b) => a.at - b.at)[0];
    if (!t) break;
    const f = t.fn; t.fn = null; f();
  }
}
class El { constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; this.hidden = false; }
  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {}
  append(...k) { this.kids.push(...k); } replaceChildren(...k) { this.kids = k; }
  set textContent(v) { this.kids = [String(v)]; }
  get textContent() { return this.kids.map(k => typeof k === "string" ? k : k.textContent).join(""); } }
function h(tag, attrs, ...kids) {
  const e = new El(tag);
  for (const [k, v] of Object.entries(attrs || {})) if (k.startsWith("on")) e[k] = v; else if (k === "hidden") e.hidden = true;
    else if (k === "class") e.className = v; else e.setAttribute(k, v);
  e.append(...kids.filter(k => k != null)); return e;
}
const log = [], spoken = [], sent = [], said = [], calls = [];
let queue = [], recs = [], menu = null, sendOk = true;
const on = {update: [], route: []};
class Rec { constructor() { recs.push(this); } start() { if (globalThis.noMic) throw new Error("no"); this.live = true; log.push("listen"); }
  abort() { this.live = false; log.push("stop"); } }
globalThis.window = globalThis;
window.isSecureContext = true;
window.SpeechRecognition = Rec;
window.SpeechSynthesisUtterance = class { constructor(t) { this.text = t; } };
window.speechSynthesis = {speak(u) { if (u.text.trim()) { spoken.push(u.text); log.push("say " + u.text); } queue.push(u); },
                          cancel() { const q = queue; queue = []; for (const u of q) u.onend && u.onend(); }};
Object.defineProperty(globalThis, "navigator", {value: {language: "en-US", userAgent: "test", maxTouchPoints: 0}});
globalThis.document = {visibilityState: "visible", addEventListener(n, f) { (on["doc-" + n] ||= []).push(f); }};
let state = {name: "s1", state: "idle", accepts_input: true, pending_permissions: 0, activity: ""};
const slot = new El("div");
const grovy = {h, css() {}, slot: () => slot, menu(label, run, o) { menu = {label, run, o}; },
  on(n, f) { on[n].push(f); }, async send(t) { sent.push(t); log.push("sent " + t); return sendOk; },
  say(m) { said.push(m); }, api(...a) { calls.push(a); }, get session() { return state.name; },
  get state() { return {...state}; }, extension(n, setup) { setup(grovy); }};
const bar = () => slot.kids[0];
// the speech so far finishes (each utterance ends, which starts the next)
function finish() { while (queue.length) { const u = queue.shift(); u.onend && u.onend(); } }
const all = () => { finish(); return spoken.join(" "); };   // let everything be said
function hear(text, final = true) {   // like a browser: finals pile up, the interim one at the end is replaced
  const r = recs[recs.length - 1], res = [{transcript: text}]; res.isFinal = final;
  r.res ||= [];
  if (r.res.length && !r.res[r.res.length - 1].isFinal) r.res.pop();
  r.res.push(res);
  r.onresult({resultIndex: r.res.length - 1, results: r.res.slice()});
}
let events = [], perms = [], nextId = 1;
function update(s = {}, ...add) {
  Object.assign(state, s);
  for (const e of add) events.push({id: nextId++, ts: 0, ...e});
  const lastEventId = events.length ? events[events.length - 1].id : 0;
  for (const f of on.update) f({queued_prompts: 0, ...state}, {lastEventId, get events() { return structuredClone(events); },
                                                  get permissions() { return structuredClone(perms); }});
}
const stop = text => ({type: "Stop", data: {last_assistant_message: text}});
const flush = () => new Promise(r => setImmediate(r));
"""

    def run_js(self, body):
        with open(os.path.join(ROOT, "extensions", "voice.js"), encoding="utf-8") as f:
            js = self.HARNESS + f.read() + "\n"
        js += "(async () => {" + body + "})().then(r => console.log(JSON.stringify(r)), e => { console.error(e); process.exit(1); });"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_a_turn_listen_send_wait_read_then_listen_again(self):
        r = self.run_js("""
          update({}, stop("an old reply"));
          menu.run();
          const listening = log.slice();
          hear("fix the failing test"); hear("send");
          const early = sent.slice();
          tick(1300); await flush();
          update({state: "working", accepts_input: false, activity: "ran Bash"}, {type: "UserPromptSubmit", data: {}});
          tick(7000); update({}, {type: "PostToolUse", data: {}});
          const cue = spoken.slice(); finish(); spoken.length = 0;
          update({state: "idle", accepts_input: true, activity: ""}, stop("Fixed it. The test passes now."));
          const reply = all();
          return {listening, early, sent, cue, reply, last: log[log.length - 1], old: spoken.includes("an old reply")};""")
        self.assertEqual(r["listening"], ["listen"])
        self.assertEqual(r["early"], [], "a 'send' waits a moment, in case the sentence goes on")
        self.assertEqual(r["sent"], ["fix the failing test"])
        self.assertEqual(r["cue"], ["Running a command."])
        self.assertEqual(r["reply"], "Fixed it. The test passes now.")
        self.assertEqual(r["last"], "listen")
        self.assertFalse(r["old"], "replies from before voice mode are not read")

    def test_send_mid_sentence_is_taken_back(self):
        r = self.run_js("""
          menu.run();
          hear("please send");
          tick(800); hear("the report", false);
          tick(800); hear("the report to the team", false);
          tick(800); await flush();
          hear("the report to the team"); hear("send it");
          tick(1300); await flush();
          return sent;""")
        self.assertEqual(r, ["please send the report to the team"])

    def test_first_reply_in_a_new_session_is_read(self):
        r = self.run_js("""
          update();
          menu.run(); hear("hello send"); tick(1300); await flush();
          update({state: "idle"}, stop("Hi!"));
          return spoken;""")
        self.assertEqual(r, ["Hi!"])

    def test_reply_is_made_speakable(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          update({}, stop([
            "## Done", "I changed `grovylib/store.py:120` and /home/me/dev/app/index.html, see [the docs](https://example.com/x).",
            "```python\\nprint(1)\\n```", "| a | b |\\n|---|---|\\n| 1 | 2 |",
            "```widget\\n{\\"type\\":\\"chart\\"}\\n```", "- **first** item\\n- second item", "Commit 3d635b8 → main, $x^2$ grows."
          ].join("\\n\\n")));
          return all();""")
        self.assertEqual(r, "Done. I changed store.py line 120 and index.html, see the docs. (There's code on screen.) "
                            "(There's a table on screen.) (There's a chart on screen.) first item. second item. "
                            "Commit a commit, then main, a formula grows.")

    def test_long_replies_are_read_in_parts_and_more_reads_on(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          const paras = Array.from({length: 6}, (_, i) => "Paragraph " + i + " " + "word ".repeat(30).trim() + ".");
          update({}, stop(paras.join("\\n\\n")));
          const first = all();
          spoken.length = 0; hear("More."); const second = all();
          spoken.length = 0; hear("repeat"); const again = all();
          return {first, second, again};""")
        self.assertIn("Paragraph 0", r["first"])
        self.assertNotIn("Paragraph 5", r["first"])
        self.assertIn("Say “more” to hear the rest", r["first"])
        self.assertIn("Paragraph 3", r["second"])
        self.assertEqual(r["again"], r["second"])

    def test_requests_are_read_out_but_never_answered(self):
        r = self.run_js("""
          update(); menu.run(); hear("deploy send"); tick(1300); await flush();
          update({state: "needs_input", accepts_input: false, pending_permissions: 1});
          perms = [{id: "p1", kind: "permission", status: "pending", tool_name: "Bash",
                    tool_input: {command: "rm -rf build", description: "Remove the build folder"}}];
          update(); update();
          const perm = all(); spoken.length = 0;
          hear("yes"); hear("allow it");
          perms = [{id: "q1", kind: "question", status: "pending", tool_name: "AskUserQuestion",
                    tool_input: {questions: [{question: "Which branch?", options: [{label: "main"}, {label: "https"}]}]}}];
          update();
          return {perm, q: all(), calls, sent, listening: recs.some(r => r.live)};""")
        self.assertEqual(r["perm"], "Claude wants to run a command: Remove the build folder. Tap Allow or Deny on screen.")
        self.assertEqual(r["q"], "Claude asks: Which branch? The options: main; https. Tap your answer on screen.")
        self.assertEqual(r["calls"], [], "voice mode never decides a request")
        self.assertEqual(r["sent"], ["deploy"])
        self.assertFalse(r["listening"])

    def test_a_request_waits_until_the_reply_is_read(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          update({}, stop("Here is the plan."));
          perms = [{id: "p1", kind: "permission", status: "pending", tool_name: "Write", tool_input: {file_path: "/a/b/notes.md"}}];
          update({accepts_input: false, pending_permissions: 1});
          const during = spoken.slice(); finish(); spoken.length = 0; update();
          return {during, after: all()};""")
        self.assertEqual(r["during"], ["Here is the plan."])
        self.assertEqual(r["after"], "Claude wants to change notes.md. Tap Allow or Deny on screen.")

    def test_spoken_commands(self):
        r = self.run_js("""
          update(); menu.run();
          hear("rename the file"); hear("scratch that");
          const cleared = bar().kids[1].textContent;
          hear("Voice off.");
          return {cleared, hidden: bar().hidden, sent, listening: recs.some(r => r.live)};""")
        self.assertEqual(r["cleared"], "")
        self.assertTrue(r["hidden"])
        self.assertEqual(r["sent"], [])
        self.assertFalse(r["listening"])

    def test_recognition_that_keeps_stopping_or_is_blocked_pauses(self):
        r = self.run_js("""
          update(); menu.run();
          for (let i = 0; i < 3; i++) recs[recs.length - 1].onend();
          const quick = bar().textContent;
          bar().kids[2].kids.find(b => b.textContent === "Talk").onclick();
          clock += 5000; recs[recs.length - 1].onend();
          const restarted = recs.length;
          recs[recs.length - 1].onerror({error: "not-allowed"}); recs[recs.length - 1].onend();
          return {quick, restarted, blocked: bar().textContent, mode: bar().className};""")
        self.assertIn("Listening keeps stopping", r["quick"])
        self.assertEqual(r["restarted"], 5, "a stop after a long listen just starts again")
        self.assertIn("isn't allowed", r["blocked"])
        self.assertEqual(r["mode"], "voicebar paused")

    def test_a_turn_that_ends_badly_pauses(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          update({state: "unknown", accepts_input: false, activity: "prompt delivery failed"});
          return {mode: bar().className, spoken};""")
        self.assertEqual(r["mode"], "voicebar paused")
        self.assertEqual(r["spoken"], ["Claude's state is unknown. Tap Talk when it's ready."])

    # review regressions

    def test_a_reply_while_paused_is_held_and_the_mic_stays_off(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          update({state: "working", accepts_input: false});
          bar().kids[2].kids.find(b => b.textContent === "Talk").onclick();
          bar().kids[2].kids.find(b => b.textContent === "Pause").onclick();
          const n = recs.length;
          update({state: "idle", accepts_input: true}, stop("Done."));
          const paused = {spoken: spoken.slice(), mic: recs.length > n || recs.some(r => r.live), mode: bar().className,
                          talk: bar().kids[2].kids[0].textContent};
          bar().kids[2].kids[0].onclick();
          return {paused, after: all(), mode: bar().className};""")
        self.assertEqual(r["paused"], {"spoken": [], "mic": False, "mode": "voicebar paused", "talk": "Talk (hear the reply)"})
        self.assertEqual(r["after"], "Done.")
        self.assertEqual(r["mode"], "voicebar listen")

    def test_a_send_cut_short_leaves_no_stray_send_word(self):
        r = self.run_js("""
          update(); menu.run();
          hear("fix the bug send"); hear("uh", false);
          tick(1000); hear("uh huh", false); tick(1000); const early = sent.slice();   // still making sounds: not yet
          tick(1300); await flush();
          const one = sent.slice();
          update({state: "working", accepts_input: false});
          bar().kids[2].kids.find(b => b.textContent === "Talk").onclick();
          hear("also check the docs send");
          update({state: "idle", accepts_input: true}, stop("Done.")); finish();
          hear("thanks send"); tick(1300); await flush();
          return {early, one, two: sent.slice(1)};""")
        self.assertEqual(r["early"], [])
        self.assertEqual(r["one"], ["fix the bug"])
        self.assertEqual(r["two"], ["also check the docs thanks"])

    def test_a_late_utterance_end_never_lets_the_mic_hear_the_speech(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          const long = Array.from({length: 3}, (_, i) => "Sentence " + i + " " + "word ".repeat(30).trim() + ".").join(" ");
          update({}, stop(long));
          log.length = 0;
          const [a] = queue; tick(30000);       // the first one never says it ended: the guard moves on
          a.onend();                            // ...and then it does, late
          const before = log.filter(x => x === "listen").length;
          finish();
          return {before, order: log.map(x => x.split(" ")[0] + (x.startsWith("say") ? x.split(" ")[2] : ""))};""")
        self.assertEqual(r["before"], 0, "listening only once all of it has been said")
        self.assertEqual(r["order"], ["say1", "say2", "listen"])

    def test_speakable_is_quick_on_hostile_input(self):
        r = self.run_js("""
          update(); menu.run(); hear("go send"); tick(1300); await flush();
          const inputs = ["a1-".repeat(33000), "# a" + " ".repeat(100000) + "b", "a-".repeat(50000), "![a](".repeat(20000),
                          "**a ".repeat(25000), "__a ".repeat(25000), "a/".repeat(50000), "[a](".repeat(25000),
                          "`a".repeat(50000), "\\\\(".repeat(50000), "\\\\[".repeat(50000), "$a".repeat(50000), "/a".repeat(50000)];
          const times = [];
          for (const t of inputs) { const t0 = performance.now(); update({}, stop(t)); times.push(performance.now() - t0); finish(); }
          return Math.max(...times);""")
        self.assertLess(r, 300)

    def test_finals_repeated_by_the_browser_are_added_once(self):
        r = self.run_js("""
          update(); menu.run();
          const rec = recs[recs.length - 1], fin = t => Object.assign([{transcript: t}], {isFinal: true});
          rec.onresult({resultIndex: 0, results: [fin("hello")]});
          rec.onresult({resultIndex: 0, results: [fin("hello"), fin("hello world")]});   // Chrome on Android
          rec.onresult({resultIndex: 0, results: [fin("hello"), fin("hello world"), fin(" send")]});
          tick(1300); await flush();
          return sent;""")
        self.assertEqual(r, ["hello world"])

    def test_waiting_for_a_reply_that_wont_come_listens_again(self):
        r = self.run_js("""
          update(); menu.run(); hear("/compact send"); tick(1300); await flush();
          update(); const waiting = bar().className;
          tick(5000); update();
          return {waiting, now: bar().className};""")
        self.assertEqual(r, {"waiting": "voicebar wait", "now": "voicebar listen"})

    def test_clear_drops_a_pending_send_for_good(self):
        r = self.run_js("""
          update(); menu.run();
          hear("delete everything send");
          bar().kids[2].kids.find(b => b.textContent === "Clear").onclick();
          hear("and fix the tests send"); tick(1300); await flush();
          return sent;""")
        self.assertEqual(r, ["and fix the tests"])

    def test_only_whole_repeated_words_are_dropped(self):
        r = self.run_js("""
          update(); menu.run();
          const rec = recs[recs.length - 1], fin = t => Object.assign([{transcript: t}], {isFinal: true});
          rec.onresult({resultIndex: 0, results: [fin("no")]});
          rec.onresult({resultIndex: 0, results: [fin("no"), fin("nothing else")]});
          rec.onresult({resultIndex: 0, results: [fin("no"), fin("nothing else"), fin("nothing else")]});
          rec.onresult({resultIndex: 0, results: [fin("no"), fin("nothing else"), fin("nothing else"), fin(" send")]});
          tick(1300); await flush();
          return sent;""")
        self.assertEqual(r, ["no nothing else nothing else"])

    def test_needs_https_and_ends_with_another_session(self):
        r = self.run_js("""
          update(); menu.run(); const was = !bar().hidden;
          for (const f of on.route) f("s2");
          return {was, now: !bar().hidden, listening: recs.some(r => r.live), when: [menu.o.when(null), menu.o.when(state)]};""")
        self.assertEqual(r, {"was": True, "now": False, "listening": False, "when": [False, True]})
        insecure = self.HARNESS.replace("window.isSecureContext = true;", "window.isSecureContext = false;")
        with mock.patch.object(self, "HARNESS", insecure):
            r = self.run_js("menu.run(); return {said, recs: recs.length};")
        self.assertIn("HTTPS", r["said"][0])
        self.assertEqual(r["recs"], 0)

if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
