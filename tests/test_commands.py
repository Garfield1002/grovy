"""Commands (docs/commands.md, phase 1): the schema subset, the registry and dispatcher, grovy's first commands, and
the transports (HTTP, the socket, the CLI, grovy.call in Python and the page)."""
from _base import *  # noqa: F401,F403
import inspect
from grovylib import cmdcli, cmdclient, corecmds, registry, schema


class TestSchema(unittest.TestCase):
    S = {"type": "object", "required": ["name"], "properties": {
        "name": {"type": "string", "maxLength": 5},
        "n": {"type": "integer", "minimum": 1, "default": 3},
        "mode": {"enum": ["a", "b"]},
        "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"type": "number"}]},
        "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
        "map": {"type": "object", "additionalProperties": {"type": "integer"}}}}

    def ok(self, v):
        return schema.validate(self.S, v)

    def bad(self, v):
        with self.assertRaises(schema.SchemaError) as c:
            self.ok(v)
        return c.exception

    def test_defaults_are_filled_and_copied(self):
        s = {"type": "object", "properties": {"l": {"type": "array", "default": []}}}
        a, b = schema.validate(s, {}), schema.validate(s, {})
        a["l"].append(1)
        self.assertEqual(b, {"l": []})   # a mutable default is never shared between calls
        self.assertEqual(self.ok({"name": "x"}), {"name": "x", "n": 3})

    def test_types(self):
        self.assertEqual(self.bad({"name": 1}).path, "name")
        self.assertIn("expected integer, got boolean", str(self.bad({"name": "x", "n": True})))   # true is not 1
        self.assertIn("expected integer, got number", str(self.bad({"name": "x", "n": 1.5})))
        self.assertEqual(schema.validate({"type": "number"}, 2), 2)   # an integer is a number
        self.assertIn("at most 5", str(self.bad({"name": "toolong"})))
        self.assertIn("at least 1", str(self.bad({"name": "x", "n": 0})))
        self.assertIn("one of", str(self.bad({"name": "x", "mode": "c"})))

    def test_required_and_unknown_fields(self):
        self.assertEqual(self.bad({}).path, "name")
        e = self.bad({"name": "x", "nmae": 1})
        self.assertIn("unknown field", str(e))
        self.assertIn("did you mean 'name'", str(e))   # errors teach
        self.assertEqual(schema.validate({"type": "object"}, {"any": 1}), {"any": 1})   # a bare object is any object

    def test_tuples_lists_maps(self):
        self.assertEqual(self.ok({"name": "x", "pair": ["a", 1]})["pair"], ["a", 1])
        self.assertIn("tuple of 2", str(self.bad({"name": "x", "pair": ["a"]})))
        self.assertIn("tuple of 2", str(self.bad({"name": "x", "pair": ["a", 1, 2]})))
        self.assertEqual(self.bad({"name": "x", "pair": [1, 1]}).path, "pair[0]")
        self.assertIn("at most 2", str(self.bad({"name": "x", "tags": ["a", "b", "c"]})))
        self.assertEqual(self.bad({"name": "x", "map": {"k": "v"}}).path, "map.k")

    def test_tagged_union(self):
        u = {"oneOf": [{"type": "object", "required": ["tag", "v"], "properties": {"tag": {"const": "ok"}, "v": {"type": "integer"}}},
                       {"type": "object", "required": ["tag"], "properties": {"tag": {"const": "none"}}}]}
        schema.check_schema(u)
        self.assertEqual(schema.validate(u, {"tag": "ok", "v": 1}), {"tag": "ok", "v": 1})
        with self.assertRaises(schema.SchemaError):
            schema.validate(u, {"tag": "ok"})
        with self.assertRaisesRegex(schema.SchemaError, "unknown tag 'err'"):
            schema.validate(u, {"tag": "err"})

    def test_check_schema_keeps_to_the_subset(self):
        for bad in ({"type": "string", "pattern": "a+"},                     # ReDoS: no regexes from plugins
                    {"anyOf": [{"type": "string"}]},
                    {"oneOf": [{"type": "string"}, {"type": "integer"}]},  # only tagged unions
                    {"type": "strng"},
                    {"$ref": "#/defs/x"},                                    # only domain types
                    {"type": "integer", "default": "x"},                     # a default must itself be valid
                    {"type": "object", "properties": {"a": {"minLength": -1}}}):
            with self.assertRaises(ValueError, msg=bad):
                schema.check_schema(bad)
        refs = set()
        schema.check_schema({"type": "object", "properties": {"s": {"$ref": "grovy:session"}}}, refs=refs)
        self.assertEqual(refs, {"grovy:session"})

    def test_nesting_is_bounded(self):
        s, v = {"type": "integer"}, 1
        for _ in range(40):
            s, v = {"type": "array", "items": s}, [v]
        with self.assertRaisesRegex(schema.SchemaError, "nested too deeply"):
            schema.validate(s, v)

    def test_labels(self):
        self.assertEqual(schema.type_label({"$ref": "grovy:session"}), "session")
        self.assertEqual(schema.type_label({"type": "array", "items": {"type": "string"}}), "list of string")
        self.assertEqual(schema.type_label({"enum": ["a", "b"]}), '"a" | "b"')


