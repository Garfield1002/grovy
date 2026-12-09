"""Where phases 4, 5 and 6b meet (found reviewing merge f56d09d): rules and plugins share limits, never ask, never
borrow grovy's own authority; grovy's nouns are reserved everywhere; repeated asks say why; forget/stop keep the OK
they were given."""
from _base import *  # noqa: F401,F403
from test_rules import RulesCase, write_grants, until, U, S  # noqa: E402
from test_plugin_cmds import write_plugin  # noqa: E402
from grovylib import plugins, registry  # noqa: E402

PLUGIN = """
def setup(grovy):
    grovy.define("x.relay", lambda call: grovy.call("test.send", {"n": 2}, caller=call.caller))
    def shared(call):
        try:
            return grovy.call("test.send", {"n": 9}, caller=call.caller)
        except grovy.Error as e:
            return "refused"
    grovy.define("x.shared.get", shared, read=True, depends=["xx"], caller_independent=True)
"""


class TestRulesAndPlugins(RulesCase):
    def load(self):
        folder = tempfile.mkdtemp(dir=TMP)
        write_plugin(folder, "x.py", PLUGIN)
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.plugins = plugins.Plugins(self.store, folder).load()
        return self.store.plugins

    def test_a_sessions_rules_share_its_plugin_slots(self):
        host = self.load()
        taken = 0
        for rid in ("r1", "r2", "r3"):
            for _ in range(2):
                if host._take(plugins._slot_key(registry.Caller.for_rule(rid, S("a")))) is None:
                    taken += 1
        self.assertEqual(taken, plugins.OTHER_PER_CALLER)   # three rules, one session: one share
        self.assertIsNone(host._take(plugins._slot_key(S("b"))))   # another session still gets a slot

    def test_a_rule_never_asks_even_through_a_plugin(self):
        self.load()
        write_grants({"sessions": {"a": {"allow": ["x.*"], "ask": ["test.send"]}}})
        opened = []
        real = self.store.ask_open
        self.store.ask_open = lambda *a, **k: opened.append(a[0].describe()) or real(*a, **k)
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        self.new(S("a"), watch={"every": "1m"}, fn='t => [{cmd: "x.relay", args: {}}]')
        time.sleep(1.5)
        self.assertEqual(opened, [])
        self.assertEqual(self.ran, [])

    def test_a_plugin_cant_pass_grovys_own_authority_on(self):
        self.load()
        write_grants({"sessions": {"a": {"allow": ["x.*"], "deny": ["test.send"]}}})
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        sub = self.store.objects.subscribe(S("a"), "x.shared.get", {})
        self.store.objects.invalidate("xx")
        time.sleep(1.0)
        self.assertFalse(any(x.get("n") == 9 for x in self.ran), self.ran)   # denied to a, never run as grovy
        sub.close()


class TestNounsAndVersions(StoreCase):
    def test_notification_is_grovys_noun(self):
        self.assertIn("notification", plugins.CORE_NOUNS)

    def test_forget_and_stop_keep_the_ok_they_were_given(self):
        with self.store.lock:
            v = self.store.objects.version_of("session:b")
        self.store.objects.touch("session:b")   # what the OK named changed (a new session of that name...)
        code, why = self.store.forget("b", if_version=v)
        self.assertEqual(code, 409, why)
        code, why = self.store.kill("b", if_version=v)
        self.assertEqual(code, 409, why)

    def test_a_repeated_ask_shows_why_on_the_phone(self):
        with open(os.path.join(ROOT, "extensions", "asks.js")) as f:
            self.assertIn("a.note", f.read())
        with open(os.path.join(ROOT, "index.html")) as f:
            self.assertIn("if (a.note) out.push(bidiSafe(a.note))", f.read())


if __name__ == "__main__":
    unittest.main()
