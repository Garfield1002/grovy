"""Phase 2 of the commands design: who is calling (per-session sockets, the shared socket's process check), grants
(allow / ask / deny), asks on the phone, and the older socket messages a session may still send."""
from _base import *  # noqa: F401,F403
import stat
from grovylib import asks, grants, identity, registry


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))
    os.replace(tmp, p)   # a new inode: the cache sees the change even within one mtime tick


def drop_grants():
    try:
        os.unlink(grants.path())
    except FileNotFoundError:
        pass


S = lambda name: registry.Caller("session", name)   # noqa: E731


class GrantsCase(unittest.TestCase):
    def setUp(self):
        drop_grants()
        self.addCleanup(drop_grants)


class TestRules(GrantsCase):
    def decide(self, sets, name, resources, caller=None):
        return grants.decide(sets, name, [(t, [v] if isinstance(v, str) else v) for t, v in resources],
                             caller or S("a"))[0]

    def rules(self, **kw):
        return [grants.parse(kw, "test")[0]]

    def test_syntax_and_globs(self):
        for bad in ("", "Session.stop", "session.stop()", "a(b", 3, "session stop"):
            with self.assertRaises(grants.GrantsError, msg=bad):
                grants.Rule(bad)
        r = grants.Rule("session.*")
        self.assertTrue(r.matches("session.stop", ["t1"], S("a")))
        self.assertTrue(r.matches("session.list", None, S("a")))
        self.assertFalse(r.matches("page.list", None, S("a")))
        r = grants.Rule("session.stop(t*)")
        self.assertTrue(r.matches("session.stop", ["t1"], S("a")))
        self.assertFalse(r.matches("session.stop", ["x1"], S("a")))
        self.assertFalse(r.matches("session.stop", None, S("a")))   # a resource rule never covers a call without one
        r = grants.Rule("files.remove(/home/*/dev/**)")   # paths, once there is a path type
        self.assertTrue(r.matches("files.remove", ["/home/me/dev/a/b.py"], S("a")))
        self.assertFalse(r.matches("files.remove", ["/home/me/x/dev/a"], S("a")))
        r = grants.Rule("page.remove(self/*)")
        self.assertTrue(r.matches("page.remove", ["0" * 32, "a/rep"], S("a")))
        self.assertFalse(r.matches("page.remove", ["0" * 32, "b/rep"], S("a")))
        self.assertFalse(grants.Rule("session.stop(self)").matches("session.stop", ["a"], registry.Caller("local", claimed="a")))

    def test_precedence(self):
        sets = self.rules(allow=["*"], ask=["session.stop"], deny=["session.stop(prod*)"])
        self.assertEqual(self.decide(sets, "session.list", []), "allow")
        self.assertEqual(self.decide(sets, "session.stop", [("grovy:session", "t1")]), "ask")
        self.assertEqual(self.decide(sets, "session.stop", [("grovy:session", "prod1")]), "deny")
        # several resources: any deny denies, any ask asks once
        self.assertEqual(self.decide(sets, "session.stop", [("grovy:session", "t1"), ("grovy:session", "prod1")]), "deny")
        d, why = grants.decide(sets, "session.stop", [("grovy:session", ["t1"]), ("grovy:session", ["t2"])], S("a"))
        self.assertEqual(d, "ask")
        self.assertIn("t1", why)
        self.assertIn("t2", why)
        # nothing matched: deny
        self.assertEqual(self.decide(self.rules(allow=["page.*"]), "session.stop", [("grovy:session", "t1")]), "deny")

    def test_sources_and_defaults(self):
        reg = registry.Registry()
        reg.define("x.stop", lambda c: "stopped")
        reg.define("x.answer", lambda c: "answered", user_only=True)
        caller = S("a")
        self.assertEqual(reg.authorize(None, caller, "x.stop", []), "allow")   # defaults are permissive
        write_grants({"deny": ["x.stop"]})
        self.assertEqual(reg.authorize(None, caller, "x.stop", []), "deny")
        write_grants({"defaults": False, "allow": ["x.list"]})
        self.assertEqual(reg.authorize(None, caller, "x.stop", []), "deny")
        write_grants({"sessions": {"a": {"ask": ["x.stop"]}}})
        self.assertEqual(reg.authorize(None, caller, "x.stop", []), "ask")
        self.assertEqual(reg.authorize(None, S("b"), "x.stop", []), "allow")
        # the user is never subject to grants
        write_grants({"defaults": False, "deny": ["*"]})
        self.assertEqual(reg.authorize(None, registry.Caller.user(), "x.stop", []), "allow")

    def test_never_grantable(self):
        reg = registry.Registry()
        reg.define("x.answer", lambda c: "answered", user_only=True)
        reg.define("grant.set", lambda c: "set")
        write_grants({"allow": ["*", "x.answer", "grant.set"], "sessions": {"a": {"allow": ["x.answer"]}}})
        for name in ("x.answer", "grant.set"):
            self.assertEqual(reg.authorize(None, S("a"), name, []), "deny")
            with self.assertRaises(registry.CmdError) as c:
                reg.call(None, name, {}, S("a"))
            self.assertEqual(c.exception.code, "denied")
            self.assertEqual(reg.call(None, name, {}, registry.Caller.user()), name.split(".")[1] + ("ed" if name == "x.answer" else ""))

    def test_a_broken_grants_file_fails_closed(self):
        reg = registry.Registry()
        reg.define("x.list", lambda c: [], read=True)
        for bad in ("{nope", '{"allow": "x.list"}', '{"deny": ["bad rule"]}', '{"sessions": {"a": []}}', "[]"):
            write_grants(bad)
            d, why = reg.decide(None, S("a"), "x.list", [])
            self.assertEqual(d, "deny", bad)
            self.assertIn("grants", why)
            self.assertEqual(reg.authorize(None, registry.Caller.user(), "x.list", []), "allow")