class TestReviewFixes(unittest.TestCase):
    """Found by the phase-1 reviews; each fails on the commit before its fix."""

    def test_schema_subset_edges(self):
        with self.assertRaises(ValueError):
            schema.check_schema({"type": "object", "properties": [1]})           # not an AttributeError
        for bad in ({"type": "string", "const": 5}, {"enum": ["a", 1], "type": "string"},
                    {"$ref": "grovy:session", "type": "integer"}):
            with self.assertRaises(ValueError, msg=bad):
                schema.check_schema(bad)
        schema.check_schema({"$ref": "grovy:session", "description": "ok"})
        self.assertEqual(schema.validate({"enum": [[1]]}, [1.0]), [1.0])         # equality is JSON's at every depth
        with self.assertRaises(schema.SchemaError):
            schema.validate({"enum": [[1]]}, [True])

    def test_a_command_without_arguments_refuses_any(self):
        reg = registry.Registry()
        reg.define("x.list", lambda c: [])
        with self.assertRaises(registry.CmdError) as c:
            reg.call(None, "x.list", {"sesion": "a"}, registry.Caller.user())
        self.assertEqual(c.exception.code, "invalid")

    def test_a_resolver_bug_is_a_failed_call(self):
        reg = registry.Registry()
        reg.type("t:x", None, lambda v, c, p: {}["boom"])
        reg.define("x.get", lambda c: 1, {"type": "object", "properties": {"x": {"$ref": "t:x"}}})
        with self.assertRaises(registry.CmdError) as c:
            reg.call(None, "x.get", {"x": "a"}, registry.Caller.user())
        self.assertEqual(c.exception.code, "failed")

    DESC = {"name": "x.set", "positional": ["session"], "files": ["html"], "args": {"type": "object", "properties": {
        "session": {"type": "string"}, "force": {"type": "boolean"}, "title": {"type": "string"},
        "html": {"type": "string"}, "note": {"type": ["string", "null"]}, "any": True, "tags": {"type": "array"}}}}

    def test_cli_arguments(self):
        f = os.path.join(TMP, "notes")
        with open(f, "w") as fh:
            fh.write('["from", "file"]')
        p = lambda *w: cmdcli.parse_args(self.DESC, list(w))[0]  # noqa: E731
        self.assertEqual(p("--force", "t1"), {"force": True, "session": "t1"})   # a flag doesn't eat a positional
        self.assertEqual(p("--force", "yes"), {"force": True, "session": "yes"})  # nor one named like a boolean
        self.assertEqual(p("--force", "false", "t1"), {"force": False, "session": "t1"})
        self.assertEqual(p("--force=no", "t1"), {"force": False, "session": "t1"})
        self.assertEqual(p("--title", "@" + f), {"title": "@" + f})                 # text is never read from a file...
        self.assertEqual(p("--html", "@" + f)["html"], '["from", "file"]')           # ...unless the command says so
        self.assertEqual(p("--tags", "@" + f)["tags"], ["from", "file"])            # JSON fields may
        self.assertEqual(p("--note", "hello"), {"note": "hello"})                    # nullable text is text
        self.assertEqual(p("--any", "1"), {"any": 1})                                # a `true` schema: no crash
        self.assertIn("--any", cmdcli._usage(self.DESC))
        for t in ("nan", "inf", "0", "-1", "x"):
            with self.assertRaises(cmdclient.CommandError, msg=t):
                cmdcli.parse_args(self.DESC, ["--timeout", t])
        for t in (float("nan"), float("inf"), 0, -1, True):
            with self.assertRaises(cmdclient.CommandError, msg=t):
                cmdclient.call("x.get", timeout=t)

    def test_typos_with_grovyd_down_are_argparse_errors(self):
        with mock.patch.object(client, "sock_request", side_effect=ConnectionRefusedError(111, "refused")):
            self.assertIsNone(cmdcli.dispatch(["kil", "t1"], {"kill"}))
            self.assertIsNone(cmdcli.dispatch(["page", "share", "x"], {"page"}))   # an older subcommand's own error
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cmdcli.dispatch(["session", "list"], {"kill"}), 6)
            err = io.StringIO()
            with self.assertRaises(SystemExit) as c, mock.patch("sys.stderr", err):
                cli.main(["kil", "t1"])
            self.assertEqual(c.exception.code, 2)
            self.assertIn("invalid choice", err.getvalue())

    def test_the_real_parser_names_the_older_subcommands(self):
        seen = {}
        with mock.patch.object(cmdcli, "dispatch", lambda w, legacy: seen.update(legacy=legacy) or 0):
            self.assertEqual(cli.main(["ls"]), 0)
        self.assertLessEqual({"ls", "new", "kill", "rename", "resume", "page", "x", "hook", "statusline", "tail",
                              "call", "help"}, seen["legacy"])


