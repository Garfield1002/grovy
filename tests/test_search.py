"""search.find (grovylib/search.py): one query over every search provider, which any command (grovy's own or a
plugin's) becomes by declaring `search=` when it is defined. Through the public command interface (registry.call,
watches), as conformance tests."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import grants, plugins, registry, repl  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
