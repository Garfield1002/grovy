"""Phase 6b of the commands design: twig wired into grovy. Functions as command arguments (where/sort_by), derived
watches (map, filter, zip, every), grant conditions, notifications as a stream of records, rules, and consent bound
to the versions an ask showed."""
from _base import *  # noqa: F401,F403
from grovylib import fns, grants, objects, records, registry, rules, twig, watches

U = registry.Caller.user()
S = lambda name: registry.Caller("session", name)   # noqa: E731


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))
    os.replace(tmp, p)


def drop_grants():
    try:
        os.unlink(grants.path())
    except FileNotFoundError:
        pass


def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    return cond()


class Case(StoreCase):
    def setUp(self):
        super().setUp()
        if hasattr(fns, "_budgets"):
            fns._budgets.clear()   # (a module-wide budget: each test starts with a full one)
        if hasattr(fns, "_sids"):
            fns._sids.update(at=0.0, map={})
        drop_grants()
        self.addCleanup(drop_grants)

    def call(self, name, args=None, caller=U, **kw):
        return self.store.registry.call(self.store, name, args or {}, caller, **kw)

    def refuse(self, name, args=None, caller=U, code="invalid"):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        self.assertEqual(c.exception.code, code, c.exception.message)
        return c.exception


# ------------------------------------------------------------------ twig at the boundary
class TestBoundary(Case):
    def test_where_and_sort_by(self):
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        self.assertEqual([s["name"] for s in self.call("session.list", {"where": '_.state == "idle"'})], ["a"])
        self.assertEqual([s["name"] for s in self.call("session.list", {"sort_by": "_.name"})], ["a", "b"])
        got = self.call("session.list", {"sort_by": twig.compile('-len(_.name) + (_.name == "b" ? 1 : 0)')})
        self.assertEqual([s["name"] for s in got], ["a", "b"])   # a core works as well as source
        self.store.publish_page("a", "one", "", "<p>1</p>")
        self.store.publish_page("b", "two", "", "<p>2</p>")
        got = self.call("page.list", {"where": '_.session == "b"'})
        self.assertEqual([p["name"] for p in got], ["two"])
        self.assertEqual([p["name"] for p in self.call("page.list", {"sort_by": "_.name"})], ["one", "two"])
        # from a session too (its own grants permitting), and watchable
        sub = self.store.objects.subscribe(S("a"), "page.list", {"where": '_.name == "one"'})
        self.assertEqual([p["name"] for p in sub.next(1)["result"]], ["one"])
        sub.close()

    def test_compile_and_check_errors_at_the_boundary_with_positions(self):
        e = self.refuse("page.list", {"where": "_.nmae == 1"})
        self.assertIn('did you mean "name"', e.message)
        self.assertEqual((e.data["errors"][0]["line"], e.data["errors"][0]["col"]), (1, 3))
        e = self.refuse("session.list", {"where": '_.state == "idel"'})   # an enum compared with a typo
        self.assertIn("idel", e.message)
        e = self.refuse("session.list", {"where": "_.state =="})
        self.assertEqual(e.data["errors"][0]["message"], "unexpected end")
        self.refuse("session.list", {"where": ["twig", 2, True]})   # a core of a version this grovy doesn't know
        self.refuse("session.list", {"where": 5})
        e = self.refuse("session.list", {"where": "true"})   # not a function of the item
        self.assertIn("function", e.message)

    def test_runtime_failures_are_errors_never_guesses(self):
        e = self.refuse("session.list", {"where": "_.x > 1"})   # a field no session has: an Err, not false
        self.assertIn("no field", e.message)
        self.assertEqual(len(self.call("session.list", {"where": "(_.x ?? 0) > 1 || true"})), 2)
        e = self.refuse("session.list", {"sort_by": '_.name == "a" ? 1 : "x"'})
        self.assertIn("sort_by", e.message)

    def test_fuel_and_size_limits_hold_for_untrusted_callers(self):
        t = time.monotonic()
        e = self.refuse("session.list", {"where": "s => range(2000).flat_map(i => range(2000)).len() > 0"}, S("a"))
        self.assertIn("fuel", e.message)
        self.assertLess(time.monotonic() - t, 5)
        e = self.refuse("session.list", {"where": ["twig", 1, ["fn", ["s"], ["lit", "x" * (fns.CORE_MAX + 10)]]]},
                        S("a"))
        self.assertIn("too large", e.message)
        e = self.refuse("session.list", {"where": "1 + " * 20000 + "1"}, S("a"))   # source over its limit
        self.assertEqual(e.code, "invalid")

    def test_cli_reads_functions_as_text_or_core(self):
        from grovylib import cmdcli
        sch = {"fn": {}}
        self.assertEqual(cmdcli.coerce(sch, "_.a > 1", "where"), "_.a > 1")
        self.assertEqual(cmdcli.coerce(sch, '["twig", 1, true]', "where"), ["twig", 1, True])
        self.assertEqual(cmdcli.coerce(sch, "[_.a, _.b]", "where"), "[_.a, _.b]")   # source that starts with [

    def test_the_schema_subset_knows_fn(self):
        from grovylib import schema
        schema.check_schema({"fn": {"input": {"type": "object"}}, "description": "d"})
        for bad in ({"fn": {"input": 1}}, {"fn": {"x": {}}}, {"fn": {}, "type": "integer"}, {"fn": {}, "enum": ["x"]}):
            with self.assertRaises(ValueError):
                schema.check_schema(bad)


# ------------------------------------------------------------------ derived watches
class TestDerivedWatches(Case):
    def test_map_says_changed_only_when_its_output_changes(self):
        sub = watches.subscribe(self.store, U, "session.get", {"session": "a"}, map="_.session.state")
        self.assertEqual(sub.next(1)["result"], "starting")
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        self.assertEqual(sub.next(2)["result"], "idle")
        self.store.ingest("a", ev("Notification", message="hello"))   # the session changed; its state didn't
        self.assertIsNone(sub.next(0.5))
        sub.close()

    def test_filter(self):
        sub = watches.subscribe(self.store, U, spec={"cmd": "session.get", "args": {"session": "a"},
                                                     "map": "_.session.state", "filter": '_.session.state != "starting"'})
        self.assertIsNone(sub.next(0.4))   # starting: filtered out
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        self.assertEqual(sub.next(2)["result"], "idle")
        sub.close()
        sub = watches.subscribe(self.store, U, spec={"cmd": "session.get", "args": {"session": "a"},
                                                     "filter": "_.session.nope"})
        self.assertIn("filter", sub.next(1)["result"]["$err"]["message"])   # not a bool: said, never a guess
        sub.close()

    def test_zip_and_every(self):
        spec = {"zip": [{"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"},
                        {"cmd": "session.get", "args": {"session": "b"}, "map": "_.session.state"}],
                "map": '([a, b]) => a == "idle" && b == "idle"'}
        sub = watches.subscribe(self.store, U, spec=spec)
        self.assertIs(sub.next(1)["result"], False)
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        self.assertIsNone(sub.next(0.5))   # still false: nothing to say
        self.store.ingest("b", ev("SessionStart", source="startup", cwd="/b"))
        self.assertIs(sub.next(2)["result"], True)
        sub.close()
        t = watches.subscribe(self.store, U, spec={"every": 1})
        a = t.next(1)["result"]
        b = t.next(2)["result"]
        self.assertGreaterEqual(b - a, 0.9)
        t.close()
        for bad in ({"every": "0s"}, {"every": "soon"}, {"zip": [{"every": 1}]}, {"cmd": "session.list", "x": 1},
                    {"cmd": "session.list", "handle": "a" * 32}, {"cmd": "session.list", "map": "_ +"}):
            with self.assertRaises(registry.CmdError, msg=bad):
                watches.subscribe(self.store, U, spec=bad)

    def test_a_part_no_longer_allowed_ends_it(self):
        sub = watches.subscribe(self.store, S("a"), "session.list", {}, map="len(_)")
        self.assertEqual(sub.next(1)["result"], 2)
        write_grants({"deny": ["session.list"]})
        self.store.objects.grants_changed()
        m = sub.next(2)
        self.assertEqual(m["error"]["code"], "denied")
        self.assertEqual(sub.next(1), {"end": True})
        sub.close()

    def test_cli_options(self):
        from grovylib import cmdcli
        seen = {}

        def watch(*a, **k):
            seen.update(k, a=a)
            return iter([])
        with mock.patch("grovylib.cmdclient.watch", watch):
            cmdcli.cmd_watch(["--every", "5m", "--map", "_ > 0"])
        self.assertEqual((seen["spec"], seen["map"]), ({"every": "5m"}, "_ > 0"))