class TestReviewFixesStore(StoreCase):
    def test_the_socket_gets_no_more_than_the_older_socket_gave(self):
        """Another session, or a caller that can't be tied to one (whatever it claims), sees no session's events,
        pending permissions or queued prompts (only the summary the older `status` message gave). Phase 2: the
        session itself, on its own socket, gets the full view (tests/test_grants.py)."""
        self.store.ingest("b", ev("UserPromptSubmit", prompt="delivered secret"))
        self.store.enqueue("b", "queued secret")
        for caller in (registry.Caller("session", "a"), registry.Caller("local", claimed="b"), registry.Caller("local")):
            got = self.store.registry.call(self.store, "session.get", {"session": "b"}, caller)
            older = {x["name"]: x for x in self.store.list_sessions()}["b"]   # what `status` has always sent
            self.assertEqual(set(got), {"session", "now", "pages", "limited", "at"})
            self.assertEqual(set(got["session"]), set(older))
            self.assertNotIn("queued secret", json.dumps(got))
        full = self.store.registry.call(self.store, "session.get", {"session": "b"}, registry.Caller.user())
        self.assertIn("delivered secret", json.dumps(full["events"]))
        self.assertIn("prompts", full)


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.reg = registry.Registry()

    def test_names_and_duplicates(self):
        for bad in ("stop", "Session.stop", "session.", "a.b.c.d.e", "session stop"):
            with self.assertRaises(ValueError, msg=bad):
                self.reg.define(bad, lambda c: 1)
        self.reg.define("x.get", lambda c: 1)
        with self.assertRaisesRegex(ValueError, "already defined"):
            self.reg.define("x.get", lambda c: 2)
        with self.assertRaisesRegex(ValueError, "schema subset"):
            self.reg.define("x.list", lambda c: 1, {"type": "object", "properties": {"a": {"pattern": "x"}}})
        with self.assertRaisesRegex(ValueError, "not an argument"):
            self.reg.define("x.set", lambda c: 1, positional=["nope"])

    def test_unknown_command_suggests(self):
        self.reg.define("session.list", lambda c: [])
        with self.assertRaises(registry.CmdError) as c:
            self.reg.call(None, "session.lst", {}, registry.Caller.user())
        self.assertEqual(c.exception.code, "not_found")
        self.assertIn("session.list", c.exception.message)
        with self.assertRaises(registry.CmdError):
            self.reg.call(None, None, {}, registry.Caller.user())

    def test_invalid_arguments_carry_the_schema(self):
        args = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
        self.reg.define("x.get", lambda c: c.args["n"] * 2, args)
        self.assertEqual(self.reg.call(None, "x.get", {"n": 2}, registry.Caller.user()), 4)
        for bad in ({}, {"n": "2"}, [1], "x"):
            with self.assertRaises(registry.CmdError) as c:
                self.reg.call(None, "x.get", bad, registry.Caller.user())
            self.assertEqual(c.exception.code, "invalid")
            self.assertEqual(c.exception.data["args"], args)

    def test_failures_stay_in_the_call(self):
        def boom(c):
            raise KeyError("x")
        self.reg.define("x.get", boom)
        self.reg.define("x.list", lambda c: {1, 2})
        self.reg.define("x.set", lambda c: registry.unwrap(409, "busy"))
        for name, code in (("x.get", "failed"), ("x.list", "failed"), ("x.set", "conflict")):
            with self.assertRaises(registry.CmdError) as c:
                self.reg.call(None, name, {}, registry.Caller.user())
            self.assertEqual(c.exception.code, code)
        self.assertEqual(registry.CmdError("nonsense", "m").code, "failed")
        self.assertEqual((registry.CmdError("conflict", "m").http_status, registry.CmdError("conflict", "m").exit_code),
                         (409, 5))

    def test_user_only_needs_the_user(self):
        self.reg.define("x.answer", lambda c: "done", user_only=True)
        self.assertEqual(self.reg.call(None, "x.answer", {}, registry.Caller.user()), "done")
        for caller in (registry.Caller("session", "a"), registry.Caller("local")):
            with self.assertRaises(registry.CmdError) as c:
                self.reg.call(None, "x.answer", {}, caller)
            self.assertEqual(c.exception.code, "denied")

    def test_domain_types_resolve(self):
        seen = []
        self.reg.type("t:thing", {"type": "string", "maxLength": 3},
                      lambda v, c, p: seen.append(p) or v.upper())
        self.reg.define("thing.get", lambda c: c.args, {"type": "object", "properties": {
            "x": {"$ref": "t:thing"}, "xs": {"type": "array", "items": {"$ref": "t:thing"}}}})
        self.assertEqual(self.reg.call(None, "thing.get", {"x": "ab", "xs": ["c"]}, registry.Caller.user()),
                         {"x": "AB", "xs": ["C"]})
        self.assertEqual(seen, ["x", "xs[0]"])
        with self.assertRaises(registry.CmdError) as c:
            self.reg.call(None, "thing.get", {"x": "toolong"}, registry.Caller.user())
        self.assertEqual(c.exception.code, "invalid")


