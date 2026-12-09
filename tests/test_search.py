"""search.find (grovylib/search.py): one query over every search provider, which any command (grovy's own or a
plugin's) becomes by declaring `search=` when it is defined. Through the public command interface (registry.call,
watches), as conformance tests."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import grants, peercmds, plugins, registry, repl  # noqa: E402

U = registry.Caller.user()
S = lambda name: registry.Caller("session", name)   # noqa: E731

# A user's own plugin, written the way examples/plugin.py says: one native provider (takes {query, limit}, answers
# {hits, more}), one adapted list command with a domain type its hits' first action names.
NOTES = r"""
import threading, time
ITEMS = ["alpha note", "beta note", "secret plan", "public plan"] + ["bulk %02d" % i for i in range(25)]
STATE = {"slow": 0, "boom": False, "extra": []}

def setup(grovy):
    @grovy.define("find", args={"query": {"type": "string"}, "limit": {"type": "integer", "default": 50}},
                  read=True, depends=["notes"], search={"kinds": ["note"]})
    def find(call):
        words = call.args["query"].lower().split()
        got = [i for i in ITEMS + STATE["extra"] if all(w in i for w in words)]
        return {"hits": [{"title": i, "snippet": "a note called " + i, "id": i,
                          "actions": [{"cmd": "notes.item.get", "args": {"item": i}}]}
                         for i in got[:call.args["limit"]]],
                "more": len(got) > call.args["limit"]}

    def resolve(v, call):
        if v not in ITEMS + STATE["extra"]:
            raise grovy.Error("not_found", "no note " + v)
        return v
    grovy.type("item", {"type": "string"}, resolve)
    grovy.define("item.get", lambda call: {"item": call.args["item"]}, args={"item": {"$ref": "notes:item"}},
                 read=True)

    def slow_hits(result, q):
        if STATE["boom"]:
            raise RuntimeError("the slow provider broke")
        time.sleep(STATE["slow"])
        return [{"title": "slow " + q.text, "kind": "note"}, {"no": "title"}]
    grovy.define("notes.slow.list", lambda call: [], read=True,
                 search={"kinds": ["note"], "args": lambda q: {}, "hits": slow_hits, "budget": 0.5})
