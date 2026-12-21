"""Sending a session's page only what changed: grovylib/delta.py, and index.html's fetchDetail()/mergeDetail() in node."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules)
from grovylib import delta


def detail(events, prompts=(), name="a"):
    return {"session": {"name": name}, "events": [{"id": i, "v": v} for i, v in events],
            "prompts": [{"id": i, "v": v} for i, v in prompts], "side": []}


class TestDelta(unittest.TestCase):
    def setUp(self):
        delta._seen.clear()

    def test_changed_added_and_trimmed(self):
        tag = delta.answer(detail([(1, "a"), (2, "b"), (3, "c")], [("p", "queued")]), "")["tag"]
        d = delta.answer(detail([(1, "a"), (3, "C"), (4, "d")], [("p", "submitted")]), tag)   # 2 was trimmed
        self.assertEqual([e["id"] for e in d["events"]], [3, 4])
        self.assertEqual(d["prompts"], [{"id": "p", "v": "submitted"}])
        self.assertEqual(d["delta"], {"events": [1, 3, 4], "prompts": ["p"]})
        self.assertEqual(d["side"], [])

    def test_another_sessions_tag_is_unknown(self):
        tag = delta.answer(detail([(1, "a")]), "")["tag"]
        self.assertNotIn("delta", delta.answer(detail([(1, "a")], name="b"), tag))

    def test_the_input_is_left_alone(self):
        d = detail([(1, "a")])
        tag = delta.answer(d, "")["tag"]
        delta.answer(d, tag)
        self.assertEqual(d, detail([(1, "a")]))

    def test_repeated_ids_are_sent_whole(self):
        d = detail([(1, "a"), (1, "b")])   # only a broken peer would
        self.assertEqual(delta.answer(d, ""), d)

    def test_a_lone_surrogate_is_fine(self):
        self.assertIn("tag", delta.answer(detail([(1, "\ud800")]), ""))

    def test_memory_is_bounded_and_keeps_what_is_used(self):
        first = delta.answer(detail([(1, "a")]), "")["tag"]
        for n in range(delta.KEEP * 2):
            delta.answer(detail([(1, "other")], name=f"s{n}"), "")
            self.assertIn("delta", delta.answer(detail([(1, "a")]), first))
        self.assertEqual(len(delta._seen), delta.KEEP)

    def test_an_endless_list_is_not_remembered(self):
        """Review: the cache was bounded in answers, not in size, so a peer's 16 MB lists could keep gigabytes."""
        d = detail([(i, "") for i in range(delta.ITEMS_MAX + 1)])
        self.assertEqual(delta.answer(d, ""), d)
        self.assertEqual(len(delta._seen), 0)
        self.assertGreater(delta.ITEMS_MAX, store.HISTORY + 30)   # a real session always fits


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPageMerge(unittest.TestCase):
    """The page's side, against a scripted api()."""

    def run_js(self, body):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("let held = null;"):src.index("let renderSeq = 0;")]
        js = """const asked = []; let answers = [];
const api = async p => { asked.push(p); const a = answers.shift(); return typeof a === "function" ? a() : a; };
const E = (id, v) => ({id, v}), ids = d => d.events.map(e => e.id + e.v).join();
const eq = (a, b) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(JSON.stringify(a) + " != " + JSON.stringify(b)); };
""" + block + "(async () => {" + body + "})().catch(e => { console.error(e); process.exit(1); });"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)

    FULL = """const full = () => ({tag: "t1", session: {n: 1}, events: [E(1, "a"), E(2, "b"), E(3, "c")], prompts: [E("p", "q")]});
"""

    def test_merge(self):
        self.run_js(self.FULL + """
answers = [full(), {tag: "t2", session: {n: 2}, events: [E(3, "C"), E(4, "d")], prompts: [], delta: {events: [1, 3, 4], prompts: ["p"]}}, full()];
eq(ids(await fetchDetail("pc:a")), "1a,2b,3c");
const d = await fetchDetail("pc:a");
eq([ids(d), d.prompts, d.session, "delta" in d], ["1a,3C,4d", [E("p", "q")], {n: 2}, false]);
await fetchDetail("b");   // another session: nothing held for it
eq(asked, ["/api/sessions/pc%3Aa?have=", "/api/sessions/pc%3Aa?have=t1", "/api/sessions/b?have="]);
""")

    def test_a_missing_part_asks_for_everything(self):
        self.run_js(self.FULL + """
answers = [full(), {tag: "t2", events: [], prompts: [], delta: {events: [1, 9], prompts: []}}, full()];
await fetchDetail("a");
eq(ids(await fetchDetail("a")), "1a,2b,3c");
eq(asked[2], "/api/sessions/a?have=");
""")

    def test_an_older_hub_before_a_newer_peer_costs_one_extra_request_not_one_each_time(self):
        """Review: such a hub prefixes the ids in `prompts` but not in `delta`, so no merge ever fitted."""
        self.run_js("""
const whole = t => ({tag: t, events: [E(1, "a")], prompts: [E("pc:p", "q")]});
answers = [whole("t1"), {tag: "t2", events: [], prompts: [], delta: {events: [1], prompts: ["p"]}}, whole("t2"), whole("t3"), whole("t4")];
for (let n = 0; n < 4; n++) eq((await fetchDetail("pc:a")).prompts, [E("pc:p", "q")]);
const u = "/api/sessions/pc%3Aa?have=";
eq(asked, [u, u + "t1", u, u, u]);
unfit.clear();   // the stream reconnected: the hub may be up to date now
answers = [{tag: "t5", events: [E(1, "b")], prompts: [], delta: {events: [1], prompts: ["pc:p"]}}];
eq(ids(await fetchDetail("pc:a")), "1b");
eq(asked[5], u + "t4");
""")

    def test_what_the_page_does_with_an_answer_leaves_the_held_one_alone(self):
        self.run_js(self.FULL + """
answers = [full(), {tag: "t2", events: [], prompts: [], delta: {events: [1, 2, 3], prompts: ["p"]}}];
const d = await fetchDetail("a");
d.events = [E(0, "older")].concat(d.events);   // as renderDetail does
eq(ids(await fetchDetail("a")), "1a,2b,3c");
""")

    def test_a_failed_refetch_recovers(self):
        self.run_js(self.FULL + """
answers = [full(), {tag: "t2", events: [], prompts: [], delta: {events: [9], prompts: []}}, () => { throw new Error("down"); }, full()];
await fetchDetail("a");
let failed = ""; try { await fetchDetail("a"); } catch (e) { failed = e.message; }
eq(failed, "down");
eq(ids(await fetchDetail("a")), "1a,2b,3c");
""")

    def test_an_older_daemon_sends_no_tag(self):
        self.run_js("""
answers = [{events: [E(1, "a")], prompts: []}, {events: [E(1, "b")], prompts: []}];
await fetchDetail("a");
eq(ids(await fetchDetail("a")), "1b");
eq(asked, ["/api/sessions/a?have=", "/api/sessions/a?have="]);
""")

    def test_overlapping_answers_merge_into_what_each_built_on(self):
        self.run_js(self.FULL + """
let slow;
answers = [full(), () => new Promise(r => { slow = r; }),
           {tag: "t3", events: [E(4, "d")], prompts: [], delta: {events: [3, 4], prompts: []}}];
await fetchDetail("a");
const first = fetchDetail("a"), second = await fetchDetail("a");
eq(ids(second), "3c,4d");
slow({tag: "t2", events: [], prompts: [], delta: {events: [1, 2, 3], prompts: ["p"]}});
eq(ids(await first), "1a,2b,3c");
eq([held.tag, held.events.length], ["t2", 3]);   // the older answer landed last: still a tag with its own content
""")


if __name__ == "__main__":
    unittest.main()