class TestCoreCommands(StoreCase):
    def call(self, name, args=None, caller=None):
        return self.store.registry.call(self.store, name, args or {}, caller or registry.Caller.user())

    def err(self, name, args=None, caller=None):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def test_core_names_use_approved_verbs(self):
        nouns = {"session", "page", "permission", "prompt", "issue", "project", "machine", "extension", "plugin",
                 "theme", "model", "rule", "stream", "grovy", "command", "ask", "notification", "widget", "login", "promise",
                 "search"}
        # user-only: answering what only you may answer (a session never answers its own ask or permission), your
        # consents (trusting a folder, merging into your branch), the phone's own settings, grovy itself
        yours = {"ask.list", "ask.answer", "permission.answer", "model.set", "theme.set", "extension.set",
                 "project.conversation.list", "project.new", "project.start", "project.remove", "issue.new",
                 "issue.finish", "issue.set", "issue.remove", "grovy.report.new", "grovy.restart", "login.get",
                 "stream.list"}
        for name in self.store.registry.names():
            noun, verb = name.split(".", 1)[0], name.rsplit(".", 1)[1]
            self.assertIn(verb, registry.VERBS, name)
            self.assertIn(noun, nouns, name)
            c = self.store.registry.get(name)
            self.assertTrue(c.doc, name)
            self.assertEqual(c.user_only, name in yours, name)

    def test_session_list_and_get(self):
        self.assertEqual(sorted(s["name"] for s in self.call("session.list")), ["a", "b"])
        self.assertEqual(self.call("session.get", {"session": "a"})["session"]["name"], "a")
        e = self.err("session.get", {"session": "c"})
        self.assertEqual(e.code, "not_found")
        self.assertEqual(self.err("session.get", {"session": "pc:a"}).code, "unavailable")
        self.assertEqual(self.err("session.get", {"session": "bad name"}).code, "invalid")
        self.assertEqual(self.err("session.get", {}).code, "invalid")

    def test_self_is_the_calling_session(self):
        inside = registry.Caller("session", "b")
        self.assertEqual(self.call("session.get", {"session": "self"}, inside)["session"]["name"], "b")
        self.assertEqual(self.err("session.get", {"session": "self"}).code, "invalid")   # the phone has no self

    def test_stop_resume_rename_use_the_store(self):
        did = []

        class Fake:
            kill = staticmethod(lambda n: did.append(("kill", n)))
            resume = staticmethod(lambda n: did.append(("resume", n)) or "resumed")
            rename = staticmethod(lambda o, n: did.append(("rename", o, n)))
        self.store.lifecycle = Fake()
        self.assertEqual(self.call("session.stop", {"session": "a"}), {"session": "a", "status": "stopped"})
        self.assertEqual(self.call("session.resume", {"session": "a"})["status"], "resumed")
        self.assertEqual(self.err("session.rename", {"session": "a", "name": "b"}).code, "conflict")   # taken
        self.assertEqual(self.err("session.rename", {"session": "a", "name": "no way"}).code, "invalid")

        def boom(n):
            raise RuntimeError("tmux said no")
        Fake.kill = staticmethod(boom)
        e = self.err("session.stop", {"session": "b"})
        self.assertEqual((e.code, e.message), ("conflict", "tmux said no"))
        self.assertEqual(did, [("kill", "a"), ("resume", "a")])

    def test_pages(self):
        p = self.call("page.new", {"session": "a", "name": "report", "html": "<p>hi</p>"})
        self.assertEqual((p["name"], p["version"], p["shared"]), ("report", 1, False))
        self.assertEqual(self.call("page.new", {"session": "a", "name": "report", "html": "<p>2</p>"})["version"], 2)
        token = self.store.share_page(p["id"], True)[1]["share"]
        [listed] = self.call("page.list", {"session": "a"})
        self.assertEqual((listed["id"], listed["shared"]), (p["id"], True))
        self.assertNotIn("share", listed)   # the share link's secret is the phone's alone
        self.assertNotIn(token, json.dumps(self.call("session.get", {"session": "a"})))
        self.assertNotIn(token, json.dumps(self.call("page.get", {"page": p["id"]})))
        self.assertEqual(self.call("page.list", {"session": "b"}), [])
        inside = registry.Caller("session", "a")
        self.assertEqual(self.call("page.get", {"page": "report"}, inside)["id"], p["id"])
        self.assertEqual(self.call("page.get", {"page": "a/report"})["id"], p["id"])
        self.assertEqual(self.err("page.get", {"page": "report"}).code, "invalid")   # whose? the phone must say
        self.assertEqual(self.err("page.get", {"page": "b/report"}).code, "not_found")
        self.assertEqual(self.err("page.new", {"session": "a", "name": "bad name!", "html": ""}).code, "invalid")
        self.assertEqual(self.call("page.remove", {"page": p["id"]})["status"], "removed")
        self.assertEqual(self.err("page.get", {"page": p["id"]}).code, "not_found")

    def test_introspection(self):
        names = [c["name"] for c in self.call("command.list")]
        self.assertIn("session.stop", names)
        self.assertEqual({c["name"] for c in self.call("command.list", {"noun": "page"})},
                         {"page.list", "page.get", "page.new", "page.remove"})
        d = self.call("command.get", {"name": "session.rename"})
        self.assertEqual((d["positional"], d["destructive"]), (["session", "name"], False))
        self.assertTrue(self.call("command.get", {"name": "session.stop"})["destructive"])
        self.assertIn("session.stop", self.err("command.get", {"name": "session.stp"}).message)
        self.assertEqual(self.store.registry.complete(self.store, "grovy:session", "", registry.Caller("session", "a")),
                         ["self", "a", "b"])
        self.assertEqual(self.store.registry.complete(self.store, "grovy:nope", "", registry.Caller.user()), [])


class FakePeers:
    """Like peers.Peers for pins: falsy with no machines, each machine's listed() sessions."""
    def __init__(self, listed):
        self.peers = {m: type("P", (), {"listed": staticmethod(lambda names=names: [{"name": n} for n in names])})()
                      for m, names in listed.items()}

    def __bool__(self):
        return bool(self.peers)