# ------------------------------------------------------------------ grant conditions
class TestConditions(Case):
    def setUp(self):
        super().setUp()
        self.ran = []
        self.store.registry.define("test.send", lambda c: self.ran.append(c.args) or "ok",
                                   {"type": "object", "properties": {"session": {"$ref": "grovy:session"},
                                                                     "text": {"type": "string"}}})

    def test_allow_when_true(self):
        write_grants({"defaults": False, "allow": [{"rule": "test.send(self)", "when": '_.args.text == "hi"'}]})
        self.call("test.send", {"session": "a", "text": "hi"}, S("a"))
        self.refuse("test.send", {"session": "a", "text": "bye"}, S("a"), "denied")
        self.refuse("test.send", {"session": "b", "text": "hi"}, S("a"), "denied")   # the resource still counts

    def test_fail_closed(self):
        # an Err (a missing argument) or a non-bool: an allow rule doesn't match ...
        write_grants({"defaults": False, "allow": [{"rule": "test.send", "when": "_.args.text.len() > 1"}]})
        self.refuse("test.send", {"session": "a"}, S("a"), "denied")
        write_grants({"defaults": False, "allow": [{"rule": "test.send", "when": "_.args.text"}]})
        self.refuse("test.send", {"session": "a", "text": "x"}, S("a"), "denied")
        # ... and a deny (or ask) rule does
        write_grants({"deny": [{"rule": "test.send", "when": '_.args.text == "x"'}]})
        self.call("test.send", {"session": "a", "text": "y"}, S("a"))
        self.refuse("test.send", {"session": "a", "text": "x"}, S("a"), "denied")
        self.refuse("test.send", {"session": "a"}, S("a"), "denied")   # no text: Err -> the deny applies
        # where the arguments aren't known (a handle's origin, checked on every use): Unknown, so closed
        reg = self.store.registry
        self.assertEqual(reg.authorize(self.store, S("a"), "test.send", [("grovy:session", "a")]), "deny")
        self.assertEqual(self.ran, [{"session": "a", "text": "y"}])

    def test_a_bad_condition_is_a_grants_error(self):
        write_grants({"allow": [{"rule": "*", "when": "_.comand == 1"}]})
        e = self.refuse("session.list", {}, S("a"), "denied")
        self.assertIn("command", e.message)   # its near name, and fail closed for everyone but you
        self.call("session.list")
        write_grants({"allow": [{"rule": "*", "when": "_.now >"}]})
        self.refuse("session.list", {}, S("a"), "denied")

    def test_conditions_see_the_caller_and_time(self):
        write_grants({"defaults": False, "allow": [
            {"rule": "session.list", "when": '_.caller.session == "a" && _.now > 0'}]})
        self.call("session.list", {}, S("a"))
        self.refuse("session.list", {}, S("b"), "denied")

    def test_fuel(self):
        write_grants({"defaults": False, "allow": [
            {"rule": "session.list", "when": "range(100000).len() > 0"}]})
        self.refuse("session.list", {}, S("a"), "denied")   # out of fuel: an Err, so the allow doesn't apply


# ------------------------------------------------------------------ notifications as records
class TestNotifications(Case):
    def test_offsets_and_gone(self):
        self.store._notify("a", "done", "finished: one")
        self.store._notify("b", "input", "needs you")
        got = self.call("notification.list", {"from": 1})
        self.assertEqual([(r["n"], r["kind"]) for r in got["records"]], [(1, "done"), (2, "input")])
        self.assertEqual(got["next"], 3)
        self.assertEqual(self.call("notification.list", {"from": 3})["records"], [])
        self.store._notify("a", "error", "error: x")
        self.assertEqual([r["n"] for r in self.call("notification.list", {"from": 3})["records"]], [3])
        # another session's: that it happened, not what it said
        got = self.call("notification.list", {"from": 1}, S("a"))["records"]
        self.assertEqual([("text" in r) for r in got], [True, False, True])
        # survives a restart, numbering continues
        self.store.notifications.flush()
        st2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        self.assertEqual(st2.notifications.read(1)["next"], 4)
        st2._notify("a", "done", "again")
        self.assertEqual(st2.notifications.read(4)["records"][0]["n"], 4)

    def test_a_local_caller_never_reads_notices_of_no_session(self):
        # `r.get("session") == sees` was None == None for a session-less caller: it read every such notice's text
        self.store._notify("", "error", "rule r1 (yours) failed: secret")
        self.store._notify("a", "done", "finished")
        write_grants({"allow": ["notification.list"]})
        got = self.call("notification.list", {"from": 1}, registry.Caller("local"))["records"]
        self.assertEqual([("text" in r) for r in got], [False, False])

    def test_gone_before_what_is_kept(self):
        log = records.RecordLog(os.path.join(self.dir, "r.jsonl"), keep=3)
        for i in range(10):
            log.append({"i": i})
        with self.assertRaises(LookupError) as c:
            log.read(2)
        self.assertEqual(c.exception.args[0], 8)
        self.assertEqual([r["i"] for r in log.read(8)["records"]], [7, 8, 9])
        log.flush()
        self.assertEqual(len(records.RecordLog(log.path, keep=3).items), 3)

    def test_watch_says_more_came(self):
        sub = self.store.objects.subscribe(U, "notification.list", {"from": 1})
        self.assertEqual(sub.next(1)["result"]["records"], [])
        self.store._notify("a", "done", "x")
        self.assertEqual(len(sub.next(2)["result"]["records"]), 1)
        sub.close()


