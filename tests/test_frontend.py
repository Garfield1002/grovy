"""Split out of the old test_grovy.py: the browser/node UI checks. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPaint(unittest.TestCase):
    """index.html's paint(), run in node against a minimal DOM."""
    FAKE_DOM = r"""
class Node { constructor(n) { this.n = n; this.parent = null; this.removed = 0; }
  get isConnected() { return !!this.parent; } remove() { if (this.parent) this.parent._take(this); } }
class Box extends Node { constructor() { super("box"); this.childNodes = []; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  contains(x) { return this.childNodes.includes(x); }
  _take(x) { this.childNodes.splice(this.childNodes.indexOf(x), 1); x.parent = null; x.removed++; }
  insertBefore(x, ref) { if (x.parent) x.parent._take(x);
    const i = ref ? this.childNodes.indexOf(ref) : this.childNodes.length; this.childNodes.splice(i, 0, x); x.parent = this; }
  replaceChildren(...ks) { [...this.childNodes].forEach(c => this._take(c)); ks.forEach(k => this.insertBefore(k, null)); }
  querySelectorAll() { return []; } }
globalThis.Node = Node;
const document = {activeElement: null, body: {}, createTextNode: t => new Node("text:" + t)};
"""

    def run_paint(self, body):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function paint\(box, \.\.\.kids\) \{.*?^\}", src, re.S | re.M).group(0)
        out = subprocess.run(["node", "-e", self.FAKE_DOM + fn + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_kept_node_is_never_taken_out(self):
        """A pending question card blinked: each refresh took it out of the page and back, replaying its animation."""
        r = self.run_paint("""
const box = new Box(), a = new Node("a"), card = new Node("card"), b = new Node("b"), c = new Node("c");
paint(box, a, card);
paint(box, b, card, c);          // new nodes before and after the cached card
paint(box, card);                // others go away
console.log(JSON.stringify({removed: card.removed, order: box.childNodes.map(x => x.n),
                            gone: [a, b, c].map(x => x.isConnected)}));""")
        self.assertEqual(r, {"removed": 0, "order": ["card"], "gone": [False, False, False]})

    def test_reorders_and_text(self):
        r = self.run_paint("""
const box = new Box(), a = new Node("a"), b = new Node("b");
paint(box, a, b); paint(box, b, "hi", a);
console.log(JSON.stringify(box.childNodes.map(x => x.n)));""")
        self.assertEqual(r, ["b", "text:hi", "a"])



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestStickToBottom(unittest.TestCase):
    """index.html's `stuck` (the conversation stays at the bottom as it grows), run in node with a fake window."""
    FAKE = r"""
const L = {}, jumps = []; let ro = null, view = "a";
const doc = {scrollHeight: 2000};
globalThis.innerHeight = 800; globalThis.scrollY = 1200;   // at the bottom of a 2000px page
globalThis.document = {documentElement: doc};
globalThis.addEventListener = (n, f) => { L[n] = f; };
globalThis.ResizeObserver = function (f) { ro = f; this.observe = () => {}; };
globalThis.scrollTo = (x, y) => { jumps.push(y); scrollY = Math.min(y, doc.scrollHeight - innerHeight); };
const main = {addEventListener: (n, f) => { L["main." + n] = f; }};
"""

    def run_stuck(self, body):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        block = re.search(r"^let stuck = .*?^new ResizeObserver\(.*?$", src, re.S | re.M).group(0)
        out = subprocess.run(["node", "-e", self.FAKE + block + "\n" + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_follows_growth_until_scrolled_up_and_again_once_back(self):
        r = self.run_stuck("""
const out = {};
doc.scrollHeight = 2600; ro(); out.followed = jumps.splice(0);                  // grew while at the bottom: follows
scrollY = 1800 - 100; L.scroll(); doc.scrollHeight = 3000; ro(); out.small = jumps.splice(0);   // 100px up: still stuck
scrollY = 1000; L.scroll(); doc.scrollHeight = 3400; ro(); out.up = jumps.splice(0);          // read up: left alone
scrollY = 3400 - 800 - 50; L.scroll(); doc.scrollHeight = 3800; ro(); out.back = jumps.splice(0);  // back near the bottom
console.log(JSON.stringify(out));""")
        self.assertEqual(r, {"followed": [2600], "small": [3000], "up": [], "back": [3800]})

    def test_growth_right_after_a_tap_is_not_followed(self):
        """Tapping 'show all N lines' near the bottom must not throw the page to the end of the expanded text."""
        r = self.run_stuck("""
L["main.click"](); doc.scrollHeight = 2600; ro();    // a tap expanded something: stay put
console.log(JSON.stringify(jumps));""")
        self.assertEqual(r, [])

    def test_growth_between_our_own_scroll_and_its_event_does_not_unstick(self):
        """A late-laid-out widget or picture landing after scrollTo(bottom) but before its scroll event made the page
        look "not at the bottom" (more than 160px away), so the event unstuck it and the page stopped following."""
        r = self.run_stuck("""
doc.scrollHeight = 2600; ro();                       // we scrolled to the bottom (1800) ...
doc.scrollHeight = 3200;                             // ... a picture then lays out, 600px taller, before the scroll event
L.scroll(); ro();                                    // the event arrives: not "at the bottom", but it was not the reader
console.log(JSON.stringify(jumps));""")
        self.assertEqual(r, [2600, 3200])

    def test_opening_a_session_sticks_again(self):
        """Scrolling up the session list (or a conversation) left `stuck` off; the next session opened short, with no scroll
        event to turn it back on, then never followed its own growth."""
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        route = re.search(r"^function route\(\) \{.*?^\}", src, re.S | re.M).group(0)
        self.assertRegex(route, r"first = true; stuck = true;")


class TestDialogCloseButton(unittest.TestCase):
    """On a wide screen the ✕ sits over the dialog's top-right corner: a message (ask, say) must keep clear of it, as
    the heading does (found in a real browser: a long confirm question ran under the ✕)."""
    def test_messages_keep_clear_of_the_close_button(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(src.count('h("p", {class: "sm", style: "margin:4px 0 16px;white-space:pre-line"}, msg)'), 2)   # ask and say
        wide = src[src.index("@media (min-width: 1000px)"):]
        self.assertRegex(wide[:wide.index("\n}\n")], r"#sheet \.sm \{ margin-right:\d+px !important;")


class TestRunBox(unittest.TestCase):
    """The running tool calls' box (#runbox) sits outside #main, like #typing: leaving a session must clear it, or the
    last session's "Show Bash input" stays on the session list, and a modal full-screen message box must make it inert."""
    def test_leaving_a_session_hides_it_and_full_screen_makes_it_inert(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        route = src[src.index("function route() {"):src.index("function refresh() {")]
        self.assertIn('$("runbox").classList.add("hidden"); runs = []; runClocks = []; runSig = "";', route)
        self.assertIn('$("typing"), $("runbox")]) el.inert = on;', src)

    def test_clock_line_and_badge(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        tick = src[src.index("function tick() {"):src.index("setInterval(tick, 1000);")]
        self.assertNotIn("a long command may still be running", src)   # said nothing the user could use
        self.assertNotIn("runs[0].tool", tick)                          # the badge names the tool, not the clock line
        self.assertIn('"turn " + mmss(', tick)                           # the turn's clock is always in the line
        self.assertIn('s.turn.start', src)                              # and it doesn't depend on the events held
        self.assertIn('$("tool").onclick = toggleRun;', src)            # the badge opens the input
        self.assertNotIn("Show the ${shown.length} running calls", src)  # (the old big button)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestInlineMarkdown(unittest.TestCase):
    """index.html's inline(), run in node with h() making plain [tag, ...children] lists."""
    def inline(self, *texts):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function inline\(text\) \{.*?^\}", src, re.S | re.M).group(0)
        js = ("const h = (t, a, ...k) => [t, ...k.flat()]; const math = (x, d, s) => s;\n" + fn +
              f"\nconsole.log(JSON.stringify({json.dumps(texts)}.map(inline)));")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_italic_holds_bold_and_ends_at_its_first_marker(self):
        """The user's "*test **test2** bob*" showed as an italic "test **test2" and stray asterisks; "*x* and *y*"
        was one italic run from x to y."""
        self.assertEqual(self.inline("*test **test2** bob*", "*x* and *y*", "_x_ and _y_", "snake_case_name",
                                     "**b** *i*", "`*no*`"), [
            [["em", "test ", ["strong", "test2"], " bob"]],
            [["em", "x"], " and ", ["em", "y"]],
            [["em", "x"], " and ", ["em", "y"]],
            ["snake_case_name"],
            [["strong", "b"], " ", ["em", "i"]],
            [["code", "*no*"]]])



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestTaskNotification(unittest.TestCase):
    """index.html's taskFields() and taskNotes(): a task notice's tags become fields (shown as a card, not raw XML)."""
    HEAD = "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n<summary>Agent done</summary>\n"

    def run_js(self, call, text):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fns = "".join(re.search(rf"^function {n}\(text\) \{{.*?^\}}", src, re.S | re.M).group(0) + "\n"
                      for n in ("taskNotes", "taskFields"))
        out = subprocess.run(["node", "-e", fns + f"console.log(JSON.stringify({call}({json.dumps(text)})));"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_fields(self):
        text = ("<task-notification>\n<task-id>b1</task-id>\n<output-file>/tmp/x.output</output-file>\n"
                "<status>completed</status>\n<summary>Background command \"suite\" completed</summary>\n</task-notification>")
        self.assertEqual(self.run_js("taskFields", text), {"task-id": "b1", "output-file": "/tmp/x.output", "status": "completed",
                                                            "summary": 'Background command "suite" completed'})

    def test_the_report_may_hold_tags_of_its_own(self):
        """A subagent's report that quotes <status>/<summary>/</result> must not replace the notice's own."""
        f = self.run_js("taskFields", self.HEAD + "<result>see <status>failed</status> <summary>x</summary> and </result> here</result>\n"
                        "<usage><total_tokens>9</total_tokens></usage>\n</task-notification>")
        self.assertEqual((f["status"], f["summary"]), ("completed", "Agent done"))
        self.assertEqual(f["result"], "see <status>failed</status> <summary>x</summary> and </result> here")
        self.assertEqual(f["usage"], "<total_tokens>9</total_tokens>")

    def test_a_report_cut_off_by_the_event_clip_keeps_what_was_kept(self):
        """core.clip cuts a prompt over 20000 chars, so its <result> never closes: the report must still show."""
        f = self.run_js("taskFields", self.HEAD + "<result>long <status>failed</status> report\n… [5 chars truncated]")
        self.assertEqual((f["status"], f["summary"]), ("completed", "Agent done"))
        self.assertEqual(f["result"], "long <status>failed</status> report\n… [5 chars truncated]")

    def test_several_notices_in_one_prompt_are_split(self):
        two = self.HEAD + "</task-notification>\n" + self.HEAD.replace("a1", "a2") + "</task-notification>\nRead the output file."
        notes = self.run_js("taskNotes", two)
        self.assertEqual([self.run_js("taskFields", n)["task-id"] for n in notes], ["a1", "a2"])
        self.assertEqual(len(self.run_js("taskNotes", self.HEAD + "</task-notification>")), 1)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestUpdateBadge(unittest.TestCase):
    """An out-of-date session shows it: a "!" on its card (and on ⋯, by the same needsUpdate). An ended one
    gets Resume."""

    def test_card_badge(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        fns = "".join(re.search(rx, src, re.S | re.M).group(0) + "\n" for rx in (
            r"^const needsUpdate = .*?;$", r"^function sessCard\(.*?^\}"))
        js = """
const h = (t, a, ...c) => ({t, cls: a.class, c}), sv = h, LABEL = {}, view = null;
const nameNode = n => [n], isSessionPinned = () => false, marksOf = () => [], ago = () => "", cardWhere = () => [], dotClass = () => "dot";
""" + fns + """
const has = n => !!n && typeof n === "object" && (n.cls === "upd" || (n.c || []).some(has));
const out = [];
for (const s of [{state: "idle", outdated: true}, {state: "idle", outdated: false}, {state: "exited", outdated: true}])
  out.push([has(sessCard({name: "a", ...s})), needsUpdate(s)]);
console.log(JSON.stringify(out));"""
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [[True, True], [False, False], [False, False]])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestMachineAddressing(unittest.TestCase):
    """index.html api() names a machine for a plugin route in an X-Grovy-Machine header (a plugin's own `peer` stays
    theirs) and for grovy's own routes with peer=; isNoPlugin() also reads a bare "not found" from an api-0 graft."""

    def run_js(self, body):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        fns = (re.search(r"^async function api\(.*?^\}", src, re.S | re.M).group(0) + "\n"
               + re.search(r"^const isNoPlugin = .*?;\n", src, re.S | re.M).group(0))
        js = ("const reqId=()=>'r';let machineList=[{name:'old',api:0},{name:'new',api:2}],seen=[];"
              "const fetch=async(p,o)=>{seen.push([p,o.headers['X-Grovy-Machine']||null,o.body||null]);return {ok:true,json:async()=>({})};};"
              + fns + "(async()=>{" + body + "console.log(JSON.stringify(seen));})();")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_plugin_routes_use_the_header_and_leave_peer_alone(self):
        seen = self.run_js("""
await api('/api/x/git/log?peer=alice', undefined, {machine: 'pc'});
await api('/api/x/git/do', {peer: 'alice'}, {machine: 'pc'});
await api('/api/projects', undefined, {machine: 'pc'});
await api('/api/model', {a: 1}, {machine: 'pc'});
await api('/api/x/git/log');""")
        self.assertEqual(seen, [["/api/x/git/log?peer=alice", "pc", None],
                                ["/api/x/git/do", "pc", '{"peer":"alice"}'],
                                ["/api/projects?peer=pc", None, None],
                                ["/api/model", None, '{"a":1,"peer":"pc"}'],
                                ["/api/x/git/log", None, None]])

    def test_not_found_means_no_plugin_only_from_an_api_0_graft(self):
        r = self.run_js("""
const nf = new Error('old: not found'), code = Object.assign(new Error('x'), {code: 'no-plugin'});
seen = [isNoPlugin(nf, 'old'), isNoPlugin(nf, 'new'), isNoPlugin(nf, null), isNoPlugin(nf), isNoPlugin(code, 'new'), isNoPlugin(code, null)];""")
        self.assertEqual(r, [True, False, False, False, True, True])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestCrossSessionMessage(unittest.TestCase):
    """index.html machineNode(): another session's <cross-session-message> is a card headed by who sent it, not raw XML."""

    def card(self, text):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        fns = re.search(r"^function machineNode.*?^\}", src, re.S | re.M).group(0) + "\n" + re.search(r"^const MACHINE = .*$", src, re.M).group(0)
        js = ("const h=(t,a,...c)=>({t,a,c,append(...x){this.c.push(...x)}}),md=x=>x,press=()=>({}),copyQuiet=()=>0,quoteInto=()=>0;" + fns +
              f"const t={json.dumps(text)};console.log(JSON.stringify([MACHINE.test(t), machineNode('cross-session-message', t)]));")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        ok, node = json.loads(out.stdout)
        self.assertTrue(ok)
        return node

    def test_card(self):
        node = self.card('<cross-session-message from="uds:/x.sock" from-name="trunk-only-3e" from-mode="prompting">\nHello <b>there</b>\n</cross-session-message>')
        self.assertEqual(node["c"][0]["c"], ["\u2709 Message from trunk-only-3e"])
        self.assertEqual(node["c"][1]["c"], ["Hello <b>there</b>"])
        self.assertEqual(node["c"][2]["c"], ["Show message"])

    def test_sender_falls_back_and_only_whole_attribute_names_count(self):
        self.assertEqual(self.card('<cross-session-message from="uds:/x.sock">\nhi\n</cross-session-message>')["c"][0]["c"],
                         ["\u2709 Message from uds:/x.sock"])
        self.assertEqual(self.card("<cross-session-message>\nhi\n</cross-session-message>")["c"][0]["c"],
                         ["\u2709 Message from another session"])
        self.assertEqual(self.card('<cross-session-message reply-from="x" from-name="b">\nhi\n</cross-session-message>')["c"][0]["c"],
                         ["\u2709 Message from b"])
        self.assertEqual(self.card('<cross-session-message reply-from="x">\nhi\n</cross-session-message>')["c"][0]["c"],
                         ["\u2709 Message from another session"])

    def test_text_before_a_report_marker_is_kept(self):
        node = self.card('<cross-session-message from-name="b">\nsee: The report follows: later\n</cross-session-message>')
        self.assertEqual(node["c"][1]["c"], ["see: The report follows: later"])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestRichBox(unittest.TestCase):
    """The message box's markdown-as-you-type (index.html richSegs), run in node."""
    def segs(self, *texts):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        code = re.search(r"^const RICH_INLINE = .*?^function richBox", src, re.S | re.M).group(0)[:-len("function richBox")]
        js = code + f"\nconsole.log(JSON.stringify({json.dumps(texts)}.map(richSegs)));"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_pieces_join_back_to_the_text_exactly(self):
        """A caret offset must mean the same before and after a re-render: nothing added, nothing dropped."""
        texts = ["", "plain", "Can you **fix** the `bug`?", "*test **test2** bob*", "> q *i*\n# H\n- a\n1. b",
                 "```js\ncode **no**\n```\nafter *x*", "a\n\n\nb\n", "``a`b``", "~~s~~ _u_ __b__", "2*3*4 * x *",
                 "unclosed **bold", "```\nnever closed"]
        flat = lambda ps: "".join(p if isinstance(p, str) else flat(p["k"]) for p in ps)
        for t, ps in zip(texts, self.segs(*texts)):
            self.assertEqual(flat(ps), t)

    def test_markers_stay_and_style_what_they_wrap(self):
        mk = lambda m: {"c": "rt-mk", "k": [m]}
        self.assertEqual(self.segs("hi **b** `c`", "```\n**x**\n```", "> *q*"), [
            ["hi ", {"c": "rt-b", "k": [mk("**"), "b", mk("**")]}, " ", {"c": "rt-c", "k": [mk("`"), "c", mk("`")]}],
            [{"c": "rt-cb", "k": ["```"]}, "\n", {"c": "rt-cb", "k": ["**x**"]}, "\n", {"c": "rt-cb", "k": ["```"]}],
            [{"c": "rt-q", "k": [mk("> "), {"c": "rt-i", "k": [mk("*"), "q", mk("*")]}]}]])



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPickList(unittest.TestCase):
    """index.html's pickList() (the reusable searchable/sortable list behind the folder and issue pickers), in node."""
    HARNESS = r"""
function h(tag, attrs, ...kids) {
  const n = {tag, kids: kids.flat(Infinity).filter(k => k != null),
             replaceChildren(...k) { this.kids = k.flat(Infinity).filter(x => x != null); }};
  if (attrs) for (const k in attrs) n[k] = attrs[k];
  return n;
}
function findAll(n, p, out = []) { if (n && typeof n === "object") {
  if (p(n)) out.push(n); for (const k of n.kids || []) findAll(k, p, out); } return out; }
function find(n, p) { return findAll(n, p)[0] || null; }
function textOf(n) { return n == null ? "" : typeof n === "string" ? n : (n.kids || []).map(textOf).join(""); }
"""

    def run_pick(self, body):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function pickList\(\{items.*?^\}", src, re.S | re.M).group(0)
        out = subprocess.run(["node", "-e", self.HARNESS + fn + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    SETUP = """
const items = [{n: "banana", r: 1}, {n: "apple", r: 3}, {n: "cherry", r: 2}];
const picked = [];
const c = pickList({items, title: x => x.n, recent: x => x.r, selected: items[2],
                    onPick: x => picked.push(x.n)});
const list = find(c, n => n.class === "folders");
const box = find(c, n => n.tag === "input");
const alpha = find(c, n => n.tag === "button" && textOf(n) === "A–Z");
const rec = find(c, n => n.tag === "button" && textOf(n) === "Recent");
const titles = () => findAll(list, n => n.tag === "button" && (n.class || "").startsWith("item")).map(textOf);
const type = s => { box.value = s; box.oninput(); };
"""

    def test_sorts_filters_and_picks(self):
        r = self.run_pick(self.SETUP + """
const out = {};
out.recentFirst = titles();                                  // default when recent() is given: newest first
alpha.onclick(); out.alpha = titles();                       // A–Z toggle
rec.onclick(); out.recentAgain = titles();
type("a"); out.filtered = titles();                          // search is a substring match, case-insensitive
type("ZZ"); out.noMatch = textOf(list);
type(""); out.selected = find(list, n => (n.class || "").includes("sel")) && textOf(find(list, n => (n.class || "").includes("sel")));
const first = findAll(list, n => n.tag === "button" && (n.class || "").startsWith("item"))[0];
first.onclick(); out.picked = picked;
out.sortMarked = [rec.className, alpha.className];           // the active sort is marked after the pick redraw
console.log(JSON.stringify(out));""")
        self.assertEqual(r["recentFirst"], ["apple", "cherry", "banana"])
        self.assertEqual(r["alpha"], ["apple", "banana", "cherry"])
        self.assertEqual(r["recentAgain"], ["apple", "cherry", "banana"])
        self.assertEqual(r["filtered"], ["apple", "banana"])          # banana, apple contain "a"; cherry doesn't
        self.assertEqual(r["noMatch"], "No match.")
        self.assertEqual(r["selected"], "cherry")                     # selected: items[2]
        self.assertEqual(r["picked"], ["apple"])                      # first row after clearing the filter (recent sort)
        self.assertEqual(r["sortMarked"], ["sel", ""])

    def test_one_item_hides_the_bar_and_empty_shows_the_message(self):
        r = self.run_pick("""
const one = pickList({items: [{n: "solo"}], title: x => x.n, recent: x => 0});
const none = pickList({items: [], title: x => x.n, empty: "Nothing trusted yet."});
console.log(JSON.stringify({
  bar: !!find(one, n => n.class === "pickbar"),               // a 1-item list needs no search/sort bar
  rows: findAll(one, n => n.tag === "button" && (n.class || "").startsWith("item")).map(textOf),
  empty: textOf(find(none, n => n.class === "none"))}));""")
        self.assertEqual(r, {"bar": False, "rows": ["solo"], "empty": "Nothing trusted yet."})



def _png_first_pixel(path):
    """(r, g, b) of a PNG's top-left pixel: the first pixel of the first row is stored as is whatever its filter."""
    import struct
    import zlib
    data = open(path, "rb").read()
    pos, idat, ctype = 8, b"", None
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            ctype = chunk[9]
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + n
    raw = zlib.decompressobj().decompress(idat, 16)
    assert ctype in (2, 6), ctype
    return tuple(raw[1:4])



@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestRichBoxBrowser(unittest.TestCase):
    """The message box in a real browser (tests/richbox_check.js): what node can't run (the DOM, the caret)."""
    STUB = """<script>
window.fetch = async () => { const d = {sessions: [], machines: [], pages: [], events: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""

    def test_message_box(self):
        """Review of the rich box: a browser's padding <br> read as a newline (Select all + Cut left "\n", the
        paperclip hidden); the caret left inside a closing marker; Ctrl+Z/Ctrl+Y never reached it on Chrome; a
        page-set value couldn't be undone back to; Enter at the end of a long draft left the caret out of sight."""
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        check = open(os.path.join(ROOT, "tests", "richbox_check.js"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        page = page.replace("</body>", "<script>" + check + "</script></body>")
        html, png = os.path.join(d, "box.html"), os.path.join(d, "box.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write(page)
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=390,844", "--screenshot", png, "file://" + html],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")



@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestMenuBadgeBrowser(unittest.TestCase):
    """The "!" on ⋯ in a real browser, in phone-width frames: on the button's top right corner, for an outdated session
    only; the menu's Update session asks, then posts once; and it doesn't follow you out of the chat."""
    STUB = """<script>
window.sess = {name: "a-long-session-name-here", cwd: "/p", state: "idle", outdated: true, last_event: 0, tasks: [], meta: {}};
window.posts = 0;
window.fetch = async (u, o) => {
  if (String(u).includes("/restart")) { posts++; return new Promise(() => {}); }
  const d = {sessions: [sess], session: sess, now: 0, peers: [], machines: [], pages: [], events: [], prompts: [], permissions: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""
    CHECK = """<body style="margin:0"><pre id=out></pre><script>
const frames = [320, 360, 375, 390].map(w => { const f = document.createElement("iframe"); f.width = w; f.height = 500;
  f.srcdoc = PAGE; f.w = w; document.body.append(f); return f; });
const bad = [], step = fn => addEventListener("load", () => { for (const f of frames) {   // promises settle between listeners
  try { const r = fn(f.contentWindow, f.contentDocument, f.w); if (r) bad.push(f.w + ": " + r); } catch (e) { bad.push(f.w + ": " + e); } } });
const shown = d => !d.getElementById("menuupd").classList.contains("hidden");
step((w, d) => { w.eval('location.hash = "#/s/" + sess.name; route(); renderDetail(view)');
  for (let i = 0; i < 2; i++) { const s = d.createElement("span"); s.style.cssText = "width:36px;height:36px"; d.getElementById("slot-header").append(s); } });
step((w, d, width) => { w.document.getElementById("live").classList.toggle("on", width < 360);
  const r = d.getElementById("menu").getBoundingClientRect(), b = d.getElementById("menuupd").getBoundingClientRect();
  return !shown(d) ? "no badge" : b.right > width ? "badge off screen: " + b.right
    : b.left < r.left + r.width / 2 || b.bottom > r.top + r.height / 2 ? "badge not on the top right corner" : ""; });
const tapUpdate = d => { d.getElementById("menu").click(); const first = d.querySelector("#sheetbody .item");
  if (!/^Update session/.test(first.textContent)) throw "not the first item: " + first.textContent; first.click(); };
step((w, d) => { tapUpdate(d); const b = d.querySelector("#sheetbody .btn.allow"); if (!b) return "didn't ask"; b.click(); });
step((w, d) => { tapUpdate(d); return w.posts !== 1 ? "posts: " + w.posts : d.querySelector("#sheetbody .btn.allow")
  && !d.getElementById("sheet").classList.contains("hidden") ? "asked again while updating" : ""; });
step((w, d) => { w.eval('sess.outdated = false; renderDetail(view)'); });
step((w, d) => { const r = shown(d) ? "still there once updated" : ""; w.eval('sess.outdated = true; renderDetail(view)'); return r; });
step((w, d) => { const r = shown(d) ? "" : "not back"; w.eval('location.hash = "#/"; route()'); return r || (shown(d) ? "followed out of the chat" : ""); });
addEventListener("load", () => { document.body.style.background = bad.length ? "#f00" : "#0f0"; document.getElementById("out").textContent = bad.join("\\n"); });
</script></body>"""

    def test_badge(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        html, png = os.path.join(d, "upd.html"), os.path.join(d, "upd.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write("<!doctype html><meta charset=utf-8>" + self.CHECK.replace("PAGE", json.dumps(page).replace("</", "<\\/").replace("<!--", "<\\!--"), 1))
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=1600,600", "--screenshot", png, "file://" + html], capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        if os.environ.get("KEEP_SHOT"):
            shutil.copy(png, os.environ["KEEP_SHOT"])
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")


@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestAccountSheetBrowser(unittest.TestCase):
    """New session with a second Claude account, in a real browser: each account's folders, and starting in one it
    doesn't trust asks first, for exactly what was asked about."""
    STUB = """<script>
window.posts = [];
window.fetch = async (u, o) => {
  u = String(u); let d = {sessions: [], now: 0, peers: [], pages: [], events: [], prompts: [], permissions: [], commands: []}, status = 200;
  if (u.startsWith("/api/projects")) d = {projects: ["/p/app", ...(u.includes("profile=work") ? ["/p/only-work"] : [])].map(path => ({path, recent: 1}))};
  else if (u.startsWith("/api/model")) d = {model: null, choices: [], profiles: ["work"]};
  else if (u.startsWith("/api/conversations")) d = {conversations: [{id: "c1", title: "Old talk", messages: 2, mtime: 1, open_in: null, first: "hi"}]};
  else if (u === "/api/sessions" && o && o.method === "POST") { const b = JSON.parse(o.body); posts.push(b);
    if (!b.trust) { status = 428; d = {error: "The Claude account 'work' doesn't trust /p/app yet.", code: "untrusted", folder: "/p/app"}; } if (window.hold) await new Promise(r => { window.go = r; }); }
  return {ok: status === 200, status, headers: new Headers({"content-type": "application/json"}), json: async () => d, text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""
    CHECK = """<body style="margin:0"><pre id=out></pre><script>
const frames = [360, 390, 1100].map(w => { const f = document.createElement("iframe"); f.width = w; f.height = 844;
  f.srcdoc = PAGE; f.w = w; document.body.append(f); return f; });
const bad = [], step = fn => addEventListener("load", () => { for (const f of frames) {   // promises settle between listeners
  try { const r = fn(f.contentWindow, f.contentDocument, f.w); if (r) bad.push(f.w + ": " + r); } catch (e) { bad.push(f.w + ": " + e); } } });
const btn = (d, t) => [...d.querySelectorAll("#sheetbody button")].find(b => b.textContent.startsWith(t));
const need = (d, t) => { const b = btn(d, t); if (!b) throw "no button: " + t; return b; };
const account = (w, d, v) => { const s = d.querySelector('[aria-label="Claude account"]'); s.value = v; s.dispatchEvent(new w.Event("change")); };
const nameBox = d => d.querySelector('#sheetbody input[placeholder^="name"]');
step(w => { w.eval("newSession()"); });
step((w, d) => btn(d, "only-work") ? "another account's folder is offered" : account(w, d, "work"));
step((w, d) => { need(d, "only-work").click(); });
step((w, d) => need(d, "Start fresh").disabled ? "can't start" : account(w, d, ""));
step((w, d) => need(d, "Start fresh").disabled ? account(w, d, "work") : "kept a folder this account doesn't offer");
step((w, d) => { need(d, "app").click(); });
step((w, d) => { need(d, "Start fresh").click(); });
step((w, d) => { w.eval('ext.steps.push(() => new Promise(r => { window.stepDone = r; }))'); need(d, "app").click(); });   // a slow step (Worktrees)
step((w, d) => account(w, d, ""));                                       // ...another account chosen meanwhile
step((w, d) => { w.stepDone([w.document.createTextNode("LATE STEP")]); });
step((w, d) => { w.eval("ext.steps.pop()"); const s = d.querySelector('[aria-label="Claude account"]');
  if (!s || s.value !== "") return "the late step replaced the choice"; account(w, d, "work"); });
step((w, d) => { w.hold = true; need(d, "Start fresh").click(); });   // the sheet can't change under a request
step((w, d) => { const ask = d.querySelector("#sheetbody .toggle input"); ask.click(); if (ask.checked || btn(d, "Trust it")) return "changed under the request"; w.hold = false; w.go(); });
step((w, d) => { need(d, "Trust it and start"); account(w, d, ""); if (btn(d, "Trust it")) return "the question outlived the account"; w.posts.length = 0; });
step((w, d) => account(w, d, "work"));
step((w, d) => { need(d, "Start fresh").click(); });
step((w, d) => { need(d, "Trust it and start"); if (w.posts.length !== 1 || w.posts[0].trust) return "posted " + JSON.stringify(w.posts);
  const n = nameBox(d); n.value = "other"; n.dispatchEvent(new w.Event("input"));
  if (btn(d, "Trust it")) return "the question outlived a change"; need(d, "Start fresh").click(); });
step((w, d) => { need(d, "Trust it and start"); d.querySelector("#sheetbody .toggle input").click();
  if (btn(d, "Trust it")) return "the question outlived Ask before running tools"; need(d, "Start fresh").click(); });
step((w, d) => { need(d, "Trust it and start"); if (!w.posts.at(-1).ask) return "ask not sent"; need(d, "SDK").click();
  if (btn(d, "Trust it")) return "the question outlived Runs as"; });
step((w, d) => { need(d, "Old talk").click(); });
step((w, d) => { need(d, "Continue").click(); });
step((w, d, width) => { const r = need(d, "Trust it and start").getBoundingClientRect(); if (r.right > width || r.width < 40) return "button off screen"; });
if (location.hash !== "#asked") {
  step((w, d) => { need(d, "Trust it and start").click(); });
  step((w, d) => { const b = w.posts.at(-1); return b.trust === "/p/app" && b.profile === "work" && b.path === "/p/app" && b.resume === "c1" && b.ask === true && w.posts.length === 5 ? "" : JSON.stringify(w.posts); });
}
addEventListener("load", () => { document.body.style.background = bad.length ? "#f00" : "#0f0"; document.getElementById("out").textContent = bad.join("\\n"); });
</script></body>"""

    def test_account_sheet(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        html, png = os.path.join(d, "acc.html"), os.path.join(d, "acc.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write("<!doctype html><meta charset=utf-8>" + self.CHECK.replace("PAGE", json.dumps(page).replace("</", "<\\/").replace("<!--", "<\\!--"), 1))
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=1900,900", "--screenshot", png, "file://" + html + os.environ.get("SHOT_HASH", "")],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        if os.environ.get("KEEP_SHOT"):
            shutil.copy(png, os.environ["KEEP_SHOT"])
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")


@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestPaletteBrowser(unittest.TestCase):
    """The command palette (tests/palette_check.js) in a real browser: Ctrl+K opens it, typing filters the commands,
    the keyboard moves and runs them. The menu reorganization that added it put New session/issue/project on the ＋
    button and grovy's settings on ⋯; this guards the shared command descriptors the palette draws from."""
    STUB = """<script>
window.fetch = async () => { const d = {sessions: [{name: "alpha", cwd: "/home/u/proj", state: "idle"}],
    now: Date.now() / 1000, peers: [], machines: [], pages: [{id: "p1", title: "Notes", version: 1, updated: 0}],
    events: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
// headless Firefox has no fine pointer: claim one, so the keyboard-only parts (the ＋ menu's key hints) are drawn
const _mm = matchMedia.bind(window);
window.matchMedia = q => q.includes("pointer") ? {matches: true, addEventListener() {}, addListener() {}} : _mm(q);
</script>"""
    # a where:"new" item (belongs on the ＋ button) and a where:"both" item (session + home menus, not ＋)
    EXT = """<script>grovy.extension("rtest", g => {
  g.menu("Startable", () => { window.startedByKey = (window.startedByKey || 0) + 1; }, {where: "new", key: "Alt+J"});
  g.menu("Dual", () => {}, {where: "both"});
});</script>"""

    def test_palette(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        check = open(os.path.join(ROOT, "tests", "palette_check.js"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        page = page.replace("</body>", self.EXT + "<script>" + check + "</script></body>")
        html, png = os.path.join(d, "pal.html"), os.path.join(d, "pal.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write(page)
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=390,844", "--screenshot", png, "file://" + html],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")



@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestReportBrowser(unittest.TestCase):
    """The filed-issue message (tests/report_check.js) in a real browser: reportParts splits the note, the screenshot
    path and the capture viewport out of a Report-filed first message, and the inline screenshot's box is reserved
    from that viewport so loading it doesn't reflow the bubble (which would slide paint off what it pointed at)."""
    STUB = """<script>
window.fetch = async () => { const d = {sessions: [], machines: [], pages: [], events: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""

    def test_report_message(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        check = open(os.path.join(ROOT, "tests", "report_check.js"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        page = page.replace("</body>", "<script>" + check + "</script></body>")
        html, png = os.path.join(d, "report.html"), os.path.join(d, "report.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write(page)
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=390,844", "--screenshot", png, "file://" + html],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")


@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestReportCaptureBrowser(unittest.TestCase):
    """The report screenshot (extensions/report.js clonePage, via tests/report_capture_check.js) in a real browser.
    The clone is rasterized in an <svg><foreignObject>, where CSS animations restart at their 0% keyframe — so a
    just-opened sheet (animation:popin, from{opacity:0}) was captured invisible over an undimmed page. clonePage now
    injects a <style id="report-still"> freezing animations; this guards that the serialized clone carries it."""
    STUB = """<script>
window.fetch = async () => { const d = {sessions: [], machines: [], pages: [], events: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""

    def test_capture_freezes_animations(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        report = open(os.path.join(ROOT, "extensions", "report.js"), encoding="utf-8").read()
        check = open(os.path.join(ROOT, "tests", "report_capture_check.js"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        page = page.replace("</body>", "<script>" + report + "</script><script>" + check + "</script></body>")
        html, png = os.path.join(d, "cap.html"), os.path.join(d, "cap.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write(page)
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=390,844", "--screenshot", png, "file://" + html],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")


@slow
@unittest.skipUnless(shutil.which("firefox"), "firefox not installed")
class TestGoalBarBrowser(unittest.TestCase):
    """The active-goal banner on a wide screen (tests/goalbar_check.js), in a real browser at 1200px. There the
    header is just the pill/steps/menu cluster floating over the top-right corner of the banner, so the banner must
    keep its goal text and its Clear button out from under that cluster. Regression: the banner spanned the full
    width, so the goal ran under the pill and the Clear button was hidden behind the cluster entirely."""
    STUB = """<script>
window.fetch = async () => { const d = {sessions: [], machines: [], pages: [], events: [], commands: []};
  return {ok: true, status: 200, headers: new Headers({"content-type": "application/json"}), json: async () => d,
          text: async () => JSON.stringify(d)}; };
window.EventSource = function () { this.close = () => {}; };
</script>"""

    def test_banner_clears_the_floating_controls(self):
        d = tempfile.mkdtemp(dir=TMP)
        page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        check = open(os.path.join(ROOT, "tests", "goalbar_check.js"), encoding="utf-8").read()
        page = page.replace("<head>", "<head>" + self.STUB, 1).replace("</style>", "*{animation:none!important}</style>", 1)
        page = page.replace("</body>", "<script>" + check + "</script></body>")
        html, png = os.path.join(d, "goal.html"), os.path.join(d, "goal.png")
        with open(html, "w", encoding="utf-8") as f:
            f.write(page)
        os.makedirs(os.path.join(d, "profile"))
        subprocess.run(["firefox", "--headless", "--no-remote", "--profile", os.path.join(d, "profile"),
                        "--window-size=1200,844", "--screenshot", png, "file://" + html],
                       capture_output=True, timeout=120)
        self.assertTrue(os.path.exists(png), "firefox made no screenshot")
        r, g, b = _png_first_pixel(png)
        self.assertTrue(g > 200 and r < 60, f"checks failed (pixel {r},{g},{b}): open {html} in a browser to see which")


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPaletteScore(unittest.TestCase):
    """index.html's palScore(), run in node: a substring match beats a loose subsequence, an earlier hit beats a
    later one, no match is null, and an empty query matches everything (keeps the menu order)."""
    def score(self, q, label, section="", sub=""):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function palScore\(.*?^\}", src, re.S | re.M).group(0)
        body = "const it={label:%s,section:%s,sub:%s}; console.log(JSON.stringify(palScore(%s, it)));" % (
            json.dumps(label), json.dumps(section), json.dumps(sub), json.dumps(q))
        out = subprocess.run(["node", "-e", fn + "\n" + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_ranking(self):
        self.assertEqual(self.score("", "New session"), 0)                 # empty query: everything matches, order kept
        self.assertIsNone(self.score("zzz", "New session"))                # no match at all
        sub = self.score("nss", "New session")                            # n-e-w s-e-s... subsequence only
        self.assertEqual(sub, 1)
        self.assertGreater(self.score("new", "New session"), sub)          # a real substring beats a subsequence
        self.assertGreater(self.score("new", "a new session"), 0)
        self.assertGreater(self.score("new", "New session"), self.score("new", "a new session"))  # earlier is better
        self.assertGreater(self.score("grovy", "Theme", "grovy"), 0)       # the section counts toward a match too



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestLinksExtension(unittest.TestCase):
    """extensions/links.js, run in node on a minimal DOM: what a reply's links become."""
    HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; this.parent = null;
    this.cls = new Set((attrs.class || "").split(" ").filter(Boolean));
    this.classList = {add: c => this.cls.add(c), contains: c => this.cls.has(c)}; }
  get children() { return this.kids.filter(k => k instanceof El); }
  get textContent() { return this.kids.map(k => typeof k === "string" ? k : k.textContent).join(""); }
  getAttribute(k) { return this.attrs[k] ?? null; } setAttribute(k, v) { this.attrs[k] = String(v); }
  set title(v) { this.attrs.title = v; }
  append(...ks) { for (const k of ks) { if (k instanceof El) k.parent = this; this.kids.push(k); } }
  prepend(k) { if (k instanceof El) k.parent = this; this.kids.unshift(k); }
  replaceChildren(...ks) { this.kids = []; this.append(...ks); }
  replaceWith(x) { const p = this.parent; p.kids[p.kids.indexOf(this)] = x; x.parent = p; }
  matches(sel) { return sel.split(",").some(s => { s = s.trim();
    const [, tag, cls] = /^([a-z]*)(?:\.([\w-]+))?/.exec(s); return (!tag || tag === this.tag) && (!cls || this.cls.has(cls)); }); }
  closest(sel) { for (let e = this; e; e = e.parent) if (e.matches(sel)) return e; return null; }
  querySelectorAll(sel) { const out = [], walk = e => { for (const k of e.children) {
      if (sel === "a[href]" ? k.tag === "a" && "href" in k.attrs : k.tag === sel) out.push(k); walk(k); } };
    walk(this); return out; } }
const document = {createElementNS: (ns, tag) => new El(tag)};
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat().filter(k => k != null)); return e; };
let hook;
const grovy = {h, css() {}, on: (name, fn) => { hook = fn; }, extension: (name, setup) => setup(grovy)};
const md = h("div", {class: "md"});
const link = (href, text) => h("a", {href, target: "_blank", rel: "noopener noreferrer"}, text ?? href);
"""

    def run_links(self, body):
        with open(os.path.join(ROOT, "extensions", "links.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", self.HARNESS + src + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_a_shortened_address_still_quotes_and_copies_in_full(self):
        """Review: the short form replaced the link's text, so Quote (innerText) and copying a selection handed on
        "github.com/o/r/blob/main/s…/file.py#L120": no scheme, a literal "…". (Checked here on the DOM's text; that
        it stays inline for innerText is test_the_full_address_stays_inline.)"""
        url = "https://github.com/owner/repo/blob/main/src/very/long/path/to/the/file.py#L120"
        r = self.run_links("""
const a = link(%s), named = link("https://docs.python.org/3/", "the docs"), c = h("code", {}, "https://www.example.com/x");
md.append(a, named, c); hook(md);
const ls = a.querySelectorAll("span").find(s => s.cls.has("ls"));
const c2 = md.querySelectorAll("a[href]")[2];
console.log(JSON.stringify({text: a.textContent, host: ls.attrs["data-host"], path: ls.attrs["data-path"],
  named: named.textContent, namedBare: named.cls.has("bare"), code: c2.textContent, codeHost:
  c2.querySelectorAll("span").find(s => s.cls.has("ls")).attrs["data-host"]}));""" % json.dumps(url))
        self.assertEqual(r["text"], url)                         # what Quote and a copied selection read
        self.assertEqual(r["host"], "github.com")                # what is drawn
        self.assertEqual(r["path"], "/owner/repo/blob/main/sr…the/file.py#L120")
        self.assertEqual((r["named"], r["namedBare"]), ("the docs", False))   # a named link keeps its words
        self.assertEqual((r["code"], r["codeHost"]), ("https://www.example.com/x", "example.com"))

    def test_the_full_address_stays_inline(self):
        """Second review: the hidden full address was position:absolute, a block, and innerText (what Quote reads)
        put line breaks around it: Quote split "See <link> for details." into three quoted lines."""
        with open(os.path.join(ROOT, "extensions", "links.js"), encoding="utf-8") as f:
            rule = re.search(r"a\.lk \.lf \{([^}]*)\}", f.read()).group(1)
        self.assertNotIn("position:absolute", rule)
        self.assertIn("display:inline-block", rule)

    def test_short_form_reads_like_the_address(self):
        r = self.run_links("""
const out = {};
for (const u of ["https://fr.wikipedia.org/wiki/%C3%89t%C3%A9", "https://www.com/", "https://good.com@evil.com/"]) {
  const a = link(u); md.append(a); hook(md);
  const ls = a.querySelectorAll("span").find(s => s.cls.has("ls")); out[u] = ls.attrs["data-host"] + ls.attrs["data-path"]; }
console.log(JSON.stringify(out));""")
        self.assertEqual(r["https://fr.wikipedia.org/wiki/%C3%89t%C3%A9"], "fr.wikipedia.org/wiki/Été")
        self.assertEqual(r["https://www.com/"], "www.com")          # only a "www." before a real domain goes
        self.assertEqual(r["https://good.com@evil.com/"], "evil.com")   # the host it really goes to



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestIssuesExtension(unittest.TestCase):
    """extensions/issues.js, run in node on a minimal DOM: the New issue form builds on the shared prompt-input
    component (grovy.promptBox) and starts the issue from it. The component itself is exercised in a real browser
    by TestRichBoxBrowser; here a stub stands in for it, so this checks only the form's wiring to the contract."""
    HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; this.value = ""; }
  append(...ks) { for (const k of ks) if (k != null) this.kids.push(k); }
  replaceChildren(...ks) { this.kids = []; this.append(...ks); }
  focus() {} click() { const f = this.onclick || this.attrs.onclick; if (f) f(); }   // onclick set as a property or via h(attrs)
  querySelectorAll(sel) { const out = [], walk = e => { for (const k of e.kids) if (k instanceof El) {
      if (k.tag === sel) out.push(k); walk(k); } }; walk(this); return out; } }
const document = {createElement: t => new El(t), createElementNS: (ns, t) => new El(t)};
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat()); return e; };
globalThis.location = {hash: ""};
globalThis.addEventListener = () => {};
globalThis.matchMedia = q => ({matches: wideScreen});   // a test flips wideScreen to put New issue on one sheet
let wideScreen = false, defMachine = null;
const fetched = [];
globalThis.fetch = url => { fetched.push(url); return Promise.resolve({ok: true, json: () => Promise.resolve({path: "/tmp/at/z.txt", size: 5})}); };
let newIssue = null, pbOpts = null, pb = null, pickOpts = null;
const keys = [];   // every grovy.key(combo, fn, opts) the extension registers
const slotEl = new El("div");   // grovy.slot("composer"): where the finish/review bar is appended
const onHandlers = {};   // grovy.on(name, fn): the update/route handlers the extension registers
const drafts = [];   // each grovy.draft(text): what the Review button puts in the message box
const apiCalls = [], sheets = [];   // sheets: each grovy.sheet(...) render, so a test can see which step is shown
const btnLabels = kids => { const out = [], txt = e => e.kids.map(k => typeof k === "string" ? k : k instanceof El ? txt(k) : "").join("");
  const walk = n => { if (!(n instanceof El)) return; if (n.tag === "button") out.push(txt(n)); n.kids.forEach(walk); };
  kids.forEach(walk); return out; };
const grovy = {h, css() {}, say() {}, closeSheet() {}, draft(t) { drafts.push(t); }, ask: async () => true,
  slot() { return slotEl; }, on(name, fn) { (onHandlers[name] ||= []).push(fn); },
  // grovy.menu's key: index.html binds it to the item (browser-tested in palette_check.js); grovy.key for any other
  menu(label, fn, opts = {}) { if (label === "New issue") newIssue = fn; if (opts.key) keys.push({combo: opts.key, fn, opts: {label}}); },
  key(combo, fn, opts) { keys.push({combo, fn, opts}); },
  trunkOnly: false, machines: () => [{name: null, local: true}], defaultMachine: () => defMachine, machineBar: () => null,
  picker(opts) { pickOpts = opts; return new El("div"); },   // main's searchable project list
  sheet(...kids) { sheets.push(kids.flat().filter(k => k != null)); },
  api(path, body, opts) { apiCalls.push([path, body, opts]);
    return Promise.resolve(path === "/api/issues/projects"
      ? {projects: [{path: "/repo", base: "main"}]} : {queued: true, name: "issue-x"}); },
  promptBox(opts) {   // the real component (index.html) is browser-tested; this stub honours the same contract
    pbOpts = opts; pb = {el: new El("div"), input: {value: ""}, _atts: [], _busy: false,
      hasBusy() { return pb._busy; }, attachments() { return pb._atts; },
      outgoingText() { return [pb.input.value.trim(), pb._atts.map(a => "Attached: " + a.path).join("\n")].filter(Boolean).join("\n\n"); },
      setAttachments(l) { pb._atts = l || []; }, clearAll() { pb.input.value = ""; pb._atts = []; }, focus() {}};
    return pb; },
  extension(name, setup) { setup(grovy); }};
"""

    def run_issues(self, body):
        with open(os.path.join(ROOT, "extensions", "issues.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", self.HARNESS + src + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_new_issue_runs_on_the_chosen_machine(self):
        """On a gateway (or a trunk with a machine picked) the project list, the attachment upload and the issue itself
        all name that machine, and the staged file's thumbnail is read from it."""
        r = self.run_issues(r"""
(async () => {
  defMachine = "pc";
  await newIssue();
  pb.input.value = "fix it"; pbOpts.onInput();
  await pbOpts.upload({name: "a b.png"});
  const thumb = pbOpts.thumb("/x/issue-ab12/20240101-0000-aa-a.png");
  pbOpts.onSubmit();
  await new Promise(r => setTimeout(r, 0));
  console.log(JSON.stringify({calls: apiCalls.map(c => [c[0], c[2]]), fetched, thumb}));
})();""")
        self.assertEqual(r["calls"], [["/api/issues/projects", {"machine": "pc"}], ["/api/issues", {"machine": "pc"}]])
        self.assertEqual(r["fetched"], ["/api/issues/attachments?peer=pc"])
        self.assertEqual(r["thumb"], "/api/attachments/pc%3Aissue-ab12/20240101-0000-aa-a.png")

    def test_a_local_issue_reads_its_thumbnail_here_even_while_a_peers_session_is_open(self):
        """The thumbnail follows the issue's machine, not the viewed session's (attUrl would prefix the viewed pc:)."""
        r = self.run_issues(r"""
(async () => {
  defMachine = null;
  await newIssue();
  console.log(JSON.stringify({thumb: pbOpts.thumb ? pbOpts.thumb("/x/issue-ab12/a.png") : null}));
})();""")
        self.assertEqual(r["thumb"], "/api/attachments/issue-ab12/a.png")

    def test_new_issue_starts_from_the_prompt_box(self):
        """The form uses grovy.promptBox, Start is gated on it, Ctrl/Cmd+Enter (the box's onSubmit) starts the issue,
        and the issue text is the box's outgoingText — so attachments ride along as "Attached:" lines, exactly as a
        sent message composes them. Regression: the form was a bare <textarea> with none of this."""
        r = self.run_issues(r"""
(async () => {
  await newIssue();
  const post = () => apiCalls.filter(c => c[0] === "/api/issues").map(c => c[1].text);
  const usesBox = !!(pbOpts && pb);
  // empty: Start disabled; Ctrl+Enter (onSubmit) does nothing
  pbOpts.onSubmit();
  const startedEmpty = post().length;
  // type: onInput re-validates and enables Start
  pb.input.value = "fix the thing"; pbOpts.onInput();
  // attach a file: it rides along in the composed text
  pb.setAttachments([{path: "/tmp/at/z.txt", name: "z.txt", size: 5}]); pbOpts.onAttachments();
  pbOpts.onSubmit();   // Ctrl/Cmd+Enter
  await new Promise(r => setTimeout(r, 0));
  console.log(JSON.stringify({usesBox, startedEmpty, texts: post()}));
})();""")
        self.assertTrue(r["usesBox"], "the New issue form doesn't use grovy.promptBox")
        self.assertEqual(r["startedEmpty"], 0)                     # nothing typed: Ctrl+Enter must not start
        self.assertEqual(len(r["texts"]), 1)                       # typed then Ctrl+Enter: one issue
        self.assertEqual(r["texts"][0], "fix the thing\n\nAttached: /tmp/at/z.txt")   # words + attachment, like a message

    def test_new_issue_is_two_steps_when_there_is_a_choice_of_project(self):
        """The form doesn't cram the project picker and the text box onto one screen (it overflowed a phone). With more
        than one project it's two steps: first pick (a Next button, no text box), then describe (the box and Start).
        With one project there's nothing to pick, so the issue step opens straight away. Regression: it was one sheet."""
        r = self.run_issues(r"""
(async () => {
  // more than one project: the first screen is the project step — Next, and no Start / text box yet
  grovy.api = () => Promise.resolve({projects: [{path: "/a/one", base: "main"}, {path: "/a/two", base: "main"}]});
  await newIssue();
  const step1 = sheets[sheets.length - 1], l1 = btnLabels(step1);
  const hasBox1 = step1.some(k => k === pb.el);
  // pick a project and tap Next: now the issue step — the text box and Start, not Next
  pickOpts.onPick({path: "/a/two", base: "main"});
  l1.includes("Next"); step1.forEach(function f(k){ if (k instanceof El && k.tag === "button" && btnLabels([k])[0] === "Next") k.click(); else if (k instanceof El) k.kids.forEach(f); });
  const step2 = sheets[sheets.length - 1], l2 = btnLabels(step2);
  const hasBox2 = step2.some(k => k === pb.el);
  // one project: no pick step, the issue step is first
  sheets.length = 0;
  grovy.api = () => Promise.resolve({projects: [{path: "/solo", base: "main"}]});
  await newIssue();
  const solo = btnLabels(sheets[sheets.length - 1]);
  console.log(JSON.stringify({l1, hasBox1, l2, hasBox2, solo}));
})();""")
        self.assertIn("Next", r["l1"])                 # step 1 advances with Next…
        self.assertNotIn("Start", r["l1"])             # …and doesn't start the issue
        self.assertFalse(r["hasBox1"])                 # the text box isn't on the project step
        self.assertIn("Start", r["l2"])                # step 2 is the issue step: Start…
        self.assertNotIn("Next", r["l2"])              # …no Next here
        self.assertTrue(r["hasBox2"])                  # and the text box is on it
        self.assertEqual(r["solo"], ["Start"])         # one project: straight to the issue step, no Next

    def test_new_issue_is_one_sheet_on_a_wide_screen(self):
        """On a wide screen (a PC) there's room for the project picker and the text box together, so even with several
        projects New issue is a single sheet: no Next (the project picker and Start on the same sheet), and the text
        box is there from the start. Regression: it was always two steps, which a PC has no need for."""
        r = self.run_issues(r"""
(async () => {
  wideScreen = true;   // a PC
  grovy.api = () => Promise.resolve({projects: [{path: "/a/one", base: "main"}, {path: "/a/two", base: "main"}]});
  await newIssue();
  const only = sheets[sheets.length - 1], labels = btnLabels(only);
  const hasBox = only.some(k => k === pb.el), hasPicker = !!pickOpts;
  // one sheet, not two: picking a project doesn't open a second sheet
  const sheetsBefore = sheets.length;
  pickOpts.onPick({path: "/a/two", base: "main"});
  const sheetsAfter = sheets.length;
  wideScreen = false;
  console.log(JSON.stringify({labels, hasBox, hasPicker, sheetsBefore, sheetsAfter}));
})();""")
        self.assertIn("Start", r["labels"])            # the issue starts right from this sheet…
        self.assertNotIn("Next", r["labels"])          # …there's no project step to advance from
        self.assertTrue(r["hasBox"])                   # the text box is on the one sheet
        self.assertTrue(r["hasPicker"])                # so is the project picker
        self.assertEqual(r["sheetsAfter"], r["sheetsBefore"])   # picking a project stays on the same sheet

    def test_new_issue_has_a_keyboard_shortcut(self):
        """New issue is bound to Alt+N (grovy.menu's key), opening the very same form as the ＋ menu, so it's reachable from
        the keyboard and listed under Settings → Keyboard shortcuts. Regression: it was only on the ＋ menu."""
        r = self.run_issues(r"""
(async () => {
  const k = keys.find(k => k.combo === "Alt+N");
  // the shortcut runs the same handler the ＋ menu does, and opens the form
  let opened = false;
  if (k) { await k.fn(); opened = sheets.length > 0; }
  console.log(JSON.stringify({bound: !!k, sameAsMenu: !!k && k.fn === newIssue, label: k && k.opts && k.opts.label, opened}));
})();""")
        self.assertTrue(r["bound"])            # Alt+N is registered
        self.assertTrue(r["sameAsMenu"])       # it runs the same handler as ＋ → New issue
        self.assertEqual(r["label"], "New issue")   # and is named in the shortcuts list
        self.assertTrue(r["opened"])           # invoking it opens the New issue form

    def test_finish_review_bar_shows_when_an_issue_answer_looks_done(self):
        """Above the message box, issues.js shows a Review + Finish-issue bar — but only in an issue session whose last
        answer (s.activity) reads like it's wrapped up. Review drafts an adversarial-review prompt naming the base;
        Finish opens the same finish sheet the ⋯ menu does. A plain (non-issue) session never shows it."""
        r = self.run_issues(r"""
(async () => {
  const bar = slotEl.kids.find(k => k.attrs.class && k.attrs.class.includes("iss-bar"));
  const labels = () => btnLabels([bar]);
  const fire = s => onHandlers.update.forEach(fn => fn(s));
  const issue = (activity, extra = {}) => ({name: "issue-x", accepts_input: true, activity,
    issue: {branch: "issue-x", base: "main", root: "/repo"}, ...extra});
  // not an issue: never shown, whatever the answer says
  fire({name: "s1", accepts_input: true, activity: "all done here", issue: null});
  const nonIssue = bar.hidden;
  // an issue, but the answer doesn't read as finished: still hidden
  fire(issue("I updated the parser and added a test."));
  const midway = bar.hidden;
  // an issue whose answer reads as done: shown, with both buttons
  fire(issue("Done — committed the fix on this branch."));
  const doneHidden = bar.hidden, doneLabels = labels();
  // Review drafts the adversarial-review prompt (naming the base branch); it doesn't send
  bar.kids.find(b => btnLabels([b])[0] === "Review").click();
  // Finish opens the finish sheet (reads the issue state, then renders) — the same path as the menu item
  grovy.api = (path, body) => { apiCalls.push([path, body]); return Promise.resolve({branch: "issue-x",
    base: "main", ahead: 1, behind: 0, commits: ["abc fix"], dirty: [], tip: "abc"}); };
  bar.kids.find(b => btnLabels([b])[0] === "Finish issue").click();
  await new Promise(r => setTimeout(r, 0));
  // while Claude is working again (not accepting input) the bar hides, even on a done-looking answer
  fire(issue("Done.", {accepts_input: false}));
  const busyHidden = bar.hidden;
  const finishApi = apiCalls.some(c => c[0] === "/api/issues/issue-x");
  console.log(JSON.stringify({nonIssue, midway, doneHidden, doneLabels, drafts, busyHidden, finishApi,
    sawFinishSheet: sheets.length > 0}));
})();""")
        self.assertTrue(r["nonIssue"])                 # a plain session never gets the bar
        self.assertTrue(r["midway"])                   # an in-progress answer doesn't trigger it
        self.assertFalse(r["doneHidden"])              # a "done"-looking answer shows it
        self.assertEqual(r["doneLabels"], ["Review", "Finish issue"])
        self.assertEqual(len(r["drafts"]), 1)          # Review drafts once (the user sends it), nothing auto-sent
        self.assertIn("adversarial", r["drafts"][0])
        self.assertIn("main", r["drafts"][0])          # the prompt names the base branch to review against
        self.assertTrue(r["finishApi"])                # Finish reads the issue state, like ⋯ → Finish issue
        self.assertTrue(r["sawFinishSheet"])           # and opens the finish sheet
        self.assertTrue(r["busyHidden"])               # hidden again once Claude is no longer idle



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestHelpExtension(unittest.TestCase):
    """extensions/help.js, run in node on a minimal DOM: a ⚙ → Help item that opens a reading pane teaching the issue
    pipeline. Regression: nothing in the UI walked a new user through New issue → commit → Finish issue."""
    HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; }
  append(...ks) { for (const k of ks) if (k != null) this.kids.push(k); } }
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat()); return e; };
const text = n => n instanceof El ? n.kids.map(text).join("") : (typeof n === "string" ? n : "");
let menuItem = null;   // the grovy.menu(…) Help registers
const sheets = [];     // each grovy.sheet(...) render and whether it was a reading pane
const grovy = {h, css() {}, md: s => h("div", {}, s),   // the real markdown render is tested elsewhere; keep the source text
  menu(label, run, opts) { menuItem = {label, run, opts}; },
  sheet(...kids) { let pane = false;
    if (kids[0] && typeof kids[0] === "object" && !(kids[0] instanceof El) && !Array.isArray(kids[0])) pane = !!kids.shift().pane;
    sheets.push({pane, kids: kids.flat().filter(k => k != null)}); },
  extension(name, setup, opts) { grovy._about = opts && opts.about; setup(grovy); }};
const btnLabels = kids => { const out = [], walk = n => { if (!(n instanceof El)) return;
  if (n.tag === "button") out.push(text(n)); n.kids.forEach(walk); }; kids.forEach(walk); return out; };
"""

    def run_help(self, body):
        with open(os.path.join(ROOT, "extensions", "help.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", self.HARNESS + src + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_help_lives_in_settings_and_teaches_the_issue_loop(self):
        """Help is a ⚙ → Help item (where:"home"); opening it shows a reading pane whose text names each step of the
        loop — New issue (and Alt+N), Finish issue, and the Alt+R report — so the whole pipeline is one tap away."""
        r = self.run_help(r"""
menuItem.run();   // ⚙ → Help
const pane = sheets[sheets.length - 1];
const body = pane.kids.map(text).join(" ");
console.log(JSON.stringify({
  label: menuItem.label, where: menuItem.opts && menuItem.opts.where, about: grovy._about,
  pane: pane.pane, body}));""")
        self.assertEqual(r["label"], "Help")
        self.assertEqual(r["where"], "home")           # in ⚙ Settings, reachable from the home screen
        self.assertTrue(r["about"])                    # it has an ⚙ → Extensions about line
        self.assertTrue(r["pane"])                     # a reading pane, not a cramped dialog
        for phrase in ("New issue", "Alt+N", "Finish issue", "Alt+R"):
            self.assertIn(phrase, r["body"], f"the help text doesn't mention {phrase!r}")


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPermNode(unittest.TestCase):
    """index.html's permNode(), run in node with stubs. Regression: `note` was declared only inside the PERM_RENDER branch,
    so the generic Allow/Deny card (no renderer, a truncated input, or a renderer that throws) threw ReferenceError and
    took the whole session page down ("offline")."""
    HARNESS = r"""
class El { constructor(tag, attrs, kids) { this.tag = tag; this.attrs = attrs || {}; this.kids = kids; this.disabled = false; }
  set textContent(t) { this.kids = [t]; } }
const h = (tag, attrs, ...kids) => new El(tag, attrs, kids.flat());
const text = n => n instanceof El ? n.kids.map(text).join("") : (typeof n === "string" ? n : "");
const all = (n, out = []) => { if (n instanceof El) { out.push(n); n.kids.forEach(k => all(k, out)); } return out; };
const PERM_RENDER = Object.create(null), errors = [];
const waitingNote = () => {}, api = async () => ({}), refresh = () => {}, copyQuiet = () => {}, press = () => ({}),
  toolBody = () => [], vis = s => "VIS[" + s + "]", questionNode = () => { throw new Error("not a question"); },
  showError = e => errors.push(e.message);
"""

    def run_perm(self, body):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function permNode\(p\) \{.*?^\}", src, re.S | re.M).group(0)
        out = subprocess.run(["node", "-e", self.HARNESS + fn + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_generic_card_when_no_renderer_the_input_is_truncated_or_the_renderer_throws(self):
        r = self.run_perm(r"""
const labels = n => all(n).filter(x => x.tag === "button").map(text);
const cards = {};
cards.none = permNode({id: "a", tool_name: "Bash", status: "pending", tool_input: {command: "ls"}});
PERM_RENDER.Plan = () => h("div", {}, "custom");
cards.truncated = permNode({id: "b", tool_name: "Plan", status: "pending", truncated: true, tool_input: {}});
PERM_RENDER.Boom = () => { throw new Error("bad plan"); };
cards.threw = permNode({id: "c", tool_name: "Boom", status: "pending", tool_input: {}});
cards.custom = permNode({id: "d", tool_name: "Plan", status: "pending", tool_input: {}});
console.log(JSON.stringify({buttons: Object.fromEntries(Object.entries(cards).map(([k, v]) => [k, labels(v)])),
  note: text(cards.truncated).includes("Too large"), custom: text(cards.custom), errors}));""")
        for k in ("none", "truncated", "threw"):
            self.assertEqual(r["buttons"][k], ["Deny", "Allow once"], k)       # the generic card, drawn
        self.assertTrue(r["note"])                                              # truncated: the refusal note shows
        self.assertEqual(r["custom"], "custom")                                 # a working renderer still wins
        self.assertEqual(len(r["errors"]), 1)                                   # only the throwing one is reported

    def test_the_why_line_goes_through_vis_and_is_absent_without_one(self):
        r = self.run_perm(r"""
const base = {id: "a", tool_name: "Bash", status: "pending", tool_input: {command: "ls"}};
console.log(JSON.stringify({with: text(permNode({...base, why: "Path: /etc/x"})), without: text(permNode(base))}));""")
        self.assertIn("VIS[Why: Path: /etc/x]", r["with"])   # an invisible/bidi character in a path can't hide in it
        self.assertNotIn("Why", r["without"])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestQuoteHook(unittest.TestCase):
    """index.html's quoteInto(): an extension's grovy.on("quote") may take a quote (then the message box is left alone)."""

    def run_quote(self, body):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function quoteInto\(.*?^\}", src, re.S | re.M).group(0)
        harness = r"""
const QUOTE_MAX = 1000, calls = [];
const input = {value: "", setSelectionRange() {}, focus() {}, classList: {remove() {}, add() {}}, offsetWidth: 0};
const draftKey = () => "k", autosize = () => {}, picker = () => {};
const getSelection = () => ({removeAllRanges() {}});
const ext = {on: {quote: []}};
const runExt = (what, fn, ...a) => fn(...a);
"""
        out = subprocess.run(["node", "-e", harness + fn + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_an_extension_can_take_a_selection_quote(self):
        r = self.run_quote(r"""
quoteInto("a\nb", "Claude");                                    // nobody takes it: the message box
const plain = input.value;
input.value = "";
ext.on.quote.push((q, info) => { calls.push([q, info.text, info.who, info.from]); return info.from === "card"; });
quoteInto("use a queue", "Claude", "card");                     // taken
const taken = input.value;
quoteInto("whole reply", "Claude");                             // not from the card: the message box again
console.log(JSON.stringify({plain, taken, after: input.value, calls}));""")
        self.assertEqual(r["plain"], "> Claude:\n> a\n> b\n\n")
        self.assertEqual(r["taken"], "")                                   # the draft was left alone
        self.assertEqual(r["after"], "> Claude:\n> whole reply\n\n")
        self.assertEqual(r["calls"][0], ["> Claude:\n> use a queue\n\n", "use a queue", "Claude", "card"])
        self.assertIn("quote: []", open(os.path.join(ROOT, "index.html"), encoding="utf-8").read())   # grovy.on knows it


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPlanMode(unittest.TestCase):
    """extensions/plan-mode.js, run in node on a minimal DOM: the ExitPlanMode card."""
    HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; this.hidden = attrs.hidden !== undefined; this.value = ""; }
  append(...ks) { for (const k of ks) if (k != null) this.kids.push(k); } focus() {}
  set textContent(t) { this.kids = [t]; } }
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat()); return e; };
const text = n => n instanceof El ? n.kids.map(text).join("") : (typeof n === "string" ? n : "");
const click = n => (n.onclick || n.attrs.onclick)();
const find = (n, tag, label) => { if (!(n instanceof El)) return null; if (n.tag === tag && text(n).includes(label)) return n;
  for (const k of n.kids) { const r = find(k, tag, label); if (r) return r; } return null; };
let render = null, quoteHook = null;
El.prototype.setSelectionRange = function () {};
const grovy = {h, css() {}, md: s => h("div", {}, s), permission(t, fn) { grovy.tool = t; render = fn; },
  on(name, fn) { if (name === "quote") quoteHook = fn; },
  extension(name, setup) { setup(grovy); }};
"""
    def run_js(self, body):
        with open(os.path.join(ROOT, "extensions", "plan-mode.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", self.HARNESS + src + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_a_quote_selected_in_the_plan_goes_into_its_reject_box(self):
        """Just the selected text, quoted (no "Claude:" line), in the plan card's reject box, which it opens."""
        r = self.run_js(r"""
const nodes = render({tool_input: {plan: "# Do it"}}, {decide() {}, choose() {}, deciding: false});
const card = h("div", {}, ...nodes);
card.querySelector = sel => find(card, "textarea", "");
card.closest = () => card;
const fb = find(card, "textarea", "");
const q = (text, from = card) => quoteHook("> Claude:\n> " + text + "\n\n", {text, who: "Claude", from});
const hiddenAtFirst = fb.hidden;
const took = q("use a queue");
const first = fb.value;
q("and a retry\ntwice");
const both = fb.value;
const other = q("x", {querySelector: () => null});          // some other message
fb.value = "x".repeat(1990);
q("y".repeat(500));
const len = fb.value.length;
fb.disabled = true;                                          // a decision is on its way
const busy = q("z");
console.log(JSON.stringify({hiddenAtFirst, hiddenNow: fb.hidden, took, first, both, other, busy, len,
  label: text(find(card, "button", "feedback"))}));""")
        self.assertTrue(r["hiddenAtFirst"])
        self.assertFalse(r["hiddenNow"])                                  # quoting opened the reject box
        self.assertTrue(r["took"])
        self.assertEqual(r["first"], "> use a queue\n\n")                 # no "Claude:" line
        self.assertEqual(r["both"], "> use a queue\n\n> and a retry\n> twice\n\n")
        self.assertFalse(r["other"])                                      # not the plan: left to the message box
        self.assertFalse(r["busy"])                                       # being sent: left to the message box
        self.assertLessEqual(r["len"], 2000)                              # never more than the daemon keeps
        self.assertIn("feedback", r["label"])

    def test_plan_card_approves_and_rejects_with_feedback(self):
        r = self.run_js(r"""
const calls = [];
const chose = [];
const nodes = render({tool_input: {plan: "# Do it"}}, {decide: (...a) => calls.push(a), choose: c => chose.push(c), deciding: false});
const card = h("div", {}, ...nodes);
click(find(card, "button", "auto mode")); click(find(card, "button", "review edits"));
const rej = find(card, "button", "Reject");
click(rej);                                // first tap opens the feedback box, sends nothing
const sent = calls.length;
find(card, "textarea", "").value = "use a queue";
click(find(card, "button", "feedback"));
let err = null; try { render({tool_input: {}}, {}); } catch (e) { err = e.message; }
console.log(JSON.stringify({tool: grovy.tool, plan: text(card).includes("# Do it"), calls, chose, sent, err}));""")
        self.assertEqual(r["tool"], "ExitPlanMode")
        self.assertTrue(r["plan"])
        self.assertEqual(r["sent"], 0)                                   # the first Reject tap only opens the feedback box
        self.assertEqual(r["calls"], [["deny", "use a queue"]])
        self.assertEqual(r["chose"], ["auto", "manual"])
        self.assertTrue(r["err"])                                        # no plan: throws, the generic card shows


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestMath(unittest.TestCase):
    """LaTeX in replies: index.html's inline() finds it, extensions/math.js draws it as MathML (run in node, fake DOM)."""
    HARNESS = r"""
class El { constructor(tag) { this.tag = this.localName = tag; this.attrs = {}; this.kids = []; }
  setAttribute(k, v) { this.attrs[k] = String(v); } addEventListener() {}
  set className(v) { this.attrs.class = v; }
  append(...ks) { for (const k of ks) this.kids.push(typeof k === "string" ? {text: k} : k); }
  get textContent() { return this.kids.map(k => k.text ?? k.textContent).join(""); } }
const document = {createElement: t => new El(t), createElementNS: (ns, t) => new El(t)};
globalThis.Node = El;
const ser = k => typeof k === "string" ? k : k.text != null ? k.text : "<" + k.tag +
  Object.entries(k.attrs).map(([a, v]) => ` ${a}="${v}"`).join("") + ">" + k.kids.map(ser).join("") + "</" + k.tag + ">";
let booted = false;
const fnArg = f => f;
"""

    def run_js(self, body, with_math=True):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        fns = [re.search(r"^function %s\(.*?^\}" % n, src, re.S | re.M).group(0) for n in ("h", "inline", "math")]
        js = self.HARNESS + "let MATH = null;\n" + "\n".join(fns) + "\n"
        if with_math:
            js += "const grovy = {css() {}, math(r) { MATH = r; }, extension(n, setup) { setup(grovy); }};\n"
            with open(os.path.join(ROOT, "extensions", "math.js"), encoding="utf-8") as f:
                js += f.read() + "\n"
        js += "const tex = (t, d) => ser(MATH(t, d)), line = t => inline(t).map(ser).join(\"\");\n"
        js += "const err = t => { try { MATH(t); return null; } catch (e) { return e.message; } };\n"
        out = subprocess.run(["node", "-e", js + "console.log(JSON.stringify((() => {" + body + "})()));"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_finds_math_but_not_money_or_variables(self):
        r = self.run_js("""return ["$x^2$ grows", "costs $5 and $10", "$PATH:$HOME", "from $5-$10", "`$x$`",
                                   "\\\\(a\\\\) and \\\\[b\\\\]", "so $$a$$ here", "a$b$", "$ x $"].map(line);""")
        self.assertTrue(r[0].startswith("<math><mrow><msup><mi>x</mi><mn>2</mn></msup></mrow></math>"), r[0])
        self.assertEqual(r[1:4], ["costs $5 and $10", "$PATH:$HOME", "from $5-$10"])
        self.assertEqual(r[4], "<code>$x$</code>")
        self.assertEqual(r[5], '<math><mrow><mi>a</mi></mrow></math> and <math display="block"><mrow><mi>b</mi></mrow></math>')
        self.assertIn('<math display="block">', r[6])
        self.assertEqual(r[7:], ["a$b$", "$ x $"])

    def test_math_wins_over_emphasis_inside_it(self):
        """$a_1 * b_2$ must not turn into italics: the math starts first, so it takes the whole span."""
        r = self.run_js("""return [line("$a_1 * b_2$ and *c*"), line("**bold $x$**")];""")
        self.assertNotIn("<em>", r[0].split("</math>")[0])
        self.assertIn("<em>c</em>", r[0])
        self.assertTrue(r[1].startswith("<strong>bold <math>"), r[1])

    def test_without_the_extension_math_shows_as_written(self):
        r = self.run_js("""return line("area $\\\\pi r^2$ ok");""", with_math=False)
        self.assertEqual(r, "area $\\pi r^2$ ok")

    def test_tex_it_cannot_read_shows_as_code(self):
        r = self.run_js("""return [line("$\\\\frac{a}$"), line("${x$")];""")
        self.assertTrue(all(x.startswith('<code class="mathx" title="Not drawn: ') for x in r), r)
        self.assertTrue(r[0].endswith(">$\\frac{a}$</code>"), r[0])

    def test_fractions_roots_scripts(self):
        r = self.run_js("""return [tex("\\\\frac{a}{b}"), tex("\\\\sqrt[3]{x}"), tex("x_i^2"), tex("f'(x)"), tex("\\\\frac12")];""")
        self.assertEqual(r[0], "<math><mrow><mfrac><mrow><mi>a</mi></mrow><mrow><mi>b</mi></mrow></mfrac></mrow></math>")
        self.assertEqual(r[1], "<math><mrow><mroot><mrow><mi>x</mi></mrow><mrow><mi>3</mi></mrow></mroot></mrow></math>"
                         .replace("<mi>3</mi>", "<mn>3</mn>"))
        self.assertIn("<msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup>", r[2])
        self.assertIn("<msup><mi>f</mi><mo>′</mo></msup>", r[3])
        self.assertIn("<mfrac><mn>1</mn><mn>2</mn></mfrac>", r[4])

    def test_limits_go_under_in_display_only(self):
        r = self.run_js("""return [tex("\\\\sum_{i=1}^n i", false), tex("\\\\sum_{i=1}^n i", true),
                                   tex("\\\\lim_{x \\\\to 0} f", true), tex("\\\\int_0^1 x", true)];""")
        self.assertIn("<msubsup><mo>∑</mo>", r[0])
        self.assertIn("<munderover><mo>∑</mo>", r[1])
        self.assertIn("<munder><mi>lim</mi>", r[2])
        self.assertIn("<msubsup><mo>∫</mo>", r[3])

    def test_symbols_fonts_and_text(self):
        r = self.run_js("""return [tex("\\\\alpha \\\\le \\\\Omega"), tex("\\\\mathbb{R}^n \\\\mathcal{L} \\\\mathbf{v}"),
                                   tex("\\\\text{if } x"), tex("\\\\sin x"), tex("a \\\\not= b")];""")
        self.assertEqual(r[0], '<math><mrow><mi>α</mi><mo>≤</mo><mi mathvariant="normal">Ω</mi></mrow></math>')
        self.assertIn("ℝ", r[1]); self.assertIn("ℒ", r[1]); self.assertIn("𝐯", r[1])
        self.assertIn("<mtext>if </mtext>", r[2])
        self.assertIn('<mi>sin</mi><mspace width="0.1667em"></mspace><mi>x</mi>', r[3])
        self.assertIn("<mo>≠</mo>", r[4])

    def test_delimiters_matrices_and_aligned_rows(self):
        r = self.run_js("""return [tex("\\\\left( \\\\frac{a}{b} \\\\right)"),
                                   tex("\\\\begin{pmatrix} 1 & 2 \\\\\\\\ 3 & 4 \\\\end{pmatrix}"),
                                   tex("|x| = \\\\begin{cases} x & x \\\\ge 0 \\\\\\\\ -x & \\\\text{else} \\\\end{cases}"),
                                   tex("a &= b \\\\\\\\ &= c", true)];""")
        self.assertIn('<mo stretchy="true" symmetric="true" form="prefix">(</mo>', r[0])
        self.assertEqual(r[1].count("<mtr>"), 2); self.assertEqual(r[1].count("<mtd"), 4)
        self.assertIn('<mtable class="m-cases">', r[2])
        self.assertIn('<mtable class="m-al">', r[3]); self.assertEqual(r[3].count("<mtr>"), 2)

    def test_signs_after_an_operator_are_unary(self):
        """"det A = -2" was spaced like a subtraction; "a - b" and "(a) - b" must stay binary."""
        r = self.run_js("""return [tex("x = -2"), tex("-x"), tex("a - b"), tex("(a) - b"), tex("|x - a|")];""")
        self.assertIn('<mo form="prefix">−</mo><mn>2</mn>', r[0])
        self.assertIn('<mo form="prefix">−</mo>', r[1])
        self.assertNotIn("prefix", r[2]); self.assertNotIn("prefix", r[3])
        self.assertIn('<mo stretchy="false" lspace="0" rspace="0">|</mo>', r[4])

    def test_review_fixes(self):
        """Shell text read as math; \\text showing commands; \\textbf losing spaces; \\hline in red; nested [..]."""
        r = self.run_js("""return [line("run $(pwd)/$(ls) now"), line("${HOME}/${USER}"),
            tex("\\\\operatorname*{arg\\\\,max}_x", true), tex("\\\\text{\\\\textbf{a b} costs \\\\$5}"),
            tex("\\\\textbf{hello world}"), tex("\\\\begin{array}{c|c} a & b \\\\\\\\ \\\\hline c & d \\\\end{array}"),
            tex("\\\\sqrt[\\\\sqrt[3]{2}]{x}"), tex("n! - 1"), tex("\\\\max\\\\{a\\\\}")];""")
        self.assertEqual(r[:2], ["run $(pwd)/$(ls) now", "${HOME}/${USER}"])
        self.assertIn("<munder><mi>arg max</mi>", r[2])
        self.assertIn("<mtext>a\u00a0b\u00a0costs\u00a0$5</mtext>", r[3])
        self.assertIn('<mtext style="font-weight:bold">hello\u00a0world</mtext>', r[4])
        self.assertNotIn("m-err", r[5])
        self.assertEqual(r[6].count("<mroot>"), 2)
        self.assertNotIn("prefix", r[7])
        self.assertNotIn("mspace", r[8])

    def test_display_block_keeps_trailing_punctuation(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('/^[.,;:!?]?$/.test(after)', src)

    def test_unknown_command_is_marked_and_the_rest_draws(self):
        r = self.run_js("""return tex("\\\\foo + 1");""")
        self.assertEqual(r, '<math><mrow><mtext class="m-err">\\foo</mtext><mo>+</mo><mn>1</mn></mrow></math>')

    def test_bad_input_is_refused_not_obeyed(self):
        """The TeX is Claude's (untrusted): a colour may not smuggle in CSS, and nesting can't exhaust the stack."""
        r = self.run_js("""return [err("\\\\color{red;background:url(x)} x"), err("\\\\textcolor{red}{x}"),
                                   err("{".repeat(5000) + "x" + "}".repeat(5000)), err("x".repeat(5000)),
                                   err("\\\\left( x"), err("\\\\begin{pmatrix} 1"), err("\\\\begin{evil} x \\\\end{evil}"),
                                   tex("\\\\text{<img src=x>}")];""")
        self.assertIn("colour", r[0])
        self.assertIsNone(r[1])
        self.assertIn("too long", r[2]); self.assertIn("too long", r[3])
        self.assertIn("\\right", r[4]); self.assertIn("\\end", r[5]); self.assertIn("unknown environment", r[6])
        self.assertIn("<mtext><img src=x></mtext>", r[7])

    def test_deep_nesting_within_the_length_limit(self):
        r = self.run_js("""return [err("{".repeat(1000) + "}".repeat(1000)), err("\\\\sqrt{".repeat(500) + "}".repeat(500)),
                                   err("\\\\it\\\\rm".repeat(600))];""")
        self.assertEqual(r, ["nested too deeply"] * 3)



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestServiceWorker(unittest.TestCase):
    """sw.js's push handler, run in node against a fake registration: what the phone would show."""
    HARNESS = r"""
const handlers = {}, shown = [];
let inbox = [], latest = null, wins = [];
class Note { constructor(title, o) { Object.assign(this, o, {title}); this.data = structuredClone(o.data); }
  close() { shown.splice(shown.indexOf(this), 1); } }
const self = globalThis.self = {
  addEventListener: (k, f) => { handlers[k] = f; },
  clients: {matchAll: async () => wins, claim: async () => {}},
  registration: {
    pushManager: {getSubscription: async () => ({endpoint: "https://push.example/x"})},
    getNotifications: async (o = {}) => shown.filter(n => !o.tag || n.tag === o.tag),
    showNotification: async (title, o) => {
      if (o.renotify && o.silent) throw new TypeError("renotify and silent");
      const old = shown.findIndex(n => n.tag === o.tag);
      const n = new Note(title, o); if (old >= 0) shown[old] = n; else shown.push(n);
      log.push({title, body: o.body || "", alert: !o.silent, tag: o.tag});
    }}};
globalThis.fetch = async () => { const m = inbox; inbox = []; if (m.length) latest = m[m.length - 1];
  return {ok: true, json: async () => ({messages: m, latest})}; };
const log = [];
async function push(...msgs) { inbox = msgs; let p; handlers.push({waitUntil: x => { p = x; }}); await p; }
const M = (session, kind, text) => ({session, kind, text});
"""

    def run_sw(self, body):
        with open(os.path.join(ROOT, "sw.js"), encoding="utf-8") as f:
            src = f.read()
        js = self.HARNESS + src + "\n(async () => {" + body + "\nconsole.log(JSON.stringify({log, shown: shown.map(" \
            "n => ({title: n.title, body: n.body, tag: n.tag}))}));})();"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_each_session_has_its_own_notification(self):
        """They stack in the tray; one session's later news replaces only its own."""
        r = self.run_sw("""
await push(M("a", "done", "finished: tests pass"));
await push(M("b", "done", "finished: refactor"));
await push(M("a", "done", "finished: again"));
await push(M("a", "input", "permission: Bash"));""")
        self.assertEqual([x["alert"] for x in r["log"]], [True, True, False, True])
        self.assertEqual(sorted((n["tag"], n["body"]) for n in r["shown"]),
                         [("grovy:a", "permission: Bash"), ("grovy:b", "refactor")])

    def test_nothing_shows_while_grovy_is_in_front(self):
        r = self.run_sw("""
await push(M("a", "done", "finished: x"));
wins = [{focused: true, visibilityState: "visible", url: "https://h/#/"}];
await push(M("b", "input", "permission: Bash"));""")
        self.assertEqual([n["body"] for n in r["shown"]], ["x"])   # what was there stays; nothing new shown

    def test_a_push_without_news_redraws_quietly(self):
        r = self.run_sw("""
await push(M("a", "input", "question"));
await push();""")
        self.assertEqual([x["alert"] for x in r["log"]], [True, False])
        self.assertEqual(r["shown"][0]["title"], "a needs you")



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestReportGesture(unittest.TestCase):
    """extensions/report.js's two-finger hold, run in node with fake touch events and a fake clock."""
    HARNESS = r"""
const L = {}, timers = []; let opened = 0;
globalThis.addEventListener = (t, f) => (L[t] = L[t] || []).push(f);
globalThis.removeEventListener = () => {};
globalThis.setTimeout = (f, ms) => { timers.push(f); return timers.length; };
globalThis.clearTimeout = id => { if (id) timers[id - 1] = null; };
const tick = () => { const ts = timers.splice(0); ts.forEach(f => f && f()); };
const fire = (t, pts) => (L[t] || []).forEach(f => f({touches: pts.map(([x, y]) => ({clientX: x, clientY: y}))}));
const grovy = {h: () => ({}), css: () => {}, key: () => {}, extension: (name, f) => f(grovy)};
"""

    def run_gesture(self, body):
        src = open(os.path.join(ROOT, "extensions", "report.js"), encoding="utf-8").read()
        # start() would build the overlay; count the calls instead
        src = src.replace("  function start() {", "  function start() { opened++; return;", 1)
        out = subprocess.run(["node", "-e", self.HARNESS + src + body], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return int(out.stdout)

    def test_hold_survives_finger_jitter(self):
        """Holding two fingers never opened Report on a phone: the fingers' pixel of jitter fired touchmove, which
        cancelled the hold."""
        self.assertEqual(self.run_gesture("""
fire("touchstart", [[100, 100]]); fire("touchstart", [[100, 100], [200, 100]]);
fire("touchmove", [[101, 100], [200, 102]]); fire("touchmove", [[102, 101], [199, 103]]);
tick(); console.log(opened);"""), 1)

    def test_pinch_or_lift_cancels(self):
        self.assertEqual(self.run_gesture("""
fire("touchstart", [[100, 100], [200, 100]]); fire("touchmove", [[80, 100], [220, 100]]); tick();   // a pinch
fire("touchstart", [[100, 100], [200, 100]]); fire("touchend", [[100, 100]]); tick();               // one finger up
fire("touchstart", [[100, 100], [200, 100]]); fire("touchcancel", []); tick();                     // browser took it
fire("touchstart", [[100, 100]]); tick();                                                           // one finger
console.log(opened);"""), 0)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestGithubReviewSession(unittest.TestCase):
    """extensions/github.js in a review session: Post review / Merge above the message box (once Claude is idle), each
    opening that PR's pane. Run in node on a minimal DOM. (The session's PR badge is tested in test_github_badge.py.)"""
    HARNESS = r"""
class El { constructor(tag, attrs = {}) { this.tag = tag; this.attrs = {...attrs}; this.kids = []; this.hidden = "hidden" in attrs; }
  append(...ks) { for (const k of ks) if (k != null) this.kids.push(k); }
  replaceChildren(...ks) { this.kids = []; this.append(...ks); }
  setAttribute(k, v) { this.attrs[k] = v; }
  set textContent(t) { this.kids = [String(t)]; }
  click() { this.attrs.onclick(); }
  get text() { return this.kids.map(k => typeof k === "string" ? k : k instanceof El ? k.text : "").join(""); } }
const document = {createElement: t => new El(t), createElementNS: (ns, t) => new El(t), addEventListener() {}};
const location = {hash: "", origin: "http://x", pathname: "/"};
globalThis.setInterval = () => 0; globalThis.clearInterval = () => {};   // the badge's timer must not keep node alive
const h = (tag, attrs, ...kids) => { const e = new El(tag, attrs || {}); e.append(...kids.flat()); return e; };
const slots = {header: new El("span"), composer: new El("div")}, on = {}, calls = [], sheets = [];
let session = null, cur = null, reply = {review_of: {repo: "github.com/acme/widget", number: "4"}};
let gate = null;   // a promise the next review_of answer waits on, so a test can change things mid-lookup
const grovy = {h, md: t => t, css() {}, menu() {}, tip: n => n, sheet(...k) { sheets.push(k); }, machineOf: () => null,
  isNoPlugin: e => !!e && e.code === "no-plugin",
  get session() { return session; }, get state() { return cur; }, slot: n => slots[n], on(n, fn) { (on[n] ||= []).push(fn); },
  api(path) {
    if (path.startsWith("/api/x/github/current")) return Promise.reject(new Error("no"));   // the badge: not under test here
    calls.push(path);
    if (!path.startsWith("/api/x/github/review_of")) return Promise.reject(new Error("no"));
    const r = reply, g = gate; gate = null;
    return (g || Promise.resolve()).then(() => r instanceof Error ? Promise.reject(r) : r); },
  extension(name, setup) { setup(grovy); }};
const quick = () => slots.composer.kids[0];
const go = name => { session = name; on.route.forEach(f => f(name)); };
const update = s => { cur = s; return Promise.all(on.update.map(f => f(s))); };
const tick = () => new Promise(r => setTimeout(r, 0));
let clock = 1e12; Date.now = () => clock;   // the retry pause is timed with Date.now
"""

    def run_gh(self, body):
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            src = f.read()
        out = subprocess.run(["node", "-e", self.HARNESS + src + "(async () => {" + body + "})();"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_quick_actions(self):
        r = self.run_gh(r"""
  const out = {};
  // a plain session: nothing asked, nothing shown
  go("plain"); await update({name: "plain", accepts_input: true, issue: null});
  out.plain = [quick().hidden, calls.length];
  // a review session, Claude working: no quick actions yet; asked once only
  go("review-widget-4");
  const rv = {name: "review-widget-4", accepts_input: false, issue: {tag: "github"}};
  await update(rv); await update(rv);
  out.busy = [quick().hidden, calls.length];
  // Claude idle: Post review and Merge show
  await update(Object.assign({}, rv, {accepts_input: true}));
  out.idle = [quick().hidden, quick().kids.map(b => b.text)];
  // each opens the PR of this session
  calls.length = 0;
  quick().kids[1].click();
  await new Promise(r => setTimeout(r, 0));
  out.opened = calls.slice();
  // leaving hides them; a tagged session that isn't a review shows nothing
  go("other"); reply = {review_of: null};
  await update({name: "other", accepts_input: true, issue: {tag: "github"}});
  out.other = [quick().hidden];
  console.log(JSON.stringify(out));""")
        self.assertEqual(r["plain"], [True, 0])
        self.assertEqual(r["busy"], [True, 1])
        self.assertEqual(r["idle"], [False, ["Post review", "Merge"]])
        self.assertEqual(len(r["opened"]), 1, r["opened"])
        for path in r["opened"]:
            self.assertIn("/api/x/github/pr?", path)
            self.assertIn("number=4", path)
            self.assertIn("session=review-widget-4", path)
        self.assertEqual(r["other"], [True])

    def test_lookup_races_and_failures(self):
        """Review: the buttons took Claude's state from before the lookup; a failed lookup was never retried; and an
        older plugin's "not found" for review_of switched the whole GitHub extension off for a minute."""
        r = self.run_gh(r"""
  const out = {}, rv = name => ({name, accepts_input: true, issue: {tag: "github"}});
  // Claude stops while the lookup is on its way: the buttons follow the state now
  let open; gate = new Promise(r => { open = r; });
  go("review-a"); const pending = update(Object.assign(rv("review-a"), {accepts_input: false}));
  await update(Object.assign(rv("review-a"), {accepts_input: true}));
  open(); await pending;
  out.idleDuringLookup = quick().hidden;
  // an answer arriving after you've left shows nothing in the next session
  gate = new Promise(r => { open = r; });
  go("review-b"); const late = update(rv("review-b"));
  go("plain"); cur = {name: "plain", issue: null}; open(); await late;
  out.lateShown = !quick().hidden;
  // an older plugin: "not found". Nothing shown, and the extension still works: the next PR opens through the plugin
  reply = new Error("not found");
  go("review-c"); await update(rv("review-c"));
  out.afterFailure = quick().hidden;
  reply = {review_of: {repo: "github.com/acme/widget", number: "9"}};
  await update(rv("review-c"));   // asked again only after a pause
  out.retriedAtOnce = !quick().hidden;
  clock += 30001; await update(rv("review-c"));
  out.retriedLater = !quick().hidden;
  // a failure that comes back after you've moved on doesn't hold back the next session's lookup
  reply = new Error("busy"); gate = new Promise(r => { open = r; });
  go("review-e"); const failing = update(rv("review-e"));
  reply = {review_of: {repo: "github.com/acme/widget", number: "5"}};
  go("review-f"); open(); await failing;
  await update(rv("review-f"));
  out.nextSessionAsked = !quick().hidden;
  go("review-d"); await update(rv("review-d"));
  calls.length = 0; quick().kids[0].click(); await tick();
  out.prCalled = calls.some(c => c.startsWith("/api/x/github/pr?"));
  console.log(JSON.stringify(out));""")
        self.assertFalse(r["idleDuringLookup"])
        self.assertFalse(r["lateShown"])
        self.assertTrue(r["afterFailure"])
        self.assertFalse(r["retriedAtOnce"])
        self.assertTrue(r["retriedLater"])
        self.assertTrue(r["nextSessionAsked"])
        self.assertTrue(r["prCalled"])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestGithubNumbers(unittest.TestCase):
    """extensions/github.js links #123 in Claude's replies, but not colour codes."""

    def numbers(self, text):
        with open(os.path.join(ROOT, "extensions", "github.js")) as f:
            src = f.read()
        lines = [l for l in src.splitlines() if l.lstrip().startswith(("const NUM =", "const COLOUR =", "const prNumbers ="))]
        self.assertEqual(len(lines), 3)
        js = "\n".join(lines) + "\nconsole.log(JSON.stringify(prNumbers(%s).map(m => m[2])));" % json.dumps(text)
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_pr_numbers_are_found(self):
        self.assertEqual(self.numbers("Fixed in #123, see also (#45) and #6."), ["123", "45", "6"])
        self.assertEqual(self.numbers("The background bug is #12"), ["12"])

    def test_colour_codes_are_not(self):
        self.assertEqual(self.numbers("Set the background to #333 and the border: #000000."), [])
        self.assertEqual(self.numbers("colours: #111111, #222 and #fff then #444"), [])
        self.assertEqual(self.numbers("color: #123; see #77"), ["77"])
        self.assertEqual(self.numbers("Black is #000 or #0"), [])


if __name__ == "__main__":
    unittest.main()


class TestMachineMenus(unittest.TestCase):
    """With other machines, ⚙ shows one Machines entry, not Idle timeout and Model opening the same sheet; and a
    machine offline for long (or never seen) is no longer a warning on the home screen for good."""

    def node(self, js):
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_idle_entry_only_where_it_has_a_sheet_of_its_own(self):
        src = open(os.path.join(ROOT, "extensions", "idle.js"), encoding="utf-8").read()
        r = self.node("""
let opts, machines, trunkOnly, canOpen;
const grovy = {h: () => null, machines: () => machines, canOpenMachine: () => canOpen,
  menu: (l, fn, o) => { opts = o; }, extension: (n, fn) => fn(grovy)};
Object.defineProperty(grovy, "trunkOnly", {get: () => trunkOnly});
""" + src + """
const at = (ms, t, c) => { machines = ms; trunkOnly = t; canOpen = c; return opts.when(); };
const pc = {name: "pc", local: false}, me = {name: null, local: true};
console.log(JSON.stringify([at([me], false, true), at([me, pc], false, true), at([pc], true, true),
                            at([me, pc], false, false)]));""")
        self.assertEqual(r, [True, False, False, True])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_long_offline_machines_leave_the_home_screen(self):
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        m = re.search(r"const OFFLINE_WARN = \d+;", html)
        w = re.search(r"const warnMachines = [\s\S]*?\)\);", html)
        self.assertTrue(m and w)
        r = self.node(m.group(0) + w.group(0) + """
const now = 100000, ms = [{name: "a", state: "online"}, {name: "b", state: "offline", last_seen: now - 60},
  {name: "c", state: "offline", last_seen: now - 7200}, {name: "d", state: "offline", last_seen: null},
  {name: "e", state: "stale"}, {name: "f", state: "connecting"}];
console.log(JSON.stringify(warnMachines(ms, now).map(m => m.name)));""")
        self.assertEqual(r, ["b", "e", "f"])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestFolderGroups(unittest.TestCase):
    def test_sessions_group_by_folder(self):
        """tests/folders_check.js: folderGroups gathers a folder's blocks, per machine."""
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "folders_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestContextMenuReach(unittest.TestCase):
    """index.html's ctxReaches: with a side pane open, the conversation beside it still gets grovy's right-click menu."""

    def reaches(self, *, sheet, pane, wide, inside):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = re.search(r"^function ctxReaches\(own\) \{.*?\}$", src, re.M).group(0)
        js = (f"const sheetOpen = () => {json.dumps(sheet)}, paneSheetOpen = () => {json.dumps(pane)}, "
              f"wide = {{matches: {json.dumps(wide)}}}, $ = () => ({{contains: () => {json.dumps(inside)}}});\n"
              + fn + "\nconsole.log(JSON.stringify(ctxReaches({})));")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_cases(self):
        self.assertTrue(self.reaches(sheet=False, pane=False, wide=False, inside=False))   # nothing open
        self.assertTrue(self.reaches(sheet=True, pane=True, wide=True, inside=False))      # side pane: the conversation works
        self.assertTrue(self.reaches(sheet=True, pane=True, wide=False, inside=True))      # a phone: inside the sheet only
        self.assertFalse(self.reaches(sheet=True, pane=True, wide=False, inside=False))
        self.assertFalse(self.reaches(sheet=True, pane=False, wide=True, inside=False))    # a modal sheet blocks the rest


class TestPinnedPane(unittest.TestCase):
    """index.html: a pinned pane (a PR in a tab of its own) has no ✕ and Esc leaves it be."""

    def test_pinned_pane_is_not_closable_by_the_close_button_or_escape(self):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        self.assertRegex(src, r"#sheet\.pinned #sclose \{ display:none; \}")
        self.assertRegex(src, r'if \(sheetOpen\(\)\) \{ e\.preventDefault\(\); if \(\$\("sheet"\)\.classList\.contains\("pinned"\)\) return;')
        self.assertIn('"pinned"', re.search(r"function closeSheet\(\).*", src).group(0))   # and it is let go when the sheet closes


class TestBeforeRoute(unittest.TestCase):
    def test_the_old_view_is_announced_before_its_sheet_is_closed(self):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        self.assertIn("beforeroute: []", src)
        body = re.search(r"^function route\(\) \{.*?^\}", src, re.S | re.M).group(0)
        self.assertLess(body.index('emit("beforeroute"'), body.index("closeSheet()"))
        self.assertLess(body.index('emit("beforeroute"'), body.index("view = m ? m[1] : null"))