class TestPins(StoreCase):
    """Pinned sessions are the daemon's (session.set), not one browser's: every device and the CLI see them."""
    def call(self, name, args=None, caller=None):
        return self.store.registry.call(self.store, name, args or {}, caller or registry.Caller.user())

    def pinned(self):
        return {s["name"] for s in self.call("session.list") if s["pinned"]}

    def test_set_lists_and_persists(self):
        self.assertEqual(self.pinned(), set())
        self.assertEqual(self.call("session.set", {"session": "b", "pinned": True}), {"session": "b", "pinned": True})
        self.assertEqual(self.pinned(), {"b"})
        self.assertTrue(self.call("session.get", {"session": "b"})["session"]["pinned"])
        self.assertEqual(self.call("session.set", {"session": "b"}), {"session": "b", "pinned": True})  # nothing given
        again = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        self.assertEqual(again.pins, ["b"])   # survives a daemon restart
        self.call("session.set", {"session": "b", "pinned": False})
        self.assertEqual(self.pinned(), set())
        with self.assertRaises(registry.CmdError) as c:
            self.call("session.set", {"session": "zz", "pinned": True})
        self.assertEqual(c.exception.code, "not_found")

    def test_rename_moves_and_remove_drops_the_pin(self):
        class Fake:
            rename = staticmethod(lambda o, n: None)
        self.store.lifecycle = Fake()
        self.call("session.set", {"session": "a", "pinned": True})
        self.call("session.rename", {"session": "a", "name": "c"})
        self.assertEqual(self.store.pins, ["c"])
        self.assertTrue(self.call("session.get", {"session": "c"})["session"]["pinned"])
        self.assertEqual(self.call("session.remove", {"session": "c"})["status"], "removed")
        self.assertEqual(self.store.pins, [])

    def test_remove_refuses_a_running_session(self):
        with self.assertRaises(registry.CmdError) as c:
            self.call("session.remove", {"session": "a"})
        self.assertEqual(c.exception.code, "conflict")
        self.assertTrue(self.store.registry.get("session.remove").destructive)

    def test_another_machines_session_is_pinned_here(self):
        with self.assertRaises(registry.CmdError) as c:   # no such machine
            self.call("session.set", {"session": "pc:x", "pinned": True})
        self.assertEqual(c.exception.code, "not_found")
        self.store.peers = FakePeers({"pc": ["pc:x"]})
        try:
            self.assertEqual(self.call("session.set", {"session": "pc:x", "pinned": True}),
                             {"session": "pc:x", "pinned": True})
            self.assertEqual(self.store.pins, ["pc:x"])
            with self.assertRaises(registry.CmdError) as c:   # a name that machine doesn't list can't be pinned
                self.call("session.set", {"session": "pc:nope", "pinned": True})
            self.assertEqual(c.exception.code, "not_found")
            with self.assertRaises(registry.CmdError) as c:   # every other command still refuses one
                self.call("session.stop", {"session": "pc:x"})
            self.assertEqual(c.exception.code, "unavailable")
            self.store.peers = FakePeers({})   # no peers configured: falsy, like the real Peers
            with self.assertRaises(registry.CmdError) as c:   # (a name not pinned: pc:x itself stays unpinnable)
                self.call("session.set", {"session": "pc:y", "pinned": False})
            self.assertEqual(c.exception.code, "not_found")
        finally:
            self.store.peers = None

    def test_renaming_another_machines_session_through_the_hub_moves_its_pin(self):
        """The page used to unpin the old name and pin the new one; the new one wasn't in the peer's list yet (the hub
        refreshes it later), so the pin was lost. The hub moves it when it forwards the rename."""
        hub = peers.Peers(self.store, path=os.path.join(self.dir, "nope.json"), start=False)

        class Peer:
            name = "pc"
            conf = {}

            def call(self, method, path, body, headers=None):
                return 200, {"status": body["name"]}

            def listed(self):
                return [{"name": "pc:old"}]   # stale: doesn't know the new name yet
        hub.peers = {"pc": Peer()}
        self.store.peers = hub
        try:
            self.call("session.set", {"session": "pc:old", "pinned": True})
            code, obj = hub.handle_post("/api/sessions/pc:old/rename", {"name": "new"})
            self.assertEqual((code, obj["status"]), (200, "pc:new"))
            self.assertEqual(self.store.pins, ["pc:new"])
            self.assertEqual(core.read_json(self.store.pins_path, None), ["pc:new"])
        finally:
            self.store.peers = None

    def test_a_removed_machines_pins_can_be_unpinned_and_are_tidied(self):
        self.store.peers = FakePeers({"pc": ["pc:x"]})
        try:
            self.call("session.set", {"session": "pc:x", "pinned": True})
            self.store.peers = FakePeers({})   # pc taken out of peers.json
            self.assertEqual(self.call("session.set", {"session": "pc:x", "pinned": False}),
                             {"session": "pc:x", "pinned": False})
            self.assertEqual(self.store.pins, [])
            self.store.peers = FakePeers({"pc": ["pc:x"]})
            self.call("session.set", {"session": "pc:x", "pinned": True})
            self.store.peers = FakePeers({"other": []})
            self.store.reconcile()   # peers.json read fine, without pc: its pins go
            self.assertEqual(self.store.pins, [])
            self.store.peers = FakePeers({"pc": ["pc:x"]})
            self.call("session.set", {"session": "pc:x", "pinned": True})
            broken = FakePeers({})
            broken.problems = ["peers.json: not JSON"]
            self.store.peers = broken
            self.store.reconcile()   # a broken peers.json wipes nothing
            self.assertEqual(self.store.pins, ["pc:x"])
        finally:
            self.store.peers = None

    def test_at_the_cap_new_pins_are_refused_not_evicting(self):
        self.store.pins = [f"s{i}" for i in range(manage.PINS_MAX)]
        with self.assertRaises(registry.CmdError) as c:
            self.call("session.set", {"session": "a", "pinned": True})
        self.assertEqual(c.exception.code, "conflict")
        self.assertEqual(self.store.pins[0], "s0")   # nobody's pin was dropped
        self.assertNotIn("a", self.store.pins)

    def test_forget_from_the_cli_drops_the_pin(self):
        """`grovy forget` edits sessions.json; reconcile then forgets the session: its pin must go too, or a later
        session reusing the name starts pinned."""
        self.call("session.set", {"session": "b", "pinned": True})
        self.live.pop("b")
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}}):
            self.store.reconcile()
        self.assertEqual(self.store.pins, [])
        self.assertEqual(core.read_json(self.store.pins_path, None), [])

    def test_pins_follow_an_offline_rename_and_drop_gone_sessions_at_start(self):
        self.call("session.set", {"session": "a", "pinned": True})
        self.call("session.set", {"session": "b", "pinned": True})
        self.store.pins.append("zz")   # a session that is gone
        self.store._save_pins()
        reg = {"c": {"cwd": "/a", "aliases": ["a"]}, "b": {"cwd": "/b"}}   # renamed a -> c while grovyd was down
        with mock.patch.object(sessions, "registry", lambda: reg):
            again = store.Store(self.dir, tmux_live=lambda: {"c": "%1", "b": "%2"}, paste=lambda *a, **k: None)
            self.assertEqual(again.pins, ["c", "b"])
            again.reconcile()
            self.assertEqual(again.pins, ["c", "b"])
            self.assertEqual({s["name"] for s in again.list_sessions() if s["pinned"]}, {"c", "b"})

    def test_page_picker_completes_session_slash_name(self):
        self.store.publish_page("a", "report", None, "<p>x</p>")
        self.assertEqual(self.store.registry.complete(self.store, "grovy:page", "a/", registry.Caller.user()),
                         ["a/report"])