# ------------------------------------------------------------------ rules
class RulesCase(Case):
    def setUp(self):
        super().setUp()
        self.reg.stop()   # (as grovy writes it: every session has its stable id, `created`)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        self.ran = []
        self.store.registry.define("test.send", lambda c: self.ran.append(c.args) or "ok",
                                   {"type": "object", "properties": {"session": {"$ref": "grovy:session"},
                                                                     "n": True}})
        self.start()

    def start(self):
        self.rules = rules.Rules(self.store)
        self.store.rules = self.rules
        self.rules.start()
        self.addCleanup(self.stop, self.rules)

    def stop(self, rs):
        rs.stop()
        for r in list(rs.rules.values()):
            if r.thread:
                r.thread.join(5)

    def restart(self):
        self.stop(self.rules)
        self.start()

    def new(self, caller=U, **args):
        return self.call("rule.new", args, caller)

    def get(self, rid):
        return self.call("rule.get", {"rule": rid})

    def log(self, rid, kind=None):
        return [x for x in self.get(rid)["log"]["records"] if kind is None or x["kind"] == kind]

    def idle(self, name):
        self.store.ingest(name, ev("SessionStart", source="startup", cwd="/" + name))


class TestRules(RulesCase):
    ON_IDLE = 's => s == "idle" ? [{cmd: "test.send", args: {session: "b", n: 1}}] : []'

    def test_fires_once_on_an_edge(self):
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"},
                     fn=self.ON_IDLE, name="idle-a")
        self.assertEqual(r["state"], "on")
        until(lambda: self.get(r["id"])["evaluations"] >= 1)
        self.assertEqual(self.ran, [])   # starting: nothing to do
        self.idle("a")
        until(lambda: self.ran)
        self.store.ingest("a", ev("Notification", message="x"))   # the session changed; the mapped value didn't
        time.sleep(0.5)
        self.assertEqual(self.ran, [{"session": "b", "n": 1}])
        (run,) = self.log(r["id"], "run")
        self.assertEqual(run["actions"][0]["cmd"], "test.send")
        self.assertTrue(run["actions"][0]["ok"])
        self.assertEqual(self.get(r["id"])["runs"], 1)

    def test_a_restart_doesnt_fire_again(self):
        self.idle("a")
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"},
                     fn=self.ON_IDLE)
        until(lambda: self.ran)
        self.restart()
        time.sleep(0.6)
        self.assertEqual(len(self.ran), 1)
        self.assertEqual(self.get(r["id"])["state"], "on")
        # a pause and resume doesn't either (the same value)
        self.call("rule.set", {"rule": r["id"], "on": False})
        self.call("rule.set", {"rule": r["id"], "on": True})
        time.sleep(0.5)
        self.assertEqual(len(self.ran), 1)

    def test_a_crash_mid_run_is_uncertain_and_not_run_again(self):
        self.idle("a")
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"},
                     fn=self.ON_IDLE)
        until(lambda: self.ran)
        self.stop(self.rules)
        with open(self.rules.path) as f:
            data = json.load(f)
        data[0]["intent"] = {"at": 1, "actions": [{"cmd": "test.send", "args": {"n": 2}}], "cause": [r["id"]],
                             "fp": data[0]["fp"]}
        data[0]["fp"] = None   # (only the intent says which input it was: still not re-run)
        core.atomic_write_json(self.rules.path, data)
        self.ran.clear()
        self.start()
        until(lambda: self.log(r["id"], "uncertain"))
        time.sleep(0.5)
        self.assertEqual(self.ran, [])
        notes = self.call("notification.list", {"from": 1})["records"]
        self.assertTrue(any("may or may not" in n["text"] for n in notes))
        with open(self.rules.path) as f:
            self.assertIsNone(json.load(f)[0]["intent"])

    def test_a_loop_is_paused_by_its_causation_chain(self):
        r = self.new(watch={"cmd": "page.list", "map": "len(_)"},
                     fn='n => [{cmd: "page.new", args: {session: "a", name: "p" + str(n), html: "<p>"}}]',
                     rate={"burst": 20, "every": 1})
        got = until(lambda: self.get(r["id"])["state"] == "paused", 10)
        self.assertTrue(got)
        g = self.get(r["id"])
        self.assertIn("loop", g["why"])
        self.assertEqual(len(self.store.pages), rules.CHAIN_MAX)
        self.assertTrue(until(lambda: any("loop" in n["text"] for n in self.call("notification.list",
                                                                                  {"from": 1})["records"])))

    def test_the_rate_limit_pauses_a_rule(self):
        r = self.new(watch={"cmd": "page.list", "map": "len(_)"},
                     fn='n => [{cmd: "page.new", args: {session: "a", name: "p" + str(n), html: "<p>"}}]')
        until(lambda: self.get(r["id"])["state"] == "paused", 10)
        self.assertIn("too many runs", self.get(r["id"])["why"])
        self.assertEqual(len(self.store.pages), rules.BURST)

    def test_a_revoked_creator_grant_stops_its_actions(self):
        r = self.new(S("a"), watch={"cmd": "session.get", "args": {"session": "b"}, "map": "_.session.state"},
                     fn='s => s == "idle" ? [{cmd: "test.send", args: {session: "b"}}] : []')
        write_grants({"sessions": {"a": {"deny": ["test.send"]}}})
        self.idle("b")
        until(lambda: self.log(r["id"], "run"))
        (run,) = self.log(r["id"], "run")
        self.assertEqual(run["actions"][0]["error"]["code"], "denied")
        self.assertEqual(self.ran, [])
        self.assertIn("test.send", self.get(r["id"])["last_error"])

    def test_rules_never_ask_and_never_do_what_is_yours_alone(self):
        write_grants({"ask": ["test.send"]})
        r = self.new(S("a"), watch={"every": 1}, fn='t => [{cmd: "test.send", args: {}}]')
        until(lambda: self.log(r["id"], "run"))
        self.assertIn("never ask", self.log(r["id"], "run")[0]["actions"][0]["error"]["message"])
        self.assertEqual(self.store.asks(), [])
        drop_grants()
        r = self.new(watch={"every": 1}, fn='t => [{cmd: "ask.answer", args: {ask: "x", decision: "allow"}}]')
        until(lambda: self.log(r["id"], "run"))
        self.assertEqual(self.log(r["id"], "run")[0]["actions"][0]["error"]["code"], "denied")   # even yours

    def test_a_rule_made_by_a_session_notifies_you(self):
        r = self.new(S("a"), watch={"every": 3600}, fn="t => []", name="hourly")
        notes = self.call("notification.list", {"from": 1})["records"]
        self.assertTrue(any("made this rule" in n["text"] and n["session"] == "a" for n in notes))
        # UX review: it came as kind error ("failed", urgent on the phone): it is news, not a failure
        self.assertEqual({n["kind"] for n in notes if "made this rule" in n["text"]}, {"done"})
        # it is a's: b neither sees nor changes it; you see all
        self.assertEqual([x["id"] for x in self.call("rule.list", {}, S("a"))], [r["id"]])
        self.assertEqual(self.call("rule.list", {}, S("b")), [])
        self.refuse("rule.set", {"rule": r["id"], "on": False}, S("b"), "not_found")
        self.call("rule.set", {"rule": r["id"], "on": False}, S("a"))
        self.assertEqual(self.get(r["id"])["state"], "paused")
        self.call("rule.remove", {"rule": r["id"]})
        self.assertEqual(self.call("rule.list"), [])

    def test_owner_gone_disables_it(self):
        r = self.new(S("a"), watch={"every": 3600}, fn="t => []")
        self.stop(self.rules)
        with open(self.rules.path) as f:
            data = json.load(f)
        data[0]["creator"]["session"] = "gone"
        core.atomic_write_json(self.rules.path, data)
        self.start()
        until(lambda: self.get(r["id"])["state"] == "disabled")
        self.assertIn("gone", self.get(r["id"])["why"])

    def test_stream_rule_sees_every_record_once_in_order(self):
        self.store._notify("a", "done", "before")   # from now: not this one
        r = self.new(stream="notification",
                     fn='n => n.kind == "done" ? [{cmd: "test.send", args: {n: n.text}}] : []')
        for i in range(3):
            self.store._notify("a", "done", f"t{i}")
        until(lambda: len(self.ran) == 3)
        self.assertEqual([x["n"] for x in self.ran], ["t0", "t1", "t2"])
        self.restart()
        self.store._notify("a", "done", "t3")
        until(lambda: len(self.ran) == 4)
        time.sleep(0.3)
        self.assertEqual([x["n"] for x in self.ran], ["t0", "t1", "t2", "t3"])
        self.assertEqual(self.get(r["id"])["offset"], self.store.notifications.read(None, 1)["next"])
        # a mistyped record field is refused when the rule is made
        e = self.refuse("rule.new", {"stream": "notification", "fn": "n => n.knd == 1 ? [] : []"})
        self.assertIn("kind", e.message)

    def test_bad_rules_are_refused(self):
        self.refuse("rule.new", {"fn": "x => []"})   # no source
        self.refuse("rule.new", {"watch": {"every": 1}, "stream": "notification", "fn": "x => []"})
        self.refuse("rule.new", {"watch": {"cmd": "session.stop", "args": {"session": "a"}}, "fn": "x => []"})
        self.refuse("rule.new", {"watch": {"every": 1}, "fn": "x => ["})
        self.refuse("rule.new", {"watch": {"every": 1}, "fn": "x => [nope]"})   # an unbound name: checked
        write_grants({"deny": ["session.list"]})
        self.refuse("rule.new", {"watch": {"cmd": "session.list"}, "fn": "x => []"}, S("a"), "denied")

    def test_a_function_that_fails_is_logged(self):
        r = self.new(watch={"every": 1}, fn="t => 1 / 0")
        until(lambda: self.log(r["id"], "error"))
        self.assertIn("div_zero", self.log(r["id"], "error")[0]["message"])
        r = self.new(watch={"every": 1}, fn='t => [{cmd: 1}]')
        until(lambda: self.log(r["id"], "error"))
        self.assertIn("Callable", self.log(r["id"], "error")[0]["message"])