"""


def write_plugin(folder, name, code):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w") as f:
        f.write(code)


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def drop_grants():
    try:
        os.unlink(grants.path())
    except FileNotFoundError:
        pass


class SearchCase(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = None

    def load(self, files):
        folder = tempfile.mkdtemp(dir=TMP)
        for name, code in files.items():
            write_plugin(folder, name, code)
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = plugins.Plugins(self.store, folder, builtin=False).load()
        self.store.plugins = self.host
        return sys.modules.get("grovy_plugin_notes") if "notes.py" in files else None

    def find(self, query, caller=U, **kw):
        return self.store.registry.call(self.store, "search.find", dict(query=query, **kw), caller)

    @staticmethod
    def status(res, source):
        return next((s for s in res["providers"] if s["source"] == source), None)


class TestProviders(SearchCase):
    def test_grovys_own_providers_find_sessions_and_commands(self):
        res = self.find("session list")
        hit = next(h for h in res["hits"] if h["kind"] == "command")
        self.assertEqual(hit["title"], "session.list")
        self.assertEqual(hit["actions"][0], {"label": "help", "cmd": "command.get", "args": {"name": "session.list"}})
        res = self.find("a", kinds=["session"])
        self.assertEqual([h["title"] for h in res["hits"]], ["a"])   # every word must match: "b" doesn't
        from grovylib import peercmds
        self.assertEqual(res["hits"][0]["location"], peercmds.hub_name())
        self.assertEqual({s["source"] for s in res["providers"]}, {"session.list"})   # kinds: only who gives them
        self.assertIn("command", res["kinds"])

    def test_a_plugin_becomes_a_provider_by_declaring_search_and_leaves_with_it(self):
        self.assertNotIn("note", self.find("plan")["kinds"])
        self.load({"notes.py": NOTES})
        desc = self.store.registry.call(self.store, "command.get", {"name": "notes.find"}, U)
        self.assertEqual(desc["search"]["kinds"], ["note"])
        res = self.find("plan", kinds=["note"])
        self.assertEqual({h["title"] for h in res["hits"] if h["source"] == "notes.find"}, {"secret plan", "public plan"})
        self.assertEqual(self.status(res, "notes.find")["state"], "ok")
        self.assertIn("note", res["kinds"])
        self.host.unload("notes")
        res = self.find("plan", kinds=["note"])
        self.assertEqual(res["hits"], [])
        self.assertIsNone(self.status(res, "notes.find"))
        self.assertNotIn("note", res["kinds"])

    def test_a_command_that_acts_cant_be_a_provider(self):
        reg = registry.Registry()
        with self.assertRaisesRegex(ValueError, "only looks"):
            reg.define("x.remove", lambda c: 1, destructive=True, search=True)
        with self.assertRaisesRegex(ValueError, "query"):
            reg.define("x.list", lambda c: [], read=True, search=True)   # native needs a query argument
        with self.assertRaisesRegex(ValueError, "kinds"):
            reg.define("y.list", lambda c: [], read=True, search={"kinds": ["Bad Kind"], "args": lambda q: {}})

    def test_kinds_filter_skips_other_providers_and_hits(self):
        self.load({"notes.py": NOTES})
        res = self.find("note", kind="session")   # (kind: one, for the CLI)
        self.assertTrue(all(h["kind"] == "session" for h in res["hits"]))
        self.assertIsNone(self.status(res, "notes.find"))
        res = self.find("note")
        self.assertTrue(any(h["kind"] == "note" for h in res["hits"]))


class TestIsolation(SearchCase):
    def test_a_failing_or_slow_provider_is_a_state_not_a_failure_of_the_search(self):
        mod = self.load({"notes.py": NOTES})
        mod.STATE["slow"] = 3
        t = time.monotonic()
        res = self.find("plan", kinds=["note"])
        self.assertLess(time.monotonic() - t, 2.5)   # its budget (0.5s), not its 3s
        slow = self.status(res, "notes.slow.list")
        self.assertEqual(slow["state"], "timeout")
        self.assertIn("budget", slow["error"])
        self.assertEqual(self.status(res, "notes.find")["state"], "ok")   # the others answer
        self.assertTrue(res["hits"])
        mod.STATE["slow"], mod.STATE["boom"] = 0, True
        res = self.find("plan", kinds=["note"])
        self.assertEqual(self.status(res, "notes.slow.list")["state"], "failed")
        self.assertIn("the slow provider broke", self.status(res, "notes.slow.list")["error"])
        mod.STATE["boom"] = False
        res = self.find("plan", kinds=["note"])
        self.assertEqual(self.status(res, "notes.slow.list")["state"], "ok")
        self.assertEqual(self.status(res, "notes.slow.list")["bad_hits"], 1)   # a hit without a title: counted, not shown
        self.assertIn("slow plan", [h["title"] for h in res["hits"]])


# Nine slow plugin providers (one search could hold every plugin slot, plugins.ROUTES_RUNNING) and a plain command.
SLOW = r"""
import time
def setup(grovy):
    for i in range(9):
        grovy.define("p%d.list" % i, lambda call: (time.sleep(0.4), [])[1], read=True,
                     search={"kinds": ["thing"], "args": lambda q: {}, "hits": lambda r, q: [], "budget": 4})
    grovy.define("other.get", lambda call: {"ok": 1}, read=True)
"""

# Two long walks and three quick providers: a session's two slots must not go to the walks first.
WALKS = r"""
import time
def setup(grovy):
    for n, d, b in (("a1", 2.0, 8), ("a2", 2.0, 8), ("f1", 0, 1.5), ("f2", 0, 1.5), ("f3", 0, 1.5)):
        grovy.define(n + ".list", (lambda d: lambda call: (time.sleep(d), [{"t": 1}])[1])(d), read=True,
                     search={"kinds": ["thing"], "args": lambda q: {}, "hits": lambda r, q: [{"title": "x thing"}],
                             "budget": b})
"""


class TestSlots(SearchCase):
    def test_a_search_leaves_plugin_slots_for_the_phone_and_sessions(self):
        """Regression: one search of yours took every plugin slot (no cap for you): the phone's and the sessions' own
        plugin calls got 503 while it ran. Now at most USER_AT_ONCE run for all your searches together, and the
        others wait for a slot within their budget instead of failing."""
        self.load({"slow.py": SLOW})
        got = {}
        th = threading.Thread(target=lambda: got.update(res=self.find("x")))
        th.start()
        time.sleep(0.2)
        for c in (S("a"), U):   # meanwhile, a session's and your own plugin calls run
            self.assertEqual(self.store.registry.call(self.store, "slow.other.get", {}, c), {"ok": 1})
        th.join()
        states = {s["source"]: s["state"] for s in got["res"]["providers"] if s["source"].startswith("slow.")}
        self.assertEqual(set(states.values()), {"ok"}, states)   # each waited for a slot: none failed

    def test_a_provider_hung_past_its_budget_gives_its_slot_back(self):
        """Regression: a plugin provider that ignores call.deadline kept its search slot until it returned (up to
        30 s), though the search had said `timeout`: three such searches of yours and every plugin provider was
        `unavailable`. Now the slot is given back at its budget's end, and the provider isn't started again while
        it still runs (`busy`)."""
        self.load({"hung.py": r"""