class TestCommandCli(unittest.TestCase):
    DESC = {"name": "x.set", "positional": ["session", "n"], "files": ["text"], "args": {"type": "object", "properties": {
        "session": {"$ref": "grovy:session"}, "n": {"type": "integer"}, "on": {"type": "boolean"},
        "tags": {"type": "array"}, "text": {"type": "string"}}}}

    def parse(self, *words):
        return cmdcli.parse_args(self.DESC, list(words))

    def test_positional_options_and_types(self):
        self.assertEqual(self.parse("t1", "3")[0], {"session": "t1", "n": 3})
        self.assertEqual(self.parse("--n", "3", "t1")[0], {"n": 3, "session": "t1"})
        self.assertEqual(self.parse("t1", "--on")[0], {"session": "t1", "on": True})
        self.assertEqual(self.parse("t1", "--no-on")[0], {"session": "t1", "on": False})
        self.assertEqual(self.parse("t1", "--on", "false")[0], {"session": "t1", "on": False})
        self.assertEqual(self.parse("--tags=[1,2]")[0], {"tags": [1, 2]})
        self.assertEqual(self.parse("--text", "@@x")[0], {"text": "@x"})
        self.assertEqual(self.parse("--text", "007")[0], {"text": "007"})   # text stays text
        a, o = self.parse("t1", "--json", "--timeout", "5")
        self.assertEqual((a, o), ({"session": "t1"}, {"json": True, "timeout": 5.0, "wait": None}))
        for bad in (("t1", "2", "extra"), ("--nope", "1"), ("--n", "x"), ("--n",), ("--timeout", "0")):
            with self.assertRaises(cmdclient.CommandError, msg=bad):
                self.parse(*bad)

    def test_at_file(self):
        f = os.path.join(TMP, "page-arg.html")
        with open(f, "w") as fh:
            fh.write("<p>from a file</p>")
        self.assertEqual(self.parse("--text", "@" + f)[0], {"text": "<p>from a file</p>"})
        with self.assertRaises(cmdclient.CommandError):
            self.parse("--text", "@/nonexistent/x")

    def test_render(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cmdcli.render({"columns": ["name", "state"]}, [{"name": "a", "state": "idle", "cwd": "/x"}])
            cmdcli.render({}, "plain text")
            cmdcli.render({}, {"k": [1]})
        text = out.getvalue()
        self.assertIn("NAME", text)
        self.assertNotIn("/x", text)   # only the command's columns
        self.assertIn("plain text", text)
        self.assertIn("k  [1]", text)   # a record: `key  value` lines (grovylib/render.py)

    def test_older_subcommands_win(self):
        legacy = {"page", "ls", "kill"}
        with mock.patch.object(cmdcli, "lookup", side_effect=AssertionError("asked")):
            self.assertIsNone(cmdcli.dispatch(["page", "publish", "f.html"], legacy))
            self.assertIsNone(cmdcli.dispatch(["page", "ls"], legacy))
            self.assertIsNone(cmdcli.dispatch(["kill", "t1"], legacy))
            self.assertIsNone(cmdcli.dispatch(["--help"], legacy))
        with mock.patch.object(cmdcli, "lookup", return_value=("page.list", [], {"name": "page.list"})), \
                mock.patch.object(cmdcli, "run", return_value=0) as run:
            self.assertEqual(cmdcli.dispatch(["page", "list"], legacy), 0)
            run.assert_called_once()

    def test_daemon_down_is_unavailable(self):
        with mock.patch.object(client, "sock_request", side_effect=ConnectionRefusedError(111, "refused")):
            with self.assertRaises(cmdclient.CommandError) as c:
                cmdclient.call("session.list")
            self.assertEqual((c.exception.code, c.exception.exit_code), ("unavailable", 6))
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                self.assertEqual(cmdcli.dispatch(["session", "list"], set()), 6)
            self.assertIn("isn't reachable", err.getvalue())

    def test_a_slow_answer_is_not_a_dead_daemon(self):
        with mock.patch.object(client, "sock_request", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(cmdclient.CommandError, "no answer within 2s"):
                cmdclient.call("session.list", timeout=2)

    def test_library_call(self):
        sent = []
        with mock.patch.object(client, "sock_request", lambda m, timeout: sent.append((m, timeout)) or {"result": [1]}), \
                mock.patch.dict(os.environ, {"GROVY_SESSION": "t1"}):
            self.assertEqual(grovy.call("x.get", {"a": 1}, b=2, timeout=9), [1])
            grovy.call("command.get", name="session.list", args=3)   # a command's own `name` and `args`
        (msg, timeout), (msg2, _) = sent
        self.assertEqual((msg["type"], msg["name"], msg["args"], msg["session"], timeout),
                         ("cmd", "x.get", {"a": 1, "b": 2}, "t1", 9))
        self.assertEqual((msg2["name"], msg2["args"]), ("command.get", {"name": "session.list", "args": 3}))
        with mock.patch.object(client, "sock_request", lambda m, timeout: {"error": {"code": "denied", "message": "no"}}):
            with self.assertRaises(grovy.CommandError) as c:
                grovy.call("x.get")
            self.assertEqual((c.exception.code, c.exception.message), ("denied", "no"))


class TestCommandHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        cls.store.reconcile()
        cls.store.registry.define("test.answer", lambda c: "mine", user_only=True)
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, "tok"
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.reg.stop()

    def req(self, path, body=None, token="tok"):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if data is not None else {}
        if token:
            h["Authorization"] = "Bearer " + token
        r = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_call_and_errors(self):
        code, j = self.req("/api/cmd/session.list", {})
        self.assertEqual((code, [s["name"] for s in j["result"]]), (200, ["a"]))
        code, j = self.req("/api/cmd/session.get", {"session": "zz"})
        self.assertEqual((code, j["error"]["code"]), (404, "not_found"))
        code, j = self.req("/api/cmd/session.get", {"sesion": "a"})
        self.assertEqual((code, j["error"]["code"]), (400, "invalid"))
        self.assertIn("did you mean 'session'", j["error"]["message"])
        code, j = self.req("/api/cmd/nope.list", {})
        self.assertEqual(code, 404)
        self.assertEqual(self.req("/api/cmd/session.list", {}, token=None)[0], 401)

    def test_the_phone_is_the_user(self):
        self.assertEqual(self.req("/api/cmd/test.answer", {}), (200, {"result": "mine"}))
        self.assertEqual(self.req("/api/cmd/ask.list", {}), (200, {"result": []}))   # phase 2: the asks are yours
        code, j = self.req("/api/cmd/ask.answer", {"ask": "nope", "decision": "allow"})
        self.assertEqual((code, j["error"]["code"]), (404, "not_found"))

    def test_other_machines_sessions_are_listed_with_this_daemons_pins(self):
        listed = [{"name": "pc:x", "pinned": False}, {"name": "pc:y", "pinned": True}]   # the peer's own flags

        class Peers(FakePeers):
            def merge_sessions(self, local):
                return local + [dict(x) for x in listed]

            def status(self):
                return {"peers": []}

            def shared(self, path):
                return None

            def handle_get(self, *a, **k):
                return None
        self.store.peers = Peers({"pc": ["pc:x", "pc:y"]})
        try:
            with self.store.lock:
                self.store.pins = ["pc:x"]
            code, j = self.req("/api/sessions")
            self.assertEqual(code, 200)
            self.assertEqual({s["name"]: s["pinned"] for s in j["sessions"]}, {"a": False, "pc:x": True, "pc:y": False})
            self.assertEqual(listed[0]["pinned"], False)   # the peer's copy isn't changed
        finally:
            self.store.peers = None
            with self.store.lock:
                self.store.pins = []

    def test_describe(self):
        code, j = self.req("/api/cmd")
        self.assertEqual(code, 200)
        self.assertIn("session.stop", [c["name"] for c in j["commands"]])
        self.assertIn("grovy:session", j["types"])
        code, j = self.req("/api/cmd/session.rename")
        self.assertEqual((code, j["positional"]), (200, ["session", "name"]))
        self.assertEqual(self.req("/api/cmd/no.such")[0], 404)
        code, j = self.req("/api/cmd-complete?type=grovy:session&prefix=")
        self.assertEqual(j["result"], ["a"])


class TestCommandSocket(unittest.TestCase):
    """The real socket: the CLI and a script in subprocesses, talking to a real SockServer."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        self.reg.start()
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.store.reconcile()
        self.store.registry.define("test.answer", lambda c: "mine", user_only=True)
        self.env = dict(os.environ, GROVY_STATE_DIR=self.sdir, GROVY_SESSION="a", PYTHONPATH=ROOT)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.sock = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.sock.store, self.sock.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()

    def tearDown(self):
        self.sock.shutdown()
        self.sock.server_close()
        self.reg.stop()

    def cli(self, *args, stdin=""):
        return subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), *args], input=stdin, env=self.env,
                              capture_output=True, text=True, timeout=20)

    def test_noun_verb(self):
        r = self.cli("session", "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NAME", r.stdout)
        r = self.cli("session", "get", "self", "--json")
        self.assertEqual(json.loads(r.stdout)["session"]["name"], "a")
        self.assertNotIn("events", json.loads(r.stdout))   # the socket isn't you (yet)
        r = self.cli("session", "get", "zz", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (3, "not_found"))
        r = self.cli("session", "get", "zz")
        self.assertEqual(r.returncode, 3)
        self.assertIn("no session 'zz'", r.stderr)

    def test_the_older_page_socket_never_returns_a_share_secret(self):
        code, p = self.store.publish_page("a", "rep", "", "<p>1</p>")
        token = self.store.share_page(p["id"], True)[1]["share"]
        for msg in ({"type": "page", "op": "ls", "session": "a"},
                    {"type": "page", "op": "publish", "session": "a", "name": "rep", "html": "<p>2</p>"}):
            with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
                reply = client.sock_request(msg)
            self.assertNotIn(token, json.dumps(reply), msg["op"])
            self.assertIn("ok", reply)
        r = self.cli("page", "ls")
        self.assertIn("shared", r.stdout)   # the CLI still says which are shared

    def test_pages_from_a_session(self):
        page = os.path.join(self.sdir, "p.html")
        with open(page, "w") as f:
            f.write("<p>hi</p>")
        r = self.cli("page", "new", "self", "rep", "--html", "@" + page, "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["name"], "rep")
        r = self.cli("page", "list", "--json")
        self.assertEqual([p["name"] for p in json.loads(r.stdout)], ["rep"])
        self.assertEqual(self.cli("page", "ls").returncode, 0)   # the older form still works
        self.assertEqual(self.cli("page", "remove", "rep").returncode, 0)
        self.assertEqual(self.store.list_pages(), [])

    def test_call_help_and_script(self):
        r = self.cli("call", "session.get", '{"session": "a"}', "--compact")
        self.assertEqual(json.loads(r.stdout)["session"]["name"], "a")
        r = self.cli("call", "session.get", "{nope")
        self.assertEqual(r.returncode, 2)
        r = self.cli("help")
        self.assertIn("session", r.stdout)
        self.assertIn("rename", r.stdout)
        r = self.cli("help", "session.rename")
        self.assertIn("grovy session rename SESSION NAME", r.stdout, r.stderr)
        self.assertEqual(self.cli("help", "nope.thing").returncode, 3)
        self.assertIn("rename", self.cli("session").stdout)   # a bare noun: what can be done to one
        script = "import grovy\nprint([s['name'] for s in grovy.call('session.list')])\n"
        r = subprocess.run([sys.executable, "-c", script], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.stdout.strip(), "['a']", r.stderr)

    def test_the_shared_socket_is_never_the_user(self):
        """Phase 2: whatever its environment, nothing on the shared socket is the user (the phone is)."""
        for env in (self.env, {k: v for k, v in self.env.items() if k != "GROVY_SESSION"}):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), "call", "test.answer"],
                               env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (4, "denied"))

    def test_a_watch_is_who_the_socket_says_not_what_the_message_claims(self):
        """Merging phases 2 and 3: a static SockHandler._caller(msg) (phase 3's) shadowed phase 2's _caller(store),
        so watches (and every message) took the claimed session as identity. A caller on the shared socket outside
        every pane, claiming session a, is `local`: its watch of session a gets the limited view, never a's own."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            s.connect(core.sock_path())
        try:
            s.sendall(json.dumps({"type": "watch", "cmd": "session.get", "args": {"session": "a"},
                                  "session": "a"}).encode() + b"\n")
            first = json.loads(s.makefile().readline())
        finally:
            s.close()
        self.assertTrue(first["result"]["limited"], first)
        self.assertNotIn("events", first["result"])
        self.assertFalse(isinstance(inspect.getattr_static(grovyd.SockHandler, "_caller"), staticmethod))


class TestPageCall(unittest.TestCase):
    def test_grovy_call_is_documented_and_present(self):
        with open(os.path.join(ROOT, "index.html")) as f:
            html = f.read()
        self.assertIn('api("/api/cmd/" + encodeURIComponent(name)', html)
        with open(os.path.join(ROOT, "examples", "custom.js")) as f:
            doc = f.read()
        self.assertIn("grovy.call(name, args?, {machine}?)", doc)
        for api in ("define(name, run, opts)", "interactive(name, fn)"):   # phase 4, documented beside call
            self.assertIn(api, html)
        self.assertIn("grovy.define(name, run, {doc, label, args})", doc)
        self.assertIn("grovy.interactive(name, fn)", doc)


if __name__ == "__main__":
    unittest.main()