# ------------------------------------------------------------------ consent bound to versions
class TestConsentVersions(Case):
    def setUp(self):
        super().setUp()
        self.store.publish_page("b", "rep", "", "<p>1</p>")
        self.pid = next(iter(self.store.pages))
        write_grants({"ask": ["page.remove"]})

    def start(self):
        out = {}

        def run():
            try:
                out["result"] = self.call("page.remove", {"page": "b/rep"}, registry.Caller("session", "a", wait=10))
            except registry.CmdError as e:
                out["error"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, out

    def pending(self, n=1):
        return until(lambda: [a for a in self.store.asks() if a["status"] == "pending"]
                     if len(self.store.asks(pending_only=False)) >= n else None)

    def test_approving_after_the_page_changed_asks_again(self):
        t, out = self.start()
        (a,) = self.pending()
        self.assertIn("page:" + self.pid, a["versions"])
        self.store.publish_page("b", "rep", "", "<p>2</p>")   # changed after you were shown it
        self.store.ask_answer(a["id"], "allow")
        (a2,) = self.pending(2)
        self.assertIn("changed", a2["note"])
        self.assertIn(self.pid, self.store.pages)   # not removed on the stale OK
        self.store.ask_answer(a2["id"], "allow")
        t.join(5)
        self.assertNotIn("error", out)
        self.assertNotIn(self.pid, self.store.pages)

    def test_it_keeps_changing_conflict(self):
        t, out = self.start()
        for i in range(registry.ASK_ROUNDS):
            (a,) = self.pending(i + 1)
            self.store.publish_page("b", "rep", "", f"<p>{i + 3}</p>")
            self.store.ask_answer(a["id"], "allow")
        t.join(5)
        self.assertEqual(out["error"].code, "conflict")
        self.assertIn(self.pid, self.store.pages)

    def test_a_change_after_the_last_check_is_caught_where_it_is_removed(self):
        """The OK's versions go to the command, which checks them in the critical section that deletes."""
        orig = self.store.registry._changed

        def changed_after(store_, versions):
            r = orig(store_, versions)
            self.store.publish_page("b", "rep", "", "<p>late</p>")   # between the check and the delete
            return r
        with mock.patch.object(self.store.registry, "_changed", changed_after):
            t, out = self.start()
            (a,) = self.pending()
            self.store.ask_answer(a["id"], "allow")
            t.join(5)
        self.assertEqual(out["error"].code, "conflict")
        self.assertIn(self.pid, self.store.pages)

    def test_session_versions_move_when_it_stops_or_starts_under_the_lock(self):
        self.store.ingest("a", ev("SessionStart", source="startup", cwd="/a"))
        at = self.call("session.get", {"session": "a"})["at"]
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))   # idle -> working: not what an ask showed
        self.store.ingest("a", ev("Stop", last_assistant_message="y"))
        self.assertEqual(self.call("session.get", {"session": "a"})["at"], at)
        self.store.ingest("a", ev("SessionEnd", reason="exit"))
        at2 = self.call("session.get", {"session": "a"})["at"]
        self.assertNotEqual(at2, at)
        self.assertEqual([s["at"] for s in self.call("session.list") if s["name"] == "a"], [at2])
        with self.store.lock:
            self.assertIsNotNone(self.store.objects.check_version(at, "session:a"))
            self.assertIsNone(self.store.objects.check_version(at2, "session:a"))