class TestGrantsOnCommands(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)

    def call(self, name, args, caller):
        return self.store.registry.call(self.store, name, args, caller)

    def test_resources_from_domain_types_and_self(self):
        write_grants({"deny": ["session.rename(b)", "page.remove(b/*)"]})
        with self.assertRaises(registry.CmdError) as c:
            self.call("session.rename", {"session": "b", "name": "c"}, S("a"))
        self.assertEqual(c.exception.code, "denied")
        self.assertIn("session.rename(b)", c.exception.message)
        self.store.publish_page("b", "rep", "", "<p>1</p>")
        self.store.publish_page("a", "rep", "", "<p>1</p>")
        with self.assertRaises(registry.CmdError):
            self.call("page.remove", {"page": "b/rep"}, S("a"))
        self.call("page.remove", {"page": "rep"}, S("a"))   # its own: allowed
        self.assertEqual([p["session"] for p in self.store.list_pages()], ["b"])

    def test_per_session_grants_from_the_registry(self):
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: {
            "a": {"cwd": "/a", "grants": {"defaults": False, "allow": ["session.list", "session.get(self)"]}},
            "b": {"cwd": "/b"}})
        self.reg.start()
        self.assertEqual(len(self.call("session.list", {}, S("a"))), 2)
        self.call("session.get", {"session": "self"}, S("a"))
        with self.assertRaises(registry.CmdError):
            self.call("session.get", {"session": "b"}, S("a"))
        self.call("session.get", {"session": "a"}, S("b"))   # b has no grants of its own: the defaults

    def test_session_get_full_for_you_and_the_session_itself(self):
        self.store.ingest("b", ev("UserPromptSubmit", prompt="delivered secret"))
        self.store.enqueue("b", "queued secret")
        for caller in (registry.Caller.user(), S("b")):
            full = self.call("session.get", {"session": "b"}, caller)
            self.assertIn("delivered secret", json.dumps(full["events"]))
            self.assertIn("prompts", full)
        for caller in (S("a"), registry.Caller("local", claimed="b")):
            got = self.call("session.get", {"session": "b"}, caller)
            self.assertEqual(set(got), {"session", "now", "pages", "limited"})
            self.assertNotIn("queued secret", json.dumps(got))
            self.assertNotIn("events", got)
        # an unidentified caller's claim is what `self` means for it, never who it is
        got = self.call("session.get", {"session": "self"}, registry.Caller("local", claimed="b"))
        self.assertTrue(got["limited"])