import threading, time
GO = threading.Event()
def setup(grovy):
    for n in ("h1", "h2", "h3"):
        grovy.define(n + ".list", lambda call: (GO.wait(10), [])[1], read=True,
                     search={"kinds": ["thing"], "args": lambda q: {}, "hits": lambda r, q: [], "budget": 0.5})
    grovy.define("quick.list", lambda call: [], read=True, search={"kinds": ["thing"], "args": lambda q: {},
                 "hits": lambda r, q: [{"title": "x thing"}], "budget": 1.5})
"""})
        mod = sys.modules["grovy_plugin_hung"]
        self.addCleanup(mod.GO.set)
        first = {s["source"]: s["state"] for s in self.find("x", kinds=["thing"])["providers"]}
        self.assertEqual(first, {"hung.h1.list": "timeout", "hung.h2.list": "timeout", "hung.h3.list": "timeout",
                                 "hung.quick.list": "ok"})
        again = {s["source"]: s["state"] for s in self.find("x", kinds=["thing"])["providers"]}
        self.assertEqual(again["hung.quick.list"], "ok")
        self.assertEqual({again["hung.h%d.list" % i] for i in (1, 2, 3)}, {"busy"})
        mod.GO.set()
        time.sleep(0.3)
        self.assertEqual(self.status(self.find("x", kinds=["thing"]), "hung.h1.list")["state"], "ok")

    def test_quick_providers_get_a_slot_before_the_long_walks(self):
        """Regression: a session's two slots went to the long walks (started first, in name order) and the quick
        providers timed out waiting. Now a slot goes to the provider whose time ends first."""
        self.load({"walks.py": WALKS})
        res = self.find("x", caller=S("a"), kinds=["thing"])
        states = {s["source"]: s["state"] for s in res["providers"]}
        self.assertEqual([states["walks.%s.list" % n] for n in ("f1", "f2", "f3")], ["ok"] * 3, states)


class TestGrants(SearchCase):
    def test_a_provider_the_grants_refuse_is_said_denied(self):
        self.load({"notes.py": NOTES})
        write_grants({"deny": ["notes.find"]})
        res = self.find("plan", caller=S("a"), kinds=["note"])
        self.assertEqual(self.status(res, "notes.find")["state"], "denied")
        self.assertFalse([h for h in res["hits"] if h["source"] == "notes.find"])
        res = self.find("plan", kinds=["note"])   # you: everything
        self.assertEqual(self.status(res, "notes.find")["state"], "ok")

    def test_a_hit_the_caller_couldnt_open_never_appears(self):
        self.load({"notes.py": NOTES})
        write_grants({"deny": ["notes.item.get(secret*)"]})
        titles = [h["title"] for h in self.find("plan", caller=S("a"), kinds=["note"])["hits"]
                  if h["source"] == "notes.find"]
        self.assertEqual(titles, ["public plan"])
        write_grants({"ask": ["notes.item.get(secret*)"]})   # an ask isn't an allow: the snippet would show it
        titles = [h["title"] for h in self.find("plan", caller=S("a"), kinds=["note"])["hits"]
                  if h["source"] == "notes.find"]
        self.assertEqual(titles, ["public plan"])
        titles = [h["title"] for h in self.find("plan", kinds=["note"])["hits"] if h["source"] == "notes.find"]
        self.assertEqual(sorted(titles), ["public plan", "secret plan"])   # you

    def test_another_sessions_messages_stay_its_own(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="please refactor the zebra module"))
        self.store.ingest("b", ev("UserPromptSubmit", prompt="the zebra crossing"))
        mine = self.find("zebra", caller=S("a"), kinds=["message"])
        self.assertEqual([h["data"]["session"] for h in mine["hits"]], ["a"])
        self.assertIn("zebra module", mine["hits"][0]["snippet"])
        self.assertEqual({h["data"]["session"] for h in self.find("zebra", kinds=["message"])["hits"]}, {"a", "b"})


    def test_an_action_naming_a_machine_is_decided_for_that_machine(self):
        """Regression: a local provider's action kept any `machine` it gave, unchecked, and the grants decided it as
        a call here. Now a machine that isn't a name drops the action, and one that is decides it as a call there
        (no such machine: refused, so the hit isn't shown to a session)."""
        self.load({"far.py": r"""
def setup(grovy):
    grovy.define("item.list", lambda call: [], read=True, search={"kinds": ["far"], "args": lambda q: {}, "hits":
        lambda r, q: [{"title": "far thing", "actions": [{"cmd": "session.list", "args": {}, "machine": "nowhere"}]},
                      {"title": "far odd", "actions": [{"cmd": "session.list", "args": {}, "machine": "no such/x"},
                                                       {"cmd": "session.list", "args": {}}]}]})
"""})
        mine = {h["title"]: h for h in self.find("far", caller=S("a"), kinds=["far"])["hits"]}
        self.assertNotIn("far thing", mine)
        self.assertEqual(mine["far odd"]["actions"], [{"cmd": "session.list", "args": {}}])

    def test_actions_get_what_a_forwarded_call_would_be_refused(self):
        """Regression: an action on another machine was decided by the grants alone, not refused like forward
        refuses it (a command with your full power, an argument only you may give); a local action's argument
        only you may give wasn't refused either."""
        self.load({"fp.py": r"""
def setup(grovy):
    grovy.define("run", lambda call: {}, args={"argv": {"type": "array", "items": {"type": "string"}}},
                 full_power=True)
    grovy.define("item.get", lambda call: {}, args={"force": {"type": "boolean", "default": False}}, read=True,
                 user_only_args=["force"])
    grovy.define("item.list", lambda call: [], read=True, search={"kinds": ["fp"], "args": lambda q: {}, "hits":
        lambda r, q: [{"title": "fp far", "actions": [{"cmd": "fp.run", "args": {"argv": ["x"]}, "machine": "pc"}]},
                      {"title": "fp forced", "actions": [{"cmd": "fp.item.get", "args": {"force": True}}]},
                      {"title": "fp plain", "actions": [{"cmd": "fp.item.get", "args": {}}]}]})
"""})
        write_grants({"allow": ["fp.*"]})
        route = lambda st, n, a, m=None: (object(), a, [("grovy:machine", m)], [])   # noqa: E731  (a machine pc)
        with mock.patch.object(peercmds, "route", route):
            titles = [h["title"] for h in self.find("fp", caller=S("a"), kinds=["fp"])["hits"]]
        self.assertEqual(titles, ["fp plain"])

    def test_an_action_naming_this_machine_runs_here(self):
        """Regression: an action naming this machine by its own name kept `machine`, so running it asked to route
        to a machine of that name (not_found)."""
        here = peercmds.hub_name()
        self.load({"me.py": r"""
def setup(grovy):
    grovy.define("item.list", lambda call: [], read=True, search={"kinds": ["me"], "args": lambda q: {}, "hits":
        lambda r, q: [{"title": "me thing", "actions": [{"cmd": "session.list", "args": {}, "machine": %r}]}]})
""" % here})
        hit = self.find("me", kinds=["me"])["hits"][0]
        self.assertEqual(hit["actions"], [{"cmd": "session.list", "args": {}}])

    def test_a_machine_that_isnt_there_is_said(self):
        """Regression: machines=["typo"] answered nothing, silently."""
        res = self.find("session", machines=["typo"])
        bad = [s for s in res["providers"] if s["machine"] == "typo"]
        self.assertEqual([s["state"] for s in bad], ["unavailable"])
        self.assertIn("no machine named", bad[0]["error"])


class TestPaging(SearchCase):
    def test_pages_cover_every_hit_once_in_a_stable_order(self):
        self.load({"notes.py": NOTES})
        first = self.find("bulk", kinds=["note"], limit=10)
        seen, page, pages = [], first, 0
        while True:
            seen += [h["id"] for h in page["hits"]]
            pages += 1
            if page["next"] is None:
                break
            page = self.find("bulk", kinds=["note"], limit=10, after=page["next"])
        notes = [i for i in seen if i.startswith("bulk")]
        self.assertEqual(sorted(notes), ["bulk %02d" % i for i in range(25)])
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(pages, 3)
        again = self.find("bulk", kinds=["note"], limit=10)
        self.assertEqual([h["id"] for h in again["hits"]], [h["id"] for h in first["hits"]])
        with self.assertRaisesRegex(registry.CmdError, "another search"):
            self.find("plan", kinds=["note"], limit=10, after=first["next"])
        with self.assertRaisesRegex(registry.CmdError, "after"):
            self.find("bulk", kinds=["note"], after="not-a-cursor!")

    def test_hits_are_ranked_across_providers(self):
        res = self.find("session list")
        scores = [h["score"] for h in res["hits"]]
        self.assertEqual(scores, sorted(scores, reverse=True))


    def test_a_stream_keeps_its_order_when_it_becomes_complete(self):
        """Regression: a provider's stream was sorted here only when complete: partial on page one (its own order),
        complete on page two (re-sorted), so the counts of what was shown meant other hits: some twice, some never."""
        self.load({"pn.py": r"""
ITEMS = ["item %02d" % i for i in range(30)]
def setup(grovy):
    @grovy.define("find", args={"query": {"type": "string"}, "limit": {"type": "integer", "default": 50}},
                  read=True, search={"kinds": ["note"]})
    def find(call):
        got = ITEMS[:call.args["limit"]]
        return {"hits": [{"title": i, "id": i, "score": (int(i[-2:]) % 7) / 10} for i in got],
                "more": len(ITEMS) > call.args["limit"]}
"""})
        seen, after = [], None
        for _ in range(5):
            r = self.find("item", kinds=["note"], limit=20, **({"after": after} if after else {}))
            seen += [h["title"] for h in r["hits"]]
            after = r["next"]
            if not after:
                break
        self.assertEqual(sorted(seen), ["item %02d" % i for i in range(30)])

    def test_a_cursor_is_for_the_folder_it_was_made_in(self):
        """Regression: the cursor ignored the caller's folder, which says where files are looked for."""
        self.load({"notes.py": NOTES})
        first = self.find("bulk", caller=registry.Caller("session", "a", cwd="/x"), kinds=["note"], limit=10)
        with self.assertRaisesRegex(registry.CmdError, "another search"):
            self.find("bulk", caller=registry.Caller("session", "a", cwd="/y"), kinds=["note"], limit=10,
                      after=first["next"])


class TestWatch(SearchCase):
    def test_a_watch_follows_its_providers_keys(self):
        mod = self.load({"notes.py": NOTES})
        sub = self.store.objects.watch_command(U, "search.find", {"query": "gamma", "kinds": ["note"]})
        self.addCleanup(sub.close)
        self.assertEqual([h["title"] for h in sub.next(2)["result"]["hits"] if h["source"] == "notes.find"], [])
        mod.STATE["extra"].append("gamma ray")
        self.host.apis["notes"].invalidate("notes")
        m = sub.next(5)
        self.assertIn("gamma ray", [h["title"] for h in m["result"]["hits"]])
        live = {s["source"]: s["live"] for s in m["result"]["providers"]}
        self.assertTrue(live["notes.find"])
        self.assertFalse(live["notes.slow.list"])   # it declared no depends: it can't make the watch change


    def test_a_watch_follows_a_provider_loaded_after_it(self):
        """Regression: a watch's keys were computed once, when it was made: a provider loaded later answered (and
        said live) but its changes never reached the watch."""
        sub = self.store.objects.watch_command(U, "search.find", {"query": "gamma", "kinds": ["note"]})
        self.addCleanup(sub.close)
        sub.next(2)
        mod = self.load({"notes.py": NOTES})
        self.store.objects.invalidate("command")
        m = sub.next(3)
        self.assertTrue({s["source"]: s["live"] for s in m["result"]["providers"]}["notes.find"])
        mod.STATE["extra"].append("gamma ray")
        self.host.apis["notes"].invalidate("notes")
        m = sub.next(5)
        self.assertIsNotNone(m)
        self.assertIn("gamma ray", [h["title"] for h in m["result"]["hits"]])

    def test_a_watch_is_per_folder(self):
        """Regression: two watches of one session from different folders shared one computation (the key ignored
        cwd), so one saw the other's files."""
        self.load({"where.py": r"""
def setup(grovy):
    grovy.define("here.list", lambda call: [call.args.get("cwd")], args={"cwd": {"type": "string"}}, read=True,
                 search={"kinds": ["where"], "args": lambda q: {"cwd": q.cwd or "-"},
                         "hits": lambda r, q: [{"title": "in " + r[0]}]})
"""})
        x = self.store.objects.watch_command(registry.Caller("session", "a", cwd="/x"), "search.find",
                                             {"query": "in", "kinds": ["where"]})
        self.addCleanup(x.close)
        y = self.store.objects.watch_command(registry.Caller("session", "a", cwd="/y"), "search.find",
                                             {"query": "in", "kinds": ["where"]})
        self.addCleanup(y.close)
        self.assertEqual([h["title"] for h in x.next(2)["result"]["hits"]], ["in /x"])
        self.assertEqual([h["title"] for h in y.next(2)["result"]["hits"]], ["in /y"])


class TestFrontends(unittest.TestCase):
    def test_cli_search_words_are_one_query(self):
        from grovylib import cmdcli
        self.assertEqual(cmdcli.search_words(["search", "foo", "bar", "--kinds", "file"]),
                         ["search", "find", "foo bar", "--kinds", "file"])
        self.assertIsNone(cmdcli.search_words(["search", "find", "x"]))   # as written
        self.assertIsNone(cmdcli.search_words(["search"]))

    def test_repl_search_and_question_mark(self):
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        calls = []
        r.call = lambda name, args, machine, timeout=30.0: calls.append((name, args)) or {
            "query": args["query"], "hits": [], "next": None, "providers": [], "kinds": []}
        r.commands = lambda machine, fresh=False: ["search.find"]
        r.describe = lambda name, machine: {"name": "search.find", "positional": ["query"], "read": True,
                                            "args": {"type": "object", "properties": {"query": {"type": "string"}}}}
        r.line("search zebra module")
        r.line("? zebra")
        self.assertEqual([c[1]["query"] for c in calls], ["zebra module", "zebra"])
        self.assertEqual(err.getvalue(), "")
        # a hit's action runs as it is: its label is for people, its machine says where
        seen = []
        r.call = lambda name, args, machine, timeout=30.0: seen.append((name, args, machine)) or {"ok": 1}
        r.line('run {cmd: "session.get", args: {session: "a"}, label: "open", machine: "pc"}')
        self.assertEqual(seen, [("session.get", {"session": "a"}, "pc")])
        self.assertEqual(err.getvalue(), "")


    def test_cli_and_repl_can_search_for_find_and_quotes(self):
        """Regression: `grovy search find` couldn't look for the word find; `? don't` was "no closing quotation"."""
        from grovylib import cmdcli
        self.assertEqual(cmdcli.search_words(["search", "find"]), ["search", "find", "find"])
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        calls = []
        r.call = lambda name, args, machine, timeout=30.0: calls.append(args["query"]) or {
            "query": args["query"], "hits": [], "next": None, "providers": [], "kinds": []}
        r.commands = lambda machine, fresh=False: ["search.find"]
        r.describe = lambda name, machine: {"name": "search.find", "positional": ["query"], "read": True,
                                            "args": {"type": "object", "properties": {"query": {"type": "string"}}}}
        for line in ("? don't", "search find", "search don't stop"):
            r.line(line)
        self.assertEqual(calls, ["don't", "find", "don't stop"])
        self.assertEqual(err.getvalue(), "")

    def test_repl_run_shows_a_callables_command_safely(self):
        """Regression: `run` printed a Callable's cmd and machine raw: terminal escapes in a hit's action ran."""
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        r.call = lambda name, args, machine, timeout=30.0: {"ok": 1}
        r.describe = lambda name, machine: {"name": name, "read": True, "args": {}}
        r.line('run {cmd: "a.b\u001b[2J", args: {}, machine: "pc\u001b]0;x\u0007"}')
        self.assertNotIn("\x1b", out.getvalue() + err.getvalue())


    def test_repl_run_asks_before_a_full_power_command(self):
        """Regression: `run` asked only before a destructive command: a hit's action with your full power (exec.new
        and a data-supplied argv) ran at once."""
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        ran = []
        r.call = lambda name, args, machine, timeout=30.0: ran.append(name) or {"ok": 1}
        r.describe = lambda name, machine: {"name": name, "full_power": True, "args": {}}
        r.interactive = False
        r.line('run {cmd: "exec.new", args: {argv: ["sh", "-c", "x"]}}')
        self.assertEqual(ran, [])
        self.assertIn("not confirmed", err.getvalue())

if __name__ == "__main__":
    unittest.main()