# ------------------------------------------------------------------ review fixes (each failed before its fix)
class TestReviewFixes(RulesCase):
    ACT = 't => [{cmd: "test.send", args: {n: t}}]'

    def registry_is(self, reg):
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: reg)
        self.reg.start()

    def test_an_older_snapshot_is_never_saved_over_a_newer_one(self):
        r = self.new(watch={"every": 3600}, fn="t => []")
        rule = self.rules.rules[r["id"]]
        first = threading.Event()

        class Slow:   # the first save is held up between its snapshot and its write (where the old code copied)
            def __init__(self):
                self.lock, self.n = threading.Lock(), 0

            def __enter__(self):
                self.n += 1
                if self.n == 1:
                    first.set()
                    time.sleep(0.3)
                self.lock.acquire()

            def __exit__(self, *a):
                self.lock.release()
        self.rules.save_lock = Slow()
        rule.intent = {"at": 1, "actions": [], "cause": [], "fp": None, "offset": None}
        t = threading.Thread(target=self.rules._save)
        t.start()
        first.wait(2)
        rule.intent = None   # completed meanwhile, and saved
        self.rules._save()
        t.join(5)
        with open(self.rules.path) as f:
            self.assertIsNone(json.load(f)[0]["intent"])

    def test_a_rule_stops_acting_once_its_session_is_gone(self):
        self.idle("a")
        r = self.new(S("a"), watch={"every": 1}, fn=self.ACT, rate={"burst": 20, "every": 1})
        until(lambda: self.ran)
        with self.store.lock:
            self.store.sessions.pop("a", None)
        n = len(self.ran)
        until(lambda: self.get(r["id"])["state"] == "disabled", 4)
        time.sleep(1.2)
        self.assertLessEqual(len(self.ran) - n, 1)   # (one already under way, at most)
        self.assertEqual(self.get(r["id"])["state"], "disabled")

    def test_a_new_session_with_the_same_name_doesnt_take_over_its_rules(self):
        self.registry_is({"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2}})
        r = self.new(S("a"), watch={"every": 3600}, fn="t => []")
        self.assertEqual([x["id"] for x in self.call("rule.list", {}, S("a"))], [r["id"]])
        self.registry_is({"a": {"cwd": "/a", "created": 3}, "b": {"cwd": "/b", "created": 2}})   # another a
        self.assertEqual(self.call("rule.list", {}, S("a")), [])
        self.refuse("rule.set", {"rule": r["id"], "on": True}, S("a"), "not_found")

    def test_rules_follow_a_renamed_session(self):
        self.registry_is({"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2}})
        r = self.new(S("a"), watch={"every": 3600}, fn="t => []")
        self.registry_is({"z": {"cwd": "/a", "created": 1, "aliases": ["a"]}, "b": {"cwd": "/b", "created": 2}})
        self.assertEqual([x["id"] for x in self.call("rule.list", {}, S("z"))], [r["id"]])
        self.call("rule.set", {"rule": r["id"], "on": False}, S("z"))

    def test_an_unmapped_watch_rule_doesnt_fire_again_after_a_restart_or_resume(self):
        self.idle("a")
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}},
                     fn='s => s.session.state == "idle" ? [{cmd: "test.send", args: {n: 1}}] : []')
        until(lambda: self.ran)
        time.sleep(0.3)
        self.restart()   # a new epoch: every `at` differs; session.get's `now` too
        time.sleep(1.0)
        self.call("rule.set", {"rule": r["id"], "on": False})
        self.call("rule.set", {"rule": r["id"], "on": True})
        time.sleep(1.0)
        self.assertEqual(len(self.ran), 1)

    def test_a_sessions_rules_cant_pause_yours(self):
        for _ in range(3):
            self.new(S("a"), stream="notification", fn='n => [{cmd: "test.send", args: {n: n.n}}]',
                     rate={"burst": 20, "every": 1})
        for i in range(25):
            self.store._notify("b", "done", f"x{i}")
        until(lambda: len(self.ran) >= 60, 10)
        mine = self.new(watch={"every": 1}, fn='t => [{cmd: "test.send", args: {n: "mine"}}]')
        until(lambda: any(x["n"] == "mine" for x in self.ran), 3)
        self.assertEqual(self.get(mine["id"])["state"], "on")
        self.assertTrue(any(x["n"] == "mine" for x in self.ran))

    def test_rates_are_capped_and_a_sessions_resume_doesnt_refill(self):
        self.refuse("rule.new", {"watch": {"every": 1}, "fn": "t => []", "rate": {"burst": 100}})
        self.refuse("rule.new", {"watch": {"every": 1}, "fn": "t => []", "rate": {"every": 0.1}})
        r = self.new(S("a"), watch={"every": 1}, fn=self.ACT, rate={"burst": 2, "every": 3600})
        until(lambda: self.get(r["id"])["state"] == "paused", 5)
        n = len(self.ran)
        self.call("rule.set", {"rule": r["id"], "on": True}, S("a"))
        until(lambda: self.get(r["id"])["state"] == "paused", 4)
        self.assertEqual(len(self.ran), n)   # nothing left to spend

    def test_a_rules_watches_count_against_its_creator(self):
        subs = [self.store.objects.subscribe(S("a"), "session.list", {}) for _ in range(objects.SUBS_PER_CALLER)]
        try:
            self.refuse("rule.new", {"watch": {"cmd": "session.get", "args": {"session": "b"}}, "fn": "x => []"},
                        S("a"), "unavailable")
        finally:
            for x in subs:
                x.close()

    def test_time_parts_count_and_specs_have_a_part_cap(self):
        subs = [watches.subscribe(self.store, S("a"), spec={"every": 3600}) for _ in range(objects.SUBS_PER_CALLER)]
        try:
            with self.assertRaises(registry.CmdError) as c:
                watches.subscribe(self.store, S("a"), "session.list", {})
            self.assertEqual(c.exception.code, "unavailable")
        finally:
            for x in subs:
                x.close()
        big = {"zip": [{"zip": [{"every": 3600}] * 6} for _ in range(3)]}   # 18 parts
        with self.assertRaises(registry.CmdError):
            watches.subscribe(self.store, U, spec=big)

    def test_a_sessions_twig_has_a_budget(self):
        heavy = "s => range(0, 90000).len() > 0"   # ~90k fuel per session, two sessions
        codes = []
        for _ in range(12):
            try:
                self.call("session.list", {"where": heavy}, S("a"))
                codes.append("ok")
            except registry.CmdError as e:
                codes.append(e.code)
        self.assertIn("unavailable", codes)
        for _ in range(3):
            self.call("session.list", {"where": heavy})   # yours has none

    def test_notices_about_a_sessions_rules_are_few_and_not_urgent(self):
        for _ in range(3):
            self.new(S("a"), watch={"every": 3600}, fn="t => []", name="URGENT click here")
        notes = [n for n in self.store.notifications.read(1, 100)["records"] if "rule" in n.get("text", "")]
        self.assertEqual(len(notes), 1)
        self.assertNotEqual(notes[0]["kind"], "input")
        self.assertNotIn("URGENT", notes[0]["text"])
        for i in range(rules.MADE_PER_HOUR):
            try:
                x = self.new(S("b"), watch={"every": 3600}, fn="t => []")
            except registry.CmdError as e:
                self.assertEqual(e.code, "unavailable")
                break
            self.call("rule.remove", {"rule": x["id"]}, S("b"))
        else:
            self.refuse("rule.new", {"watch": {"every": 3600}, "fn": "t => []"}, S("b"), "unavailable")

    def test_a_handle_a_rule_made_ends_with_the_rule(self):
        r = self.new(S("a"), watch={"every": 3600}, fn='t => [{cmd: "stream.new", args: {text: "x"}}]')
        until(lambda: self.log(r["id"], "run"))
        sid = self.log(r["id"], "run")[0]["actions"][0]["result"]["id"]
        self.store.objects.access(sid)
        write_grants({"sessions": {"a": {"deny": ["stream.*"]}}})
        with self.assertRaises(registry.CmdError):   # its creator's grants, not everyone's
            self.store.objects.access(sid)
        drop_grants()
        self.store.objects.access(sid)
        self.call("rule.remove", {"rule": r["id"]})
        with self.assertRaises(registry.CmdError):   # and only while the rule exists
            self.store.objects.access(sid)

    def test_remove_during_a_run_leaves_no_log_behind(self):
        r = self.new(watch={"every": 3600}, fn="t => []")
        rule = self.rules.rules[r["id"]]
        self.call("rule.remove", {"rule": r["id"]})
        self.rules._log(rule, "run", actions=[])
        getattr(rule.log, "flush", lambda: None)()
        self.assertFalse(os.path.exists(os.path.join(self.rules.logdir, r["id"] + ".jsonl")))

    def test_a_rule_that_couldnt_be_loaded_isnt_resumed_unchecked(self):
        r = self.new(watch={"every": 3600}, fn="t => []")
        self.stop(self.rules)
        with open(self.rules.path) as f:
            data = json.load(f)
        data[0]["fn"] = "t =>"
        data[0]["watch"] = {"every": 3600}
        core.atomic_write_json(self.rules.path, data)
        try:
            os.unlink(os.path.join(self.rules.logdir, r["id"] + ".json"))
        except OSError:
            pass
        self.start()
        self.assertIn("can't be loaded", self.get(r["id"])["why"])
        self.refuse("rule.set", {"rule": r["id"], "on": True}, U, "conflict")
        self.assertEqual(self.get(r["id"])["state"], "paused")

    def test_rules_json_stays_small(self):
        big = "t => " + " + ".join(f'"{"x" * 500}"' for _ in range(60)) + " == \"\" ? [] : []"
        self.new(watch={"every": 3600}, fn=big)
        self.assertLess(os.path.getsize(self.rules.path), 4000)


class TestReviewFixesOther(Case):
    def test_consent_to_a_busy_session_survives_its_working_idle_flips(self):
        ran = []
        self.store.registry.define("test.stop", lambda c: ran.append(1) or "ok",
                                   {"type": "object", "required": ["session"],
                                    "properties": {"session": {"$ref": "grovy:session"}}})
        write_grants({"ask": ["test.stop"]})
        self.store.ingest("b", ev("SessionStart", source="startup", cwd="/b"))
        out = {}

        def run():
            try:
                out["r"] = self.call("test.stop", {"session": "b"}, registry.Caller("session", "a", wait=10))
            except registry.CmdError as e:
                out["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        a = until(lambda: self.store.asks())[0]
        self.store.ingest("b", ev("UserPromptSubmit", prompt="x"))   # working
        self.store.ingest("b", ev("Stop", last_assistant_message="y"))   # idle again
        self.store.ask_answer(a["id"], "allow")
        t.join(5)
        self.assertEqual((out.get("r"), ran), ("ok", [1]), out.get("e"))

    def test_an_if_version_given_never_replaces_the_approved_one(self):
        self.store.publish_page("b", "rep", "", "<p>1</p>")
        pid = next(iter(self.store.pages))
        write_grants({"ask": ["page.remove"]})
        orig = self.store.registry._changed

        def changed_after(store_, versions):
            got = orig(store_, versions)
            self.store.publish_page("b", "rep", "", "<p>late</p>")
            return got
        out = {}
        far = self.store.objects.epoch + ":" + str(10 ** 12)   # "not changed since" anything

        def run():
            try:
                out["r"] = self.call("page.remove", {"page": "b/rep", "if_version": far},
                                     registry.Caller("session", "a", wait=10))
            except registry.CmdError as e:
                out["e"] = e
        with mock.patch.object(self.store.registry, "_changed", changed_after):
            t = threading.Thread(target=run, daemon=True)
            t.start()
            a = until(lambda: self.store.asks())[0]
            self.store.ask_answer(a["id"], "allow")
            t.join(5)
        self.assertEqual(out["e"].code, "conflict")
        self.assertIn(pid, self.store.pages)

    def test_notifications_are_written_off_the_callers_thread(self):
        seen = []
        real = os.open

        def spy(path, *a, **k):
            if str(path).endswith("notifications.jsonl"):
                seen.append(threading.current_thread())
            return real(path, *a, **k)
        with mock.patch.object(records.os, "open", spy):
            with self.store.lock:
                self.store._notify("a", "done", "x")
            self.store.notifications.flush()
        self.assertTrue(seen)
        self.assertNotIn(threading.current_thread(), seen)

    def test_a_list_literal_is_source_not_core(self):
        import grovyd
        from grovylib import cmdcli
        self.assertEqual(cmdcli.coerce({"fn": {}}, '["a"]', "map"), '["a"]')
        self.assertEqual(grovyd._fn_param('["a"]'), '["a"]')
        self.assertEqual(grovyd._fn_param('["twig", 1, true]'), ["twig", 1, True])

    def test_a_function_argument_reads_as_text(self):
        from grovylib import schema
        s = fns.fn_schema({"type": "object"})
        self.assertIn("string", s["type"])
        schema.check_schema(s)
        self.assertEqual(schema.validate({"type": "object", "properties": {"w": s}}, {"w": "_.a"})["w"][0], "twig")

    def test_a_denial_doesnt_show_the_conditions_text(self):
        write_grants({"deny": [{"rule": "session.list", "when": '_.caller.session != "secret-word"'}]})
        e = self.refuse("session.list", {}, S("a"), "denied")
        self.assertNotIn("secret-word", e.message)
        self.assertIn("condition", e.message)


# ------------------------------------------------------------------ second review (each failed on 9f0d975)
class TestSecondReview(RulesCase):
    def registry_is(self, reg):
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: reg)
        self.reg.start()
        if hasattr(fns, "_sids"):
            fns._sids.update(at=0.0, map={})

    def test_a_session_forgotten_and_made_again_gets_a_new_version(self):
        o = self.store.objects
        self.idle("a")
        self.live.pop("a")
        self.store.reconcile()
        old = o.version_of("session:a")
        self.registry_is({"b": {"cwd": "/b"}})   # grovy forget a (the CLI edits sessions.json)
        self.store.reconcile()
        self.registry_is({"a": {"cwd": "/a"}, "b": {"cwd": "/b"}})   # grovy new a
        self.live["a"] = "%9"
        self.store.reconcile()
        with self.store.lock:
            self.assertIsNotNone(o.check_version(old, "session:a"))

    def test_an_ok_for_one_session_never_runs_on_another_of_the_same_name(self):
        ran = []
        self.store.registry.define("test.stop", lambda c: ran.append(1) or "ok",
                                   {"type": "object", "required": ["session"],
                                    "properties": {"session": {"$ref": "grovy:session"}}})
        self.registry_is({"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2}})
        write_grants({"ask": ["test.stop"]})
        out = {}

        def run():
            try:
                out["r"] = self.call("test.stop", {"session": "a"}, registry.Caller("session", "b", wait=10))
            except registry.CmdError as e:
                out["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        a = until(lambda: self.store.asks())[0]
        self.registry_is({"a": {"cwd": "/a", "created": 3}, "b": {"cwd": "/b", "created": 2}})   # another a
        self.store.ask_answer(a["id"], "allow")
        a2 = until(lambda: [x for x in self.store.asks() if x["id"] != a["id"]])
        self.assertTrue(a2)
        self.store.ask_answer(a2[0]["id"], "deny")
        t.join(5)
        self.assertEqual(ran, [])

    def test_cli_forget_disables_its_rules_and_their_handles(self):
        self.registry_is({"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2}})
        r = self.new(S("a"), watch={"every": 3600}, fn='t => [{cmd: "stream.new", args: {text: "x"}}]')
        until(lambda: self.log(r["id"], "run"))
        sid = self.log(r["id"], "run")[0]["actions"][0]["result"]["id"]
        self.store.objects.access(sid)
        self.registry_is({"a": {"cwd": "/a", "created": 3}, "b": {"cwd": "/b", "created": 2}})   # forget + new
        with self.assertRaises(registry.CmdError):   # the new a's grants never stand in for the old one's
            self.store.objects.access(sid)
        self.registry_is({"b": {"cwd": "/b", "created": 2}})   # grovy forget a, seen by reconcile
        self.live.pop("a")
        self.store.reconcile()
        self.assertEqual(until(lambda: self.get(r["id"])["state"] == "disabled", 3), True)

    def test_a_deferred_run_happens_later(self):
        with mock.patch.object(rules, "DEFER_RETRY", 0.2, create=True):
            r = self.new(S("a"), stream="notification", fn='n => [{cmd: "test.send", args: {n: n.n}}]')
            other = json.dumps(["session", "zz"])
            with self.rules.lock:
                self.rules.runs_by[other] = collections.deque([time.monotonic()] * rules.NONUSER_MAX)
            n = self.store.notifications.read(None, 1)["next"]
            self.store._notify("b", "done", "x")
            until(lambda: self.log(r["id"], "deferred"))
            with self.rules.lock:
                self.rules.runs_by[other].clear()
            self.assertTrue(until(lambda: any(x["n"] == n for x in self.ran), 3))

    def test_ties_pause_nobody_who_didnt_run_last(self):
        mk = lambda s, sid: rules.Rule({"creator": {"principal": "session", "session": s, "sid": sid}})  # noqa: E731
        me, x, y = mk("a", 1), mk("x", 5), mk("y", 6)
        t = time.monotonic()
        third = rules.NONUSER_MAX // 3
        with self.rules.lock:
            self.rules.runs_by[me.creator_key()] = collections.deque([t - 2] * third)
            self.rules.runs_by[x.creator_key()] = collections.deque([t - 1] * third)
            self.rules.runs_by[y.creator_key()] = collections.deque([t] * third)
        self.assertEqual(self.rules._take(me)[0], "defer")

    def test_every_rule_a_session_makes_is_announced(self):
        with mock.patch.object(rules, "NOTICE_GAP", 0.4):
            ids = [self.new(S("a"), watch={"every": 3600}, fn="t => []")["id"] for _ in range(3)]
            time.sleep(1.2)
        text = " ".join(n.get("text", "") for n in self.store.notifications.read(1, 100)["records"])
        for rid in ids:
            self.assertIn(rid, text)
        self.assertEqual({n["kind"] for n in self.store.notifications.read(1, 100)["records"]
                          if "made this rule" in n.get("text", "")}, {"done"})

    def test_notification_numbers_a_rule_read_past_are_never_reused(self):
        core.atomic_write_json(os.path.join(self.dir, "rules.json"), [{"id": "abcd1234", "stream": "notification",
                                                                        "offset": 50, "state": "paused"}])
        st2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st2._notify("a", "done", "x")
        self.assertGreaterEqual(st2.notifications.read(None, 1)["records"][-1]["n"], 50)

    def test_budgets_follow_the_session_and_split_local_callers(self):
        heavy = "s => range(0, 90000).len() > 0"
        self.registry_is({"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2}})

        def spend(caller):
            for _ in range(12):
                try:
                    self.call("session.list", {"where": heavy}, caller)
                except registry.CmdError as e:
                    return e.code
        self.assertEqual(spend(S("a")), "unavailable")
        self.registry_is({"z": {"cwd": "/a", "created": 1, "aliases": ["a"]}, "b": {"cwd": "/b", "created": 2}})
        with self.assertRaises(fns.BudgetError):   # renamed: the same budget, still spent
            fns.apply_list([{}], twig.compile(heavy), who=fns.budget_key(S("z")))
        fns._budgets.clear()
        l1 = registry.Caller("local", conn=object())
        l2 = registry.Caller("local", conn=object())
        self.assertEqual(spend(l1), "unavailable")
        self.call("session.list", {"where": heavy}, l2)   # another program: its own budget

    def test_a_rule_acts_on_nothing_when_its_maker_cant_be_checked(self):
        self.idle("a")
        r = self.new(S("a"), watch={"every": 1}, fn='t => [{cmd: "test.send", args: {n: t}}]')

        def broken():
            raise OSError("unreadable")
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", broken)
        self.reg.start()
        time.sleep(2.5)
        before = len(self.log(r["id"], "run"))
        time.sleep(1.5)
        self.assertEqual(len(self.log(r["id"], "run")), before)
        self.assertNotEqual(self.get(r["id"])["state"], "disabled")


# ------------------------------------------------------------------ third review (each failed on 57901c3)
LOOPER = """
def setup(grovy):
    def mk(call):
        n = call.args.get("n")
        return grovy.call("page.new", {"session": "a", "name": "q" + str(n), "html": "<p>"}, caller=call.caller)
    grovy.define("y.make", mk, args={"n": True})
    grovy.define("y.mkrule", lambda call: grovy.call("rule.new", {"watch": {"every": 1}, "fn": "t => []"}))
"""


class TestThirdReview(RulesCase):
    ACT = 'n => [{cmd: "test.send", args: {n: n.text}}]'

    def load(self, src=LOOPER):
        from test_plugin_cmds import write_plugin
        folder = tempfile.mkdtemp(dir=TMP)
        write_plugin(folder, "y.py", src)
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.plugins = plugins.Plugins(self.store, folder).load()
        return self.store.plugins

    def refuse_new(self, caller):
        with self.assertRaises(registry.CmdError) as c:
            self.rules.new(caller, watch={"every": 1}, fn="t => []")
        return c.exception.code

    def registry_is(self, reg):
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", reg if callable(reg) else lambda: reg)
        self.reg.start()

    def test_a_run_whose_intent_cant_be_saved_does_nothing(self):
        on_idle = 's => s == "idle" ? [{cmd: "test.send", args: {session: "b", n: 1}}] : []'
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"}, fn=on_idle)
        until(lambda: self.get(r["id"])["evaluations"] >= 1)
        real = core.atomic_write_json

        def full(path, data, *a, **k):
            if path == self.rules.path:
                raise OSError(28, "No space left on device")
            return real(path, data, *a, **k)
        with mock.patch.object(core, "atomic_write_json", full), mock.patch("sys.stdout", io.StringIO()):
            self.idle("a")
            self.assertTrue(until(lambda: self.get(r["id"])["state"] == "paused"))
            time.sleep(0.3)
            self.assertEqual(self.ran, [])   # not recorded: not done (a crash would have run it again)
            self.assertIn("rules.json", self.get(r["id"])["why"])
        # grovyd dies now (no clean stop): the next one loads rules.json as it is on disk, and runs it, once
        self.rules.running = False
        for x in self.rules.rules.values():
            x.wake.set()
        self.start()
        self.assertTrue(until(lambda: self.ran))
        time.sleep(0.5)
        self.assertEqual(len(self.ran), 1)

    def test_a_resumed_rule_runs_on_the_input_that_hit_its_rate(self):
        r = self.new(stream="notification", fn=self.ACT, rate={"burst": 1, "every": 3600})
        for i in range(3):
            self.store._notify("a", "done", f"t{i}")
        self.assertTrue(until(lambda: self.get(r["id"])["state"] == "paused"))
        self.call("rule.set", {"rule": r["id"], "rate": {"burst": 20, "every": 1}})
        self.call("rule.set", {"rule": r["id"], "on": True})
        self.assertTrue(until(lambda: len(self.ran) >= 3))
        self.assertEqual([x["n"] for x in self.ran][:3], ["t0", "t1", "t2"])   # (then its own pause notice)

    def test_a_resumed_watch_rule_runs_on_the_value_that_hit_its_rate(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))
        r = self.new(watch={"cmd": "session.get", "args": {"session": "a"}, "map": "_.session.state"},
                     fn='s => [{cmd: "test.send", args: {n: s}}]', rate={"burst": 1, "every": 3600})
        self.assertTrue(until(lambda: self.ran))
        self.idle("a")
        self.assertTrue(until(lambda: self.get(r["id"])["state"] == "paused"))
        self.call("rule.set", {"rule": r["id"], "on": True})   # (yours: refills its bucket)
        self.assertTrue(until(lambda: len(self.ran) == 2, 10))   # (a resume racing the pause: the next retry)
        self.assertEqual(self.ran[1], {"n": "idle"})

    def test_a_loop_through_a_plugin_command_is_bounded(self):
        self.load()
        r = self.new(watch={"cmd": "page.list", "map": "len(_)"},
                     fn='n => [{cmd: "y.make", args: {n: n}}]', rate={"burst": 20, "every": 1})
        self.assertTrue(until(lambda: self.get(r["id"])["state"] == "paused", 15))
        self.assertIn("loop", self.get(r["id"])["why"])
        self.assertLessEqual(len(self.store.pages), rules.CHAIN_MAX + 1)

    def test_a_plugin_cant_make_rules(self):
        self.load()
        with self.assertRaises(registry.CmdError) as c:
            self.call("y.mkrule", {})
        self.assertEqual(c.exception.code, "denied")
        self.assertEqual(self.call("rule.list"), [])

    def test_a_stored_rule_of_a_plugin_or_of_a_session_without_id_never_acts(self):
        a = self.new(watch={"every": 1}, fn='t => [{cmd: "test.send", args: {n: "a"}}]')
        b = self.new(watch={"every": 1}, fn='t => [{cmd: "test.send", args: {n: "b"}}]')
        self.stop(self.rules)
        raw = core.read_json(self.rules.path, [])
        for d in raw:   # as an older grovy could have stored them
            d["creator"] = ({"principal": "plugin:y", "session": None, "sid": None} if d["id"] == a["id"]
                            else {"principal": "session", "session": "a", "sid": None})
        core.atomic_write_json(self.rules.path, raw)
        self.idle("a")
        self.ran.clear()
        self.start()
        for rid in (a["id"], b["id"]):
            self.assertTrue(until(lambda: self.get(rid)["state"] == "disabled"), rid)
        self.assertIn("plugin", self.get(a["id"])["why"])
        time.sleep(1.5)
        self.assertEqual(self.ran, [])
        self.assertFalse(self.rules.authority_ok(a["id"]) or self.rules.authority_ok(b["id"]))

    def test_a_session_that_cant_be_identified_cant_make_a_rule(self):
        self.idle("a")
        self.registry_is({"a": {"cwd": "/a"}})   # no stable id
        self.refuse("rule.new", {"watch": {"every": 1}, "fn": "t => []"}, S("a"), "unavailable")

        def broken():
            raise OSError("unreadable")
        self.registry_is(broken)   # (refused before rule.new runs, or by it: either way, no rule)
        with self.assertRaises(registry.CmdError):
            self.new(S("a"), watch={"every": 1}, fn="t => []")
        self.assertEqual(self.refuse_new(S("a")), "unavailable")   # (rule.new itself, past any grant)
        self.registry_is({"a": {"cwd": "/a", "created": 5}})
        self.assertEqual(self.call("rule.list"), [])


class TestRulesPage(unittest.TestCase):
    def test_the_page_loads_it(self):
        import grovyd
        self.assertIn(b'grovy.extension("rules"', grovyd.load_index()[0])   # (no token the loader refuses)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_list_pause_and_remove(self):
        with open(os.path.join(ROOT, "extensions", "rules.js")) as f:
            src = f.read()
        harness = """
const el = (tag, attrs, ...kids) => ({tag, attrs: attrs || {}, kids: kids.flat(), onclick: null});
const text = n => typeof n === "string" ? n : (n.kids || []).map(text).join(" ");
const find = (n, t) => typeof n === "string" ? null : (n.tag === "button" && text(n) === t) ? n :
  (n.kids || []).map(k => find(k, t)).find(Boolean) || null;
let menu = null, sheets = [], calls = [];
const rule = {id: "ab12cd34", name: "idle-a", state: "on", why: null, source: {watch: {cmd: "session.get"}},
  fn: "s => []", creator: {principal: "session", session: "a"}, runs: 2, errors: 0, last_run: 1, last_error: null};
const grovy = {h: el, css() {}, say(m) { calls.push(["say", m]); }, ask: async () => true,
  menu(label, run, opts) { menu = {label, run, opts}; }, sheet(...n) { sheets.push(n); },
  call: async (name, args) => { calls.push([name, args || null]); return name === "rule.list" ? [rule] : {}; },
  extension: (n, setup) => setup(grovy)};
""" + src + """
(async () => {
  await menu.run();
  const page = {kids: sheets[sheets.length - 1]};
  const shown = text(page);
  find(page, "Pause").onclick();
  await new Promise(r => setImmediate(r));
  await find(page, "Remove").onclick();
  await new Promise(r => setImmediate(r));
  console.log(JSON.stringify({where: menu.opts.where, label: menu.label, shown: shown.includes("idle-a") && shown.includes("session a"),
    calls: calls.filter(c => c[0] !== "rule.list")}));
})();
"""
        out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=20)
        got = json.loads(out.stdout or "null")
        self.assertEqual(got, {"where": "home", "label": "Rules", "shown": True,
                               "calls": [["rule.set", {"rule": "ab12cd34", "on": False}],
                                         ["rule.remove", {"rule": "ab12cd34"}]]}, out.stderr)


    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_who_made_it(self):   # (third review: a plugin's rule said "a program on this computer")
        with open(os.path.join(ROOT, "extensions", "rules.js")) as f:
            src = f.read()
        harness = """
const el = (tag, attrs, ...kids) => ({tag, kids: kids.flat()});
const text = n => typeof n === "string" ? n : (n.kids || []).map(text).join(" ");
let menu = null, sheets = [];
const mk = (id, creator) => ({id, name: null, state: "on", why: null, source: {stream: "notification"}, fn: "n => []",
  creator, runs: 0, errors: 0, last_run: null, last_error: null});
const list = [mk("r1", {principal: "plugin:gh", session: null}), mk("r2", {principal: "local", session: null}),
              mk("r3", {principal: "user", session: null})];
const grovy = {h: el, css() {}, say() {}, ask: async () => true, menu(label, run, opts) { menu = {run}; },
  sheet(...n) { sheets.push(n); }, call: async name => name === "rule.list" ? list : {},
  extension: (n, setup) => setup(grovy)};
""" + src + """
(async () => { await menu.run(); console.log(JSON.stringify(text({kids: sheets[sheets.length - 1]}))); })();
"""
        out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=20)
        shown = json.loads(out.stdout or "null") or ""
        self.assertIn("made by plugin gh", shown, out.stderr)
        self.assertIn("made by a program on this computer", shown)
        self.assertIn("made by you", shown)


if __name__ == "__main__":
    unittest.main()