class TestAsks(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        self.ran = []
        self.store.registry.define("x.stop", lambda c: self.ran.append(c.args["session"]) or "stopped",
                                   {"type": "object", "required": ["session"],
                                    "properties": {"session": {"$ref": "grovy:session"}}})
        write_grants({"ask": ["x.stop(b)"]})
        self.events = []
        self.store.subscribers.add(self._sub())

    def _sub(self):
        class Q(collections.deque):
            __hash__ = object.__hash__
        q = Q()
        q.wake = threading.Event()
        self.events = q
        return q

    def start(self, wait=5.0, caller=None):
        caller = caller or registry.Caller("session", "a", wait=wait)
        out = {}

        def run():
            try:
                out["result"] = self.store.registry.call(self.store, "x.stop", {"session": "b"}, caller)
            except registry.CmdError as e:
                out["error"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        for _ in range(200):
            if self.store.asks():
                break
            time.sleep(0.01)
        return t, out

    def test_allow_runs_that_one_call(self):
        t, out = self.start()
        (a,) = self.store.asks()
        self.assertEqual((a["command"], a["session"], a["resources"], a["args"]), ("x.stop", "a", [["grovy:session", "b"]], {"session": "b"}))
        self.assertIn("ask", json.dumps([json.loads(m) for m in self.events]))   # the phone is told
        self.assertEqual(self.ran, [])   # held
        # only you answer: ask.answer is yours alone
        with self.assertRaises(registry.CmdError):
            self.store.registry.call(self.store, "ask.answer", {"ask": a["id"], "decision": "allow"}, S("a"))
        self.assertEqual(self.store.registry.call(self.store, "ask.list", {}, registry.Caller.user())[0]["id"], a["id"])
        self.store.registry.call(self.store, "ask.answer", {"ask": a["id"], "decision": "allow"}, registry.Caller.user())
        t.join(5)
        self.assertEqual((out.get("result"), self.ran), ("stopped", ["b"]))
        self.assertEqual(self.store.ask_answer(a["id"], "allow")[0], 409)   # first answer wins, once
        t, out = self.start()   # the next call asks again
        self.assertEqual(len(self.store.asks()), 1)
        self.store.ask_answer(self.store.asks()[0]["id"], "deny")
        t.join(5)

    def test_deny(self):
        t, out = self.start()
        self.store.ask_answer(self.store.asks()[0]["id"], "deny")
        t.join(5)
        self.assertEqual((out["error"].code, self.ran), ("denied", []))
        self.assertIn("said no", out["error"].message)

    def test_timeout(self):
        t, out = self.start(wait=0.3)
        t.join(5)
        self.assertEqual(out["error"].code, "denied")
        self.assertIn("in time", out["error"].message)
        self.assertEqual(self.store.asks(), [])

    def test_grants_are_checked_again_after_approval(self):
        t, out = self.start()
        write_grants({"deny": ["x.stop"]})
        self.store.ask_answer(self.store.asks()[0]["id"], "allow")
        t.join(5)
        self.assertEqual((out["error"].code, self.ran), ("denied", []))
        self.assertIn("changed", out["error"].message)

    def test_never_across_a_restart(self):
        t, out = self.start()
        self.store.refuse_asks()   # grovyd stopping
        t.join(5)
        self.assertEqual(out["error"].code, "denied")
        self.assertIn("stopped", out["error"].message)
        self.assertEqual(self.ran, [])
        fresh = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        self.assertEqual(fresh.asks(), [])

    def test_the_caller_hanging_up_ends_it(self):
        a, b = socket.socketpair(socket.AF_UNIX)
        t, out = self.start(caller=registry.Caller("session", "a", wait=10, conn=a))
        b.close()
        t.join(5)
        self.assertIn("stopped waiting", out["error"].message)
        a.close()

    def test_the_user_is_never_asked(self):
        self.assertEqual(self.store.registry.call(self.store, "x.stop", {"session": "b"}, registry.Caller.user()), "stopped")
        self.assertEqual(self.store.asks(), [])


class TestSharedSocketIdentity(unittest.TestCase):
    """The shared socket: a process inside a session's pane is that session, never the user."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.store = types.SimpleNamespace(dir=self.dir, _canon=lambda n: {"old": "a"}.get(n, n), panes=None)

    def who(self, panes, conn=None):
        self.store.panes = identity.Panes(self.dir, panes) if panes is not None else None
        a, b = socket.socketpair(socket.AF_UNIX)
        try:
            return identity.main_socket_caller(conn or a, self.store)
        finally:
            a.close()
            b.close()

    def test_by_process(self):
        me = os.getpid()
        c = self.who(lambda: {me: "a"})
        self.assertEqual((c.principal, c.session), ("session", "a"))
        c = self.who(lambda: {os.getppid(): "old"})   # an ancestor's pane; a renamed session's old name
        self.assertEqual((c.principal, c.session), ("session", "a"))
        self.assertTrue(self.who(lambda: {}).is_user)

    def test_never_the_user_when_it_cant_tell(self):
        def broken():
            raise RuntimeError("tmux timed out")
        self.assertEqual(self.who(broken).principal, "local")
        self.assertEqual(self.who(None).principal, "local")
        with mock.patch.object(identity, "peer", lambda conn: None):
            self.assertEqual(self.who(lambda: {}).principal, "local")
        with mock.patch.object(identity, "peer", lambda conn: (os.getpid(), os.getuid() + 1)):
            self.assertEqual(self.who(lambda: {}).principal, "local")

    def test_a_fresh_pane_list_before_saying_user(self):
        lists = [{}, {os.getpid(): "a"}]
        panes = identity.Panes(self.dir, lambda: lists.pop(0) if len(lists) > 1 else lists[0])
        panes.get(True)   # cached: "no panes"
        self.store.panes = panes
        a, b = socket.socketpair(socket.AF_UNIX)
        c = identity.main_socket_caller(a, self.store)
        a.close(), b.close()
        self.assertEqual(c.session, "a")

    def test_a_process_started_in_a_session_is_not_the_user(self):
        """Outside every pane (a job a session left running), but started with that session's environment."""
        path = os.path.join(self.dir, "id.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        self.addCleanup(srv.close)
        self.store.panes = identity.Panes(self.dir, lambda: {})
        script = "import socket,sys,time; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); time.sleep(3)"
        for env, want in (({"GROVY_SESSION": "a", "GROVY_STATE_DIR": self.dir}, "local"),
                          ({"GROVY_SESSION": "a", "GROVY_STATE_DIR": "/elsewhere"}, "user"), ({}, "user")):
            base = {k: v for k, v in os.environ.items() if not k.startswith(("GROVY_", "CCS_"))}
            p = subprocess.Popen([sys.executable, "-c", script, path], env=dict(base, **env))
            conn, _ = srv.accept()
            c = identity.main_socket_caller(conn, self.store)
            conn.close()
            p.kill()
            p.wait()
            self.assertEqual(c.principal, want, env)


class TestSessionSockets(unittest.TestCase):
    """The real sockets: a session's own and the shared one, served by SessionSocks and SockServer."""

    def setUp(self):
        drop_grants()
        self.addCleanup(drop_grants)
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "aliases": ["old"]}, "b": {"cwd": "/b"}})
        self.reg.start()
        self.addCleanup(self.reg.stop)
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1", "b": "%2"}, paste=lambda *a, **k: None)
        self.store.panes = identity.Panes(self.sdir, lambda: {})   # no panes: this test process is "you" on the shared one
        self.store.registry.define("test.answer", lambda c: "mine", user_only=True)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
            self.store.socks = grovyd.SessionSocks(self.main, core.session_sock_dir())
        self.main.store, self.main.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.store.reconcile()   # opens a.sock, old.sock and b.sock
        self.addCleanup(self.stop)

    def stop(self):
        self.store.socks.close_all()
        self.main.shutdown()
        self.main.server_close()

    def send(self, name, msg, reply=True):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            path = core.sock_path() if name is None else self.store.socks.path(name)
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        s.connect(path)
        try:
            s.sendall(json.dumps(msg).encode() + b"\n")
            if not reply:
                time.sleep(0.2)
                return None
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            return json.loads(data) if data.strip() else None
        finally:
            s.close()

    def events(self, name):
        return [r["type"] for r in self.store.events.get(name, [])]

    def test_stale_sockets_are_cleared_at_start(self):
        self.store.socks.sync({"a"})
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(self.store.socks.path("gone"))
        stale.close()
        self.store.socks.close_all()
        grovyd.SessionSocks(self.main, self.store.socks.dir)
        self.assertEqual(os.listdir(self.store.socks.dir), [])

    def test_sockets_follow_the_registry(self):
        self.assertEqual(set(self.store.socks.open), {"a", "old", "b"})
        for n in ("a", "old", "b"):
            self.assertTrue(stat.S_ISSOCK(os.stat(self.store.socks.path(n)).st_mode))
            self.assertEqual(os.stat(self.store.socks.path(n)).st_mode & 0o777, 0o600)
        self.store.socks.sync({"a"})
        self.assertFalse(os.path.exists(self.store.socks.path("b")))
        with self.assertRaises(OSError):
            self.send("b", {"type": "status"})
        self.assertIn("result", self.send("a", {"type": "cmd", "name": "session.list"}))

    def test_hooks_are_the_sockets_session(self):
        self.send("a", {"type": "hook", "session": "a", "event": ev("UserPromptSubmit", prompt="from a")}, reply=False)
        self.assertIn("UserPromptSubmit", self.events("a"))
        # another session's name on a's socket: dropped, recorded for neither
        self.send("a", {"type": "hook", "session": "b", "event": ev("UserPromptSubmit", prompt="spoofed")}, reply=False)
        self.assertNotIn("spoofed", json.dumps(list(self.store.events.get("b", []))))
        self.assertNotIn("spoofed", json.dumps(list(self.store.events.get("a", []))))
        # a renamed session's Claude still says its old name, on its old socket
        self.send("old", {"type": "hook", "session": "old", "event": ev("Stop", last_assistant_message="renamed ok")},
                  reply=False)
        self.assertIn("renamed ok", json.dumps(list(self.store.events["a"])))
        self.send("a", {"type": "statusline", "session": "b", "data": {"model": {"display_name": "spoof"}}}, reply=False)
        self.assertNotIn("spoof", json.dumps(self.store.detail("b", warm=False)))

    def test_the_sessions_own_socket_is_that_session(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="a's secret"))
        r = self.send("a", {"type": "cmd", "name": "session.get", "args": {"session": "self"}, "session": "b"})
        self.assertEqual(r["result"]["session"]["name"], "a")   # GROVY_SESSION "b" in the message: ignored
        self.assertIn("a's secret", json.dumps(r["result"]["events"]))   # its own: the full view
        r = self.send("b", {"type": "cmd", "name": "session.get", "args": {"session": "a"}})
        self.assertTrue(r["result"]["limited"])
        r = self.send("a", {"type": "cmd", "name": "test.answer"})
        self.assertEqual(r["error"]["code"], "denied")
        r = self.send(None, {"type": "cmd", "name": "test.answer", "session": "a"})   # your terminal: you
        self.assertEqual(r, {"result": "mine"})

    def test_older_messages_from_a_session(self):
        # nothing outside the list
        self.assertIn("error", self.send("a", {"type": "made-up"}))
        self.assertIsNone(self.send(None, {"type": "made-up"}))   # you: ignored, as before
        self.assertLessEqual({"hook", "statusline", "status", "refresh", "peers", "rename", "page", "live", "plugin", "cmd"},
                             grovyd.SESSION_MESSAGES)
        # the listed ones are checked as the command they do
        write_grants({"deny": ["session.rename", "page.new(b)", "session.list"]})
        self.assertIn("not allowed", self.send("a", {"type": "rename", "old": "b", "new": "c"})["error"])
        self.assertIn("not allowed", self.send("a", {"type": "page", "op": "publish", "session": "b", "name": "p",
                                                    "html": "<p>x</p>"})["error"])
        self.assertIn("ok", self.send("a", {"type": "page", "op": "publish", "name": "p", "html": "<p>x</p>"}))
        self.assertEqual([p["session"] for p in self.store.list_pages()], ["a"])   # no session given: its own
        self.assertIn("not allowed", self.send("a", {"type": "status"})["error"])
        self.assertIn("sessions", self.send(None, {"type": "status"}))   # you: never subject to grants

    def test_client_picks_the_sessions_socket(self):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir, "GROVY_SOCK": self.store.socks.path("a")}):
            self.assertEqual(core.client_sock_path(), self.store.socks.path("a"))
            r = client.sock_request({"type": "cmd", "name": "session.get", "args": {"session": "self"}})
            self.assertEqual(r["result"]["session"]["name"], "a")
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir, "GROVY_SOCK": "/elsewhere/a.sock"}):
            self.assertEqual(core.client_sock_path(), core.sock_path())   # another state dir's: not ours
        env = {k: v for k, v in os.environ.items() if k != "GROVY_SOCK"}
        with mock.patch.dict(os.environ, dict(env, GROVY_STATE_DIR=self.sdir, GROVY_SESSION="b"), clear=True):
            self.assertEqual(core.client_sock_path(), self.store.socks.path("b"))   # started before GROVY_SOCK
            self.store.socks.sync({"a"})
            self.assertEqual(core.client_sock_path(), core.sock_path())
        # GROVY_SOCK set but not open (yet): the shared socket, which tells the session apart by its process
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir, "GROVY_SOCK": self.store.socks.path("b")}):
            self.assertIn("sessions", client.sock_request({"type": "status"}))

    def test_an_ask_over_the_socket(self):
        self.store.registry.define("x.stop", lambda c: "stopped", {"type": "object", "required": ["session"],
                                   "properties": {"session": {"$ref": "grovy:session"}}})
        write_grants({"ask": ["x.stop"]})
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.send("a", {"type": "cmd", "name": "x.stop",
                                                                          "args": {"session": "b"}, "timeout": 10})))
        t.start()
        for _ in range(300):
            if self.store.asks():
                break
            time.sleep(0.01)
        (a,) = self.store.asks()
        self.assertEqual(a["who"], "session a")
        self.assertGreater(a["expires"] - a["created"], 5)   # the caller's own timeout, less a second
        self.store.ask_answer(a["id"], "allow")
        t.join(5)
        self.assertEqual(out["r"], {"result": "stopped"})


class TestCliAndPage(unittest.TestCase):
    def test_new_takes_grants(self):
        p = cli.build_parser()
        a = p.parse_args(["new", "--ask", "session.stop(self)", "--deny", "page.*", "--strict", "t1", "/tmp"])
        self.assertEqual(cli.new_grants(a), {"ask": ["session.stop(self)"], "deny": ["page.*"], "defaults": False})
        self.assertIsNone(cli.new_grants(p.parse_args(["new", "t1", "/tmp"])))
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            cli.new_grants(p.parse_args(["new", "--allow", "not a rule", "t1", "/tmp"]))

    def test_the_page_asks(self):
        html = grovyd.load_index()[0]
        self.assertIn(b'grovy.extension("asks"', html)   # loaded (no token the loader refuses)
        self.assertIn(b'emit("event", Object.freeze(m))', html)
        with open(os.path.join(ROOT, "examples", "custom.js")) as f:
            self.assertIn('grovy.on("event", m)', f.read())


class TestSessionStartEnv(unittest.TestCase):
    def test_the_session_gets_its_socket(self):
        calls = []

        def fake_tmux(*args, check=True, **kw):
            calls.append(args)
            return types.SimpleNamespace(returncode=1 if args[0] == "has-session" else 0, stdout="%9\n", stderr="")
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(tmuxctl, "tmux", fake_tmux), mock.patch.object(shutil, "which", lambda c: "/bin/true"), \
                mock.patch.object(client, "notify_daemon", lambda m: None):
            sessions.start_session("envzz", d, [], grants={"ask": ["session.stop"]})
            new = next(a for a in calls if a[0] == "new-session")
            self.assertIn(f"GROVY_SOCK={core.session_sock_path('envzz')}", new)
            self.assertEqual(sessions.registry()["envzz"]["grants"], {"ask": ["session.stop"]})
            sessions.start_session("envzz", d, [])   # a resume keeps them
            self.assertEqual(sessions.registry()["envzz"]["grants"], {"ask": ["session.stop"]})


if __name__ == "__main__":
    unittest.main()
