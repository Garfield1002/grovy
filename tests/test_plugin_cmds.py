"""Plugin commands (phase 5 of docs/commands.md): grovy.define / grovy.type / grovy.call / grovy.cell / grovy.stream /
grovy.invalidate in the plugin Api, and the built-in plugins' commands (git, github, worktrees, doc, overleaf, share)
next to their older routes."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import objects, registry  # noqa: E402

U = registry.Caller.user()
S = registry.Caller("session", "a")

DEMO = """
import threading
API = None
GATE = threading.Event()
VALUE = {"n": 0}

def setup(grovy):
    global API
    API = grovy

    @grovy.define("thing.get", args={"n": {"type": "integer"}}, read=True, depends=["demo:{n}"],
                  doc="A thing.")
    def get(call):
        return {"n": call.args["n"], "who": call.caller.principal, "session": call.session, "v": VALUE["n"]}
    grovy.define("demo.boom", lambda call: 1 / 0, doc="fails")
    grovy.define("demo.err", lambda call: (409, {"error": "busy", "state": "x"}))
    def raises(call):
        raise grovy.Error("conflict", "nope", {"a": 1})
    grovy.define("demo.raise", raises)
    grovy.define("demo.zap", lambda call: "z", user_only=True, destructive=True)
    grovy.define("demo.frob", lambda call: "f")
    grovy.define("demo.pull", lambda call: "p")
    grovy.define("demo.bad", lambda call: {"x": object()})
    grovy.define("demo.typed", lambda call: "nope", returns={"type": "integer"})
    grovy.define("demo.hang", lambda call: GATE.wait(5) and "late")
    grovy.define("demo.where", lambda call: threading.current_thread().name, read=True)
    grovy.define("demo.shared.get", lambda call: VALUE["n"], read=True, depends=["demo"], caller_independent=True)
    def resolve(v, call):
        if v != "ok":
            raise grovy.Error("not_found", "no thing " + v)
        return "OK"
    grovy.type("thing", {"type": "string"}, resolve, lambda p, call: [x for x in ["ok", "other"] if x.startswith(p)])
    grovy.define("thing.set", lambda call: {"t": call.args["t"]}, args={"t": {"$ref": "demo:thing"}})
    grovy.define("thing.start", lambda call: grovy.call("demo.zap", {}, caller=call.caller) if call.args["mine"]
                 else grovy.call("demo.zap"), args={"mine": {"type": "boolean"}})
    # a route's function serves as a command's
    @grovy.route("GET", "old")
    def old(request):
        args = request.body if request.method == "POST" else request.query
        return {"echo": args.get("x")}
    grovy.define("echo.get", old, args={"x": {"type": "string"}}, read=True)
"""


def write_plugin(folder, name, code):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w") as f:
        f.write(code)


class PluginCmdCase(StoreCase):
    def load(self, files, builtin=None):
        folder = tempfile.mkdtemp(dir=TMP)
        for name, code in files.items():
            write_plugin(folder, name, code)
        with mock.patch("sys.stderr", io.StringIO()) as err:
            host = plugins.Plugins(self.store, folder, builtin=builtin).load()
        self.store.plugins = host
        self.log = err.getvalue()
        return host

    @staticmethod
    def wait(cond, t=5):
        end = time.monotonic() + t
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def call(self, name, args=None, caller=U):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=U):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception


class TestPluginApi(PluginCmdCase):
    def setUp(self):
        super().setUp()
        self.host = self.load({"demo.py": DEMO})
        self.mod = sys.modules["grovy_plugin_demo"]

    def test_define_and_call(self):
        self.assertEqual(self.host.loaded, ["demo"])
        c = self.store.registry.get("demo.thing.get")   # the plugin's name is put in front
        self.assertEqual((c.owner, c.read, c.doc), ("plugin:demo", True, "A thing."))
        self.assertIsNotNone(self.store.registry.get("demo.boom"))   # already in front: not doubled
        self.assertEqual(self.call("demo.thing.get", {"n": 3}), {"n": 3, "who": "user", "session": None, "v": 0})
        self.assertEqual(self.call("demo.thing.get", {"n": 3}, S)["session"], "a")
        self.assertEqual(self.err("demo.thing.get", {"n": "x"}).code, "invalid")   # the schema, checked first
        self.assertEqual(self.err("demo.thing.get", {}).code, "invalid")          # shorthand: no default = required
        self.assertEqual(self.call("demo.echo.get", {"x": "hi"}), {"echo": "hi"})   # a route's function

    def test_errors(self):
        e = self.err("demo.boom")
        self.assertEqual(e.code, "failed")
        self.assertIn("ZeroDivisionError", e.message)
        e = self.err("demo.err")   # a route's (status, {"error"}) answer
        self.assertEqual((e.code, e.message, e.data), ("conflict", "busy", {"state": "x"}))
        e = self.err("demo.raise")
        self.assertEqual((e.code, e.message, e.data), ("conflict", "nope", {"a": 1}))
        self.assertEqual(self.err("demo.bad").code, "failed")      # not JSON
        e = self.err("demo.typed")                                  # results checked against `returns`, always
        self.assertEqual(e.code, "failed")
        self.assertIn("schema", e.message)

    def test_deadline_and_off_the_lock(self):
        with mock.patch.object(plugins, "ROUTE_TIMEOUT", 0.3), mock.patch("sys.stderr", io.StringIO()):
            t = time.monotonic()
            e = self.err("demo.hang")
        self.assertEqual(e.code, "unavailable")
        self.assertLess(time.monotonic() - t, 3)
        self.mod.GATE.set()
        # the function runs on a worker thread of its own (with the route slots and deadline)
        self.assertTrue(self.call("demo.where").startswith("grovy-call-demo"))

    def test_sessions_cant_take_the_users_slots(self):
        """Review: sessions (or watches) could hold all 8 plugin slots, and the phone's routes answered 503."""
        gate = self.mod.GATE
        threads = [threading.Thread(target=lambda c=c: self.store.registry.call(self.store, "demo.hang", {}, c))
                   for c in [S] * 3 + [registry.Caller("session", "b")] * 3]
        for t in threads:
            t.start()
        try:
            self.assertTrue(PluginCmdCase.wait(lambda: self.host.others == 6))
            e = self.err("demo.where", {}, S)              # a fourth for session a: refused at once
            self.assertEqual(e.code, "unavailable")
            self.assertIn("kept for the phone", e.message)
            e = self.err("demo.where", {}, registry.Caller("local"))   # every other caller: the last 2 are the phone's
            self.assertEqual(e.code, "unavailable")
            self.assertTrue(self.call("demo.where").startswith("grovy-call-demo"))   # the user still gets one
            code, _ = self.host.handle("GET", "demo", "old", {"x": "1"}, None)       # and the routes
            self.assertEqual(code, 200)
        finally:
            gate.set()
            for t in threads:
                t.join(10)
        self.assertEqual((self.host.others, self.host.per_caller), (0, {}))

    def test_shared_watches_wait_for_a_slot_instead_of_failing(self):
        """Second review: every shared watch recomputes as grovy, which was capped at 3 slots like a session (POOL is
        4), and an `unavailable` recompute was kept as the watch's value until the next change."""
        self.assertIsNone(self.host._take(plugins.GROVY_KEY))   # grovy itself: not capped per caller
        for _ in range(3):
            self.assertIsNone(self.host._take(plugins.GROVY_KEY))
        for _ in range(4):
            self.host._give(plugins.GROVY_KEY)
        sub = self.store.objects.subscribe(U, "demo.shared.get", {})
        self.assertEqual(sub.next(5)["result"], 0)
        gate = self.mod.GATE
        hold = [threading.Thread(target=lambda c=c: self.store.registry.call(self.store, "demo.hang", {}, c))
                for c in [S] * 3 + [registry.Caller("session", "b")] * 3]
        for t in hold:
            t.start()
        try:
            self.assertTrue(PluginCmdCase.wait(lambda: self.host.others == 6))
            self.mod.VALUE["n"] = 7
            self.mod.API.invalidate("demo")
            self.assertIsNone(sub.next(1.5))   # no slot: nothing said (never an `unavailable` value), tried again
        finally:
            gate.set()
            for t in hold:
                t.join(10)
        self.assertEqual(sub.next(5)["result"], 7)
        sub.close()

    def test_user_only_and_grovy_call(self):
        self.assertEqual(self.call("demo.zap"), "z")
        self.assertEqual(self.err("demo.zap", caller=S).code, "denied")
        # from a plugin: as the plugin itself (never the user), or on behalf of the caller it was given
        e = self.err("demo.thing.start", {"mine": False})
        self.assertEqual(e.code, "denied")
        self.assertEqual(self.call("demo.thing.start", {"mine": True}), "z")
        self.assertEqual(self.err("demo.thing.start", {"mine": True}, S).code, "denied")
        with self.assertRaises(TypeError):
            self.mod.API.call("demo.zap", caller="user")

    def test_verb_warning_and_plugin_list(self):
        w = self.host.warnings["demo"]
        self.assertTrue(any(x.startswith("demo.frob:") for x in w), w)
        self.assertFalse(any("demo.pull" in x for x in w))           # a remote's verb: no warning
        self.assertFalse(any("demo.thing.get" in x for x in w))
        self.assertIn("warning: demo.frob", self.log)
        (row,) = [p for p in self.call("plugin.list") if p["name"] == "demo"]
        self.assertEqual(row["state"], "loaded")
        self.assertIn("demo.zap", row["commands"])
        self.assertEqual(row["warnings"], w)

    def test_domain_type(self):
        self.assertEqual(self.call("demo.thing.set", {"t": "ok"}), {"t": "OK"})
        self.assertEqual(self.err("demo.thing.set", {"t": "x"}).code, "not_found")
        self.assertEqual(self.store.registry.complete(self.store, "demo:thing", "o", U), ["ok", "other"])
        self.assertEqual(self.store.registry.complete(self.store, "demo:thing", "ot", U), ["other"])
        self.assertIn("demo:thing", self.store.registry.describe()["types"])

    def test_cell_stream_invalidate(self):
        api = self.mod.API
        c = api.cell({"x": 1})
        self.assertEqual(self.store.objects.get(c.handle)["value"], {"x": 1})
        c.set({"x": 2})
        self.assertEqual(self.store.objects.get(c.handle)["value"], {"x": 2})
        s = api.stream(name="log.txt")
        s.write("hello ")
        s.write(b"world")
        s.close()
        got = self.store.objects.stream_read(s.id, 0)
        self.assertEqual((got["data"], got["state"]), (b"hello world", "closed"))
        self.assertEqual(s.url, "/api/stream/" + s.id)
        p = os.path.join(tempfile.mkdtemp(dir=TMP), "f.bin")
        with open(p, "wb") as f:
            f.write(b"abc")
        ps = api.stream(path=p)
        self.assertEqual(self.store.objects.stream_read(ps.id, 0)["data"], b"abc")
        with self.assertRaises(ValueError):
            api.stream(path="rel/path")
        # a watch over a read command is recomputed on the plugin's invalidation
        sub = self.store.objects.subscribe(U, "demo.thing.get", {"n": 1})
        self.assertEqual(sub.next(2)["result"]["v"], 0)
        self.mod.VALUE["n"] = 5
        api.invalidate("demo:1")
        m = sub.next(3)
        self.assertEqual(m["result"]["v"], 5)
        sub.close()

    def test_unload(self):
        api = self.mod.API
        self.assertTrue(self.host.unload("demo"))
        self.assertFalse(self.host.unload("demo"))
        self.assertEqual([n for n in self.store.registry.names() if n.startswith("demo.")], [])
        self.assertNotIn("demo:thing", self.store.registry.types)
        self.assertNotIn(("demo", "GET", "old"), self.host.routes)
        with self.assertRaises(RuntimeError):
            api.call("session.list")
        self.assertEqual(self.err("demo.zap").code, "not_found")
        self.assertNotIn("demo", self.host.warnings)


class TestPluginLoadRules(PluginCmdCase):
    def test_failed_setup_takes_its_commands_and_types(self):
        bad = ("def setup(grovy):\n    grovy.define('x.list', lambda c: 1)\n    grovy.type('t')\n"
               "    raise RuntimeError('late')\n")
        host = self.load({"half.py": bad})
        self.assertIn("half", host.failed)
        self.assertIsNone(self.store.registry.get("half.x.list"))
        self.assertNotIn("half:t", self.store.registry.types)
        row = [p for p in self.call("plugin.list") if p["name"] == "half"][0]
        self.assertEqual(row["state"], "failed")

    def test_names(self):
        # a plugin named after one of grovy's nouns can't define commands; a bad schema or option fails the load
        host = self.load({"session.py": "def setup(grovy):\n    grovy.define('foo.list', lambda c: 1)\n",
                          "badschema.py": "def setup(grovy):\n    grovy.define('x.list', lambda c: 1, "
                                          "args={'type': 'object', 'properties': {'a': {'pattern': 'x'}}})\n",
                          "badopt.py": "def setup(grovy):\n    grovy.define('x.list', lambda c: 1, colour=1)\n",
                          "late.py": "API = None\ndef setup(grovy):\n    global API\n    API = grovy\n"})
        self.assertEqual(sorted(host.failed), ["badopt", "badschema", "session"])
        with self.assertRaises(RuntimeError):   # only inside setup()
            sys.modules["grovy_plugin_late"].API.define("x.list", lambda c: 1)

    def test_a_plugin_named_grovy_never_takes_grovys_commands(self):
        """Review: a plugin named grovy (or session, ...) that failed or unloaded removed every core command."""
        core = set(self.store.registry.names())
        types = set(self.store.registry.types)
        host = self.load({"grovy.py": "def setup(grovy):\n    raise RuntimeError('x')\n",
                          "session.py": "def setup(grovy):\n    pass\n",
                          "ok.py": "def setup(grovy):\n    grovy.type('t')\n    grovy.define('x.list', lambda c: 1)\n"})
        self.assertIn("grovy", host.failed)
        host.unload("session")
        host.unload("ok")
        self.assertEqual(set(self.store.registry.names()), core)
        self.assertEqual(set(self.store.registry.types), types)
        with self.assertRaises(ValueError):
            self.store.registry.remove_owner("grovy")

    def test_no_plugins_no_list(self):
        self.store.plugins = None
        self.assertEqual(self.err("plugin.list").code, "unavailable")


class TestPluginSocket(unittest.TestCase):
    """user_only through a real socket: a session's own socket is never the user."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        self.reg.start()
        self.addCleanup(self.reg.stop)
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a, **k: None)
        self.store.panes = __import__("grovylib.identity", fromlist=["x"]).Panes(self.sdir, lambda: {})
        folder = tempfile.mkdtemp(dir=TMP)
        write_plugin(folder, "demo.py", DEMO)
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.plugins = plugins.Plugins(self.store, folder).load()
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
            self.store.socks = grovyd.SessionSocks(self.main, core.session_sock_dir())
        self.main.store, self.main.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.store.reconcile()
        self.addCleanup(self.stop)

    def stop(self):
        self.store.socks.close_all()
        self.main.shutdown()
        self.main.server_close()

    def send(self, msg):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            path = self.store.socks.path("a")
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        s.connect(path)
        try:
            s.sendall(json.dumps(msg).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            return json.loads(data)
        finally:
            s.close()

    def test_user_only_refused_on_a_sessions_socket(self):
        r = self.send({"type": "cmd", "name": "demo.zap", "args": {}})
        self.assertEqual(r["error"]["code"], "denied")
        r = self.send({"type": "cmd", "name": "demo.thing.get", "args": {"n": 2}})
        self.assertEqual((r["result"]["who"], r["result"]["session"]), ("session", "a"))


def git(*args, cwd):
    env = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="a@x", GIT_COMMITTER_NAME="Ada",
               GIT_COMMITTER_EMAIL="a@x")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class BuiltinCase(PluginCmdCase):
    """The built-in plugins loaded, with session a working in a fresh git repository."""

    def setUp(self):
        super().setUp()
        self.repo = tempfile.mkdtemp(dir=TMP)
        git("init", "-q", "-b", "main", cwd=self.repo)
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("one\ntwo\n")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "First", cwd=self.repo)
        self.first = git("rev-parse", "HEAD", cwd=self.repo)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = self.repo
            self.store.sessions["b"]["cwd"] = TMP          # not a repository
        self.host = self.load({}, builtin=plugins.BUILTIN_DIR)

    def route(self, plugin, method, path, args):
        code, body = self.host.handle(method, plugin, path, args if method == "GET" else {},
                                      args if method == "POST" else None)
        return code, json.loads(body) if isinstance(body, bytes) else body

    def same(self, cmd, plugin, method, path, args, drop=()):
        """The command answers what the older route does (it runs the route's own function)."""
        res = self.call(cmd, args)
        code, old = self.route(plugin, method, path, args)
        self.assertEqual(code, 200, old)
        for k in drop:
            res.pop(k, None)
            old.pop(k, None)
        self.assertEqual(res, old)
        return res


@unittest.skipUnless(shutil.which("git"), "git not installed")
class TestGitCommands(BuiltinCase):
    def test_reads(self):
        self.assertEqual(self.host.warnings.get("git"), None)   # every verb approved (or a remote's own)
        f = self.same("git.link.get", "git", "POST", "resolve", {"session": "a", "names": ["main", "a.txt", "zz"]})
        self.assertEqual(sorted(f["found"]), ["a.txt", "main"])
        d = self.same("git.graph.get", "git", "GET", "graph", {"session": "a", "limit": 5}, drop=("fetched",))
        self.assertEqual((d["branch"], d["head"], d["limit"]), ("main", self.first, 5))
        self.same("git.ahead.get", "git", "GET", "ahead", {"session": "a"})
        c = self.same("git.commit.get", "git", "GET", "commit", {"session": "a", "hash": self.first})
        self.assertEqual(c["s"], "First")
        d = self.same("git.file.get", "git", "GET", "file", {"session": "a", "path": "a.txt"}, drop=("download",))
        self.assertEqual(d["text"], "one\ntwo\n")
        self.assertEqual(self.call("git.graph.get", {"session": "b"}), {"repo": False})
        self.assertEqual(self.err("git.graph.get", {"session": "zz"}).code, "not_found")
        self.assertEqual(self.err("git.graph.get", {"session": "a", "limit": 0}).code, "invalid")
        e = self.err("git.commit.get", {"session": "a", "hash": "deadbeef"})
        self.assertEqual((e.code, e.message), ("not_found", "git: no such commit: deadbeef"))
        self.assertEqual(self.err("git.graph.get", {"session": "a", "ref": "HEAD~1"}).code, "not_found")
        c = self.store.registry.get("git.graph.get")
        self.assertTrue(c.read and c.caller_independent)
        # a session may read (the defaults are permissive)
        self.assertEqual(self.call("git.ahead.get", {"session": "self"}, S)["branch"], "main")

    def test_push_and_pull_are_yours_fetch_is_not(self):
        for name in ("git.push", "git.pull"):
            self.assertTrue(self.store.registry.get(name).user_only, name)
        self.assertFalse(self.store.registry.get("git.fetch").user_only)
        e = self.err("git.push", {"session": "a", "branch": "main", "head": self.first, "to": "origin/main",
                                  "url": "x"}, S)
        self.assertEqual(e.code, "denied")
        # no remote: the route's own refusal, as the matching error
        e = self.err("git.fetch", {"session": "a"})
        self.assertEqual(e.code, "invalid")
        self.assertIn("no remote", e.message)

    def test_push_fetch_pull(self):
        bare = tempfile.mkdtemp(dir=TMP)
        git("init", "-q", "--bare", "-b", "main", cwd=bare)
        git("remote", "add", "origin", bare, cwd=self.repo)
        mod = sys.modules["grovy_plugin_git"]
        i, j = mod.PUSH_GIT.index("protocol.file.allow=never"), mod.SYNC_GIT.index("protocol.file.allow=never")
        with mock.patch.object(mod, "PUSH_GIT", mod.PUSH_GIT[:i - 1] + mod.PUSH_GIT[i + 1:]), \
                mock.patch.object(mod, "SYNC_GIT", mod.SYNC_GIT[:j - 1] + mod.SYNC_GIT[j + 1:]), \
                mock.patch.object(mod, "local_url", lambda url: False):
            sub = self.store.objects.subscribe(U, "git.graph.get", {"session": "a"})
            self.assertEqual(sub.next(5)["result"]["sets_upstream"], True)
            d = self.call("git.graph.get", {"session": "a"})
            r = self.call("git.push", {"session": "a", "branch": "main", "head": d["head"], "to": d["push_to"],
                                       "url": d["push_url"]})
            self.assertEqual((r["remote"], r["dest"]), ("origin", "main"))
            self.assertEqual(git("rev-parse", "main", cwd=bare), self.first)
            m = sub.next(20)   # the push invalidated the repository's watches: the graph now has an upstream (git.graph.get recomputes at most every 5 s: under load the wait needs more)
            self.assertEqual(m["result"]["upstream"], "origin/main")
            sub.close()
            other = tempfile.mkdtemp(dir=TMP)
            git("clone", "-q", bare, other, cwd=TMP)
            git("commit", "-q", "--allow-empty", "-m", "Theirs", cwd=other)
            git("push", "-q", "origin", "main", cwd=other)
            theirs = git("rev-parse", "HEAD", cwd=other)
            self.assertEqual(self.call("git.fetch", {"session": "a"}, S)["remotes"], ["origin"])
            pull = {"session": "a", "branch": "main", "head": self.first, "onto": theirs}
            self.assertEqual(self.err("git.pull", dict(pull, onto=self.first)).code, "invalid")
            self.assertEqual(self.call("git.pull", pull), {"ok": True, "head": theirs, "repo": True})
            self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), theirs)


@unittest.skipUnless(shutil.which("git"), "git not installed")
class TestGitFetchYields(BuiltinCase):
    def setUp(self):
        super().setUp()
        self.bare = tempfile.mkdtemp(dir=TMP)
        git("init", "-q", "--bare", "-b", "main", cwd=self.bare)
        git("remote", "add", "origin", self.bare, cwd=self.repo)
        mod = self.mod = sys.modules["grovy_plugin_git"]
        i, j = mod.PUSH_GIT.index("protocol.file.allow=never"), mod.SYNC_GIT.index("protocol.file.allow=never")
        for p in (mock.patch.object(mod, "PUSH_GIT", mod.PUSH_GIT[:i - 1] + mod.PUSH_GIT[i + 1:]),
                  mock.patch.object(mod, "SYNC_GIT", mod.SYNC_GIT[:j - 1] + mod.SYNC_GIT[j + 1:]),
                  mock.patch.object(mod, "local_url", lambda url: False)):
            p.start()
            self.addCleanup(p.stop)

    def slowed(self, what):
        """Patch the plugin's git so `what` (a git subcommand) waits for go: (inside, go) events."""
        real, inside, go = self.mod.git, threading.Event(), threading.Event()

        def slow(cwd, *args, **kw):
            if args and args[0] == what:
                inside.set()
                go.wait(10)
            return real(cwd, *args, **kw)
        p = mock.patch.object(self.mod, "git", slow)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(go.set)
        return inside, go

    def background(self, name, args, caller):
        out = {}

        def run():
            try:
                out["r"] = self.call(name, args, caller)
            except registry.CmdError as e:
                out["e"] = e
        t = threading.Thread(target=run)
        t.start()
        return t, out

    def test_one_push_fetch_or_pull_at_a_time_and_a_session_fetches_once_a_minute(self):
        """Second review: a session's fetch overlapped your own push, fetch or pull (two fetch --prune racing); its
        rate limit was per folder (cd sub/: a new window) and a refused attempt used up the minute."""
        inside, go = self.slowed("push")
        d = self.call("git.graph.get", {"session": "a"})
        t, out = self.background("git.push", {"session": "a", "branch": "main", "head": d["head"],
                                              "to": d["push_to"], "url": d["push_url"]}, U)
        self.assertTrue(inside.wait(5))
        e = self.err("git.fetch", {"session": "a"}, S)   # your push is running: refused, and not counted
        self.assertIn("already running", e.message)
        go.set()
        t.join(10)
        self.assertEqual(out["r"]["dest"], "main")
        sub = os.path.join(self.repo, "sub")
        os.mkdir(sub)
        self.assertEqual(self.call("git.fetch", {"session": "a"}, S)["remotes"], ["origin"])
        with self.store.lock:
            self.store.sessions["b"]["cwd"] = sub      # another session, another folder of the same repository
        self.assertEqual(self.err("git.fetch", {"session": "b"}, registry.Caller("session", "b")).code, "conflict")

    def test_a_session_never_takes_your_last_git_view(self):
        """Second review: a session's slow graphs took all 3 of the plugin's git views; your Push got "3 git views
        are still being read"."""
        inside, go = self.slowed("log")
        runs = [self.background("git.graph.get", {"session": "a"}, S) for _ in range(2)]
        self.assertTrue(inside.wait(5))
        self.assertTrue(PluginCmdCase.wait(lambda: self.mod_busy_others() == 2))
        e = self.err("git.graph.get", {"session": "a"}, S)   # a third for anyone but you: refused
        self.assertEqual(e.code, "unavailable")
        self.assertEqual(self.call("git.ahead.get", {"session": "a"})["branch"], "main")   # yours still runs
        go.set()
        for t, _ in runs:
            t.join(10)

    def mod_busy_others(self):
        # the plugin's own count of the git views others hold (a closure: read through the route function's cells)
        fn = self.host.routes[("git", "GET", "graph")]
        for c in fn.__closure__ or ():
            v = c.cell_contents
            if isinstance(v, list) and len(v) == 1 and isinstance(v[0], int):
                return v[0]
        return None


class TestXFollowsGrants(BuiltinCase):
    """Review: `grovy x share FILE` and `grovy x doc note` do what share.new and doc.comment.new do, so the grants for
    those decide (a session they deny, or a --strict one, can't do it this way either)."""

    def grants(self, obj):
        from grovylib import grants
        p = grants.path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(obj, f)
        self.addCleanup(lambda: os.path.exists(p) and os.unlink(p))

    def test_share_and_doc_note(self):
        with open(os.path.join(self.repo, "plan.md"), "w") as f:
            f.write("# Plan\n")
        share = lambda who: self.host.command("share", ["a.txt"], who, self.repo)   # noqa: E731
        note = lambda who: self.host.command("doc", ["note", "plan.md", "--body", "x"], who, self.repo)  # noqa: E731
        self.assertEqual(share("a")[0], 200)
        self.assertEqual(note("a")[0], 200)
        self.grants({"sessions": {"a": {"deny": ["share.new", "doc.comment.new"]}}})
        for fn in (share, note):
            code, res = fn("a")
            self.assertEqual(code, 403, res)
            self.assertIn("not allowed", res["error"])
        self.assertEqual(share("b")[0], 200)   # only a's are denied
        self.grants({"deny": [f"share.new({os.path.realpath(self.repo)}/**)"]})   # by the file's path
        self.assertEqual(share("b")[0], 403)
        self.grants({"defaults": False, "allow": ["session.*"]})   # strict: neither, from a session or outside one
        for fn in (share, note):
            for who in ("a", None):
                self.assertEqual(fn(who)[0], 403, (fn, who))
        self.grants({"ask": ["share.new"]})   # `grovy x` can't wait for an OK: refused, saying so
        code, res = share("a")
        self.assertEqual(code, 403)
        self.assertIn("phone", res["error"])


class TestDocCommands(BuiltinCase):
    def test_a_watch_follows_every_writer(self):
        """Review: doc reads depended on a key only the new commands invalidated: a note added through the route
        (or grovy x doc note) left watches stale."""
        with open(os.path.join(self.repo, "plan.md"), "w") as f:
            f.write("# Plan\n")
        sub = self.store.objects.subscribe(U, "doc.get", {"session": "a", "path": "plan.md"})
        self.assertEqual(sub.next(5)["result"]["comments"], [])
        self.route("doc", "POST", "comment", {"session": "a", "path": "plan.md", "body": "hm"})
        m = sub.next(5)
        self.assertEqual(len(m["result"]["comments"]), 1)
        code, res = self.host.command("doc", ["note", "plan.md", "--body", "x"], "a", self.repo)
        self.assertEqual(code, 200, res)
        self.assertEqual(len(sub.next(5)["result"]["comments"]), 2)
        sub.close()

    def test_notes_by_who_calls(self):
        with open(os.path.join(self.repo, "plan.md"), "w") as f:
            f.write("# Plan\n\nShip it.\n")
        self.assertEqual(self.host.warnings.get("doc"), None)
        files = self.same("doc.list", "doc", "GET", "list", {"session": "a"})["files"]
        self.assertEqual([x["path"] for x in files], ["plan.md"])
        d = self.same("doc.get", "doc", "GET", "read", {"session": "a", "path": "plan.md"})
        self.assertFalse(d["editable"])
        mine = self.call("doc.comment.new", {"session": "a", "path": "plan.md", "quote": "Ship it.", "body": "When?"})
        self.assertEqual(mine["comment"]["author"], "you")
        theirs = self.call("doc.comment.new", {"session": "self", "path": "plan.md", "body": "Friday."}, S)
        self.assertEqual(theirs["comment"]["author"], "claude")
        r = self.call("doc.reply.new", {"session": "a", "path": "plan.md", "id": mine["comment"]["id"], "body": "ok"}, S)
        self.assertEqual(r["comment"]["replies"][-1]["author"], "claude")
        # clearing a note, and overwriting the document, are yours alone
        e = self.err("doc.comment.remove", {"session": "a", "path": "plan.md", "id": mine["comment"]["id"]}, S)
        self.assertEqual(e.code, "denied")
        self.call("doc.comment.remove", {"session": "a", "path": "plan.md", "id": mine["comment"]["id"]})
        self.assertEqual(len(self.call("doc.get", {"session": "a", "path": "plan.md"})["comments"]), 1)
        self.assertEqual(self.err("doc.get", {"session": "a", "path": "../x.md"}).code, "invalid")

    def test_set_a_tex_document(self):
        with open(os.path.join(self.repo, "main.tex"), "w") as f:
            f.write("\\section{A}\n")
        d = self.call("doc.get", {"session": "a", "path": "main.tex"})
        self.assertTrue(d["editable"])
        args = {"session": "a", "path": "main.tex", "text": "\\section{B}\n", "base_sha": d["sha"]}
        self.assertEqual(self.err("doc.set", args, S).code, "denied")
        self.call("doc.set", args)
        e = self.err("doc.set", args)   # the file changed since that sha
        self.assertEqual(e.code, "conflict")
        self.assertIn("changed on disk", e.message)


@unittest.skipUnless(shutil.which("git"), "git not installed")
class TestOverleafCommands(BuiltinCase):
    def test_status_pull_push(self):
        bare = tempfile.mkdtemp(dir=TMP)
        git("init", "-q", "--bare", "-b", "main", cwd=bare)
        git("remote", "add", "origin", bare, cwd=self.repo)
        git("push", "-q", "-u", "origin", "main", cwd=self.repo)
        git("config", "user.name", "T", cwd=self.repo)
        git("config", "user.email", "t@x", cwd=self.repo)
        st = self.same("overleaf.get", "overleaf", "GET", "status", {"session": "a"})
        self.assertEqual((st["branch"], st["upstream"]), ("main", "origin/main"))
        for name in ("overleaf.pull", "overleaf.push"):
            self.assertEqual(self.err(name, {"session": "a"}, S).code, "denied", name)
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("three\n")
        r = self.call("overleaf.push", {"session": "a", "message": "Edit"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(git("log", "-1", "--format=%s", "main", cwd=bare), "Edit")
        self.assertTrue(self.call("overleaf.pull", {"session": "a"})["ok"])


@unittest.skipUnless(shutil.which("git"), "git not installed")
class TestOverleafFilters(BuiltinCase):
    def test_a_sessions_status_runs_no_filter_of_the_repository(self):
        """Second review: overleaf.get ran `git status`, and so a clean filter the repository's own config names, for
        any caller: a session could have the daemon run a command of its choosing."""
        marker = os.path.join(TMP, f"filter-ran-{os.getpid()}-{id(self)}")
        git("config", "filter.x.clean", f"sh -c 'touch {marker}; cat'", cwd=self.repo)
        with open(os.path.join(self.repo, ".gitattributes"), "w") as f:
            f.write("*.txt filter=x\n")
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("more\n")
        st = self.call("overleaf.get", {"session": "a"}, S)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual((st["dirty"], st["dirty_count"]), (None, None))   # unknown, not "clean"
        self.assertIsNotNone(self.call("overleaf.get", {"session": "a"})["dirty_count"])   # you: as before


class TestShareCommand(BuiltinCase):
    def test_share_new(self):
        p = os.path.join(self.repo, "report.csv")
        with open(p, "w") as f:
            f.write("a,b\n")
        spec = self.call("share.new", {"path": "report.csv", "caption": "here"},
                         registry.Caller("session", "a", cwd=self.repo))
        self.assertEqual((spec["type"], spec["name"], spec["size"], spec["caption"]), ("file", "report.csv", 4, "here"))
        entry = self.host.download_entry(spec["url"].rsplit("/", 1)[1])
        self.assertEqual((entry["path"], entry["session"]), (os.path.realpath(p), "a"))
        self.assertEqual(self.err("share.new", {"path": os.path.join(self.repo, "nope")}).code, "not_found")
        self.assertEqual(self.err("share.new", {"path": self.repo}).code, "invalid")
        self.assertEqual(self.err("share.new", {"path": "report.csv"}).code, "invalid")   # relative, from the phone
        # a caller that isn't identified (your terminal: local) is credited to no session, whatever it claims
        spec = self.call("share.new", {"path": p}, registry.Caller("local", claimed="a"))
        self.assertIsNone(self.host.download_entry(spec["url"].rsplit("/", 1)[1])["session"])


class TestBuiltinCommandSet(BuiltinCase):
    def test_every_builtin_command_and_what_the_extensions_call(self):
        names = set(self.store.registry.names())
        mine = {n for n in names if self.store.registry.get(n).owner.startswith("plugin:")}
        taskmgr = {"taskmgr.process.list", "taskmgr.process.get", "taskmgr.process.stop"}
        self.assertLessEqual(taskmgr, mine)
        archive_env = {"archive.new", "archive.list", "archive.open", "archive.job.get", "archive.job.list",
                       "archive.job.cancel", "archive.job.remove", "env.get", "env.var.list", "env.var.get",
                       "env.program.get", "env.program.list"}
        self.assertLessEqual(archive_env, mine)
        taskmgr = taskmgr | archive_env   # (each round's own set: merges stay easy)

        self.assertEqual(mine - taskmgr, {
            "git.link.get", "git.file.get", "git.graph.get", "git.ahead.get", "git.commit.get", "git.push", "git.fetch",
            "git.pull", "github.inbox.get", "github.pr.list", "github.pr.get", "github.pr.diff.get", "github.pr.merge",
            "github.draft.set", "github.draft.send", "github.review.start", "github.review.get", "github.review.stop",
            "github.link.get", "worktrees.list", "worktrees.new", "worktrees.remove", "doc.list", "doc.get", "doc.set",
            "doc.comment.new", "doc.reply.new", "doc.comment.remove", "overleaf.get", "overleaf.pull",
            "overleaf.push", "share.new", "files.list", "files.find", "files.get", "exec.new", "exec.get", "exec.list", "exec.stop", "exec.remove",
            "transfer.new", "transfer.get", "transfer.list",
            "transfer.cancel", "transfer.remove", "files.new", "files.rename", "files.remove", "files.set",
            "files.line.find", "files.hash.get", "files.hash.new", "files.diff.get", "files.usage.get",
            "files.usage.new", "files.job.get", "files.job.list", "files.job.cancel", "files.job.remove",
            "http.server.new", "http.server.get", "http.server.list", "http.server.stop", "http.server.remove",
            "http.get", "http.request.send", "http.download.new", "http.download.get", "http.download.list",
            "http.download.cancel", "http.download.remove"})
        self.assertEqual({k: v for k, v in self.host.warnings.items() if v}, {})   # built-ins load without warnings
        for n in mine:
            c = self.store.registry.get(n)
            self.assertTrue(c.doc, n)
            if c.read:
                self.assertTrue(c.depends, n)
        # every command name an extension calls exists (a typo would fall back to the route silently)
        import re
        for ext in ("git.js", "github.js", "doc.js", "overleaf.js", "worktrees.js"):
            with open(os.path.join(ROOT, "extensions", ext)) as f:
                js = f.read()
            used = set(re.findall(r'"((?:git|github|doc|overleaf|worktrees)\.[a-z.]+)"', js))
            used |= {"overleaf." + k for k in ("pull", "push")} if ext == "overleaf.js" else set()
            self.assertTrue(used, ext)
            self.assertEqual(used - names, set(), ext)

    def test_the_extensions_arguments_fit_each_commands_schema(self):
        """Every object literal an extension passes with a command name: its fields are that command's arguments (a
        misspelt or extra field is refused by the command; the route took anything)."""
        import re
        checked = 0
        for ext in ("git.js", "github.js", "doc.js", "overleaf.js", "worktrees.js"):
            with open(os.path.join(ROOT, "extensions", ext)) as f:
                js = f.read()
            for m in re.finditer(r'"((?:git|github|doc|overleaf|worktrees)\.[a-z.]+)"', js):
                cmd = self.store.registry.get(m.group(1))
                start = js.rfind("(", 0, m.start())   # the helper call it is an argument of
                depth, i = 0, start
                while True:   # its whole argument list
                    c = js[i]
                    depth += c in "({[" and 1 or 0
                    depth -= c in ")}]" and 1 or 0
                    i += 1
                    if depth == 0:
                        break
                for keys in object_literals(js[start + 1:i - 1]):
                    props = set(cmd.args.get("properties") or {})
                    self.assertEqual(set(keys) - props - {"_"}, set(), f"{ext}: {m.group(1)} given {keys}")
                    checked += 1
        self.assertGreater(checked, 20)


def object_literals(text):
    """The field names of each {...} object literal in a JS expression (shorthand, key: value; spreads skipped)."""
    out, i = [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return out
        depth, j, parts, cur = 0, i, [], ""
        while j < len(text):
            c = text[j]
            if c in "({[":
                depth += 1
                if depth == 1:
                    j += 1
                    continue
            elif c in ")}]":
                depth -= 1
                if depth == 0:
                    break
            if depth == 1 and c == ",":
                parts.append(cur)
                cur = ""
            elif depth >= 1:
                cur += c
            j += 1
        parts.append(cur)
        keys = []
        for p in (x.strip() for x in parts):
            if not p or p.startswith("..."):
                continue
            k = p.split(":", 1)[0].strip()
            if k.isidentifier():
                keys.append(k)
        out.append(keys)
        i = i + 1   # nested literals are found too (their keys belong to a field's value: none here)


class TestOwnNouns(unittest.TestCase):
    def test_the_page_and_the_daemon_refuse_the_same_nouns(self):
        """Merge of phases 4 and 5: index.html's CORE_NOUNS (page commands) lacked cell, promise, watch."""
        with open(os.path.join(ROOT, "index.html")) as f:
            m = re.search(r"const CORE_NOUNS = new Set\(\[(.*?)\]\)", f.read(), re.S)
        page = set(re.findall(r'"([a-z]+)"', m.group(1)))
        self.assertEqual(page, set(plugins.CORE_NOUNS))


CAUSE = """
from grovylib import objects
SEEN = []

def setup(grovy):
    grovy.define("cause.get", lambda call: list(objects.current_cause() or []))
    grovy.on("notify", lambda *a: SEEN.append(objects.current_cause()))
"""


class TestCauseCrossesThreads(PluginCmdCase):
    """(Third review) a plugin runs on threads of its own: the causation chain of a rule's action (a thread-local)
    went no further, so a rule -> plugin command -> change -> rule loop was never bounded."""

    def setUp(self):
        super().setUp()
        self.load({"cz.py": CAUSE})
        self.mod = sys.modules["grovy_plugin_cz"]

    def test_a_plugin_command_runs_in_its_callers_chain(self):
        with objects.caused_by(("r1", "r2")):
            self.assertEqual(self.call("cz.cause.get"), ["r1", "r2"])
        self.assertEqual(self.call("cz.cause.get"), [])

    def test_an_event_handler_runs_in_the_chain_of_what_emitted_it(self):
        with objects.caused_by(("r1",)):
            self.store._notify("a", "done", "x")
        self.store._notify("a", "done", "y")
        self.assertTrue(self.wait(lambda: len(self.mod.SEEN) == 2))
        self.assertEqual(self.mod.SEEN, [("r1",), None])


class TestOwnFoldersInASessionsFolder(BuiltinCase):
    """Review of protect.py: git.file.get and doc.* read and write files inside a session's folder with only the
    session as resource, so the grants never saw the path: with GROVY_HOME in a repository some session works in, any
    session read peers.json (whose tokens act as you on the peer) or wrote a notes file there. Refused to everyone but
    you (grovy.protected)."""

    def setUp(self):
        super().setUp()
        self.cfg = os.path.join(os.path.realpath(self.repo), "grovy")
        os.makedirs(self.cfg)
        with open(os.path.join(self.cfg, "peers.json"), "w") as f:
            f.write('{"pc": {"token": "SECRET-PEER-TOKEN"}}')
        with open(os.path.join(self.cfg, "instructions.md"), "w") as f:
            f.write("# Mine\n\nBe brief.\n")
        p = mock.patch.dict(os.environ, {"GROVY_HOME": self.cfg})
        p.start()
        self.addCleanup(p.stop)

    def test_git_file_get(self):
        args = {"session": "a", "path": "grovy/peers.json"}
        e = self.err("git.file.get", args, S)
        self.assertEqual(e.code, "denied")
        self.assertNotIn("SECRET", e.message)
        self.assertIn("SECRET", self.call("git.file.get", args)["text"])   # you may
        self.assertEqual(self.call("git.file.get", {"session": "a", "path": "a.txt"}, S)["text"], "one\ntwo\n")
        sub = self.store.objects.subscribe(U, "git.file.get", args)   # your watch: a session can't join it
        self.addCleanup(sub.close)
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.subscribe(S, "git.file.get", args)
        self.assertEqual(c.exception.code, "denied")

    def test_doc_get_and_notes(self):
        args = {"session": "a", "path": "grovy/instructions.md"}
        self.assertEqual(self.err("doc.get", args, S).code, "denied")
        self.assertEqual(self.err("doc.comment.new", dict(args, body="x"), S).code, "denied")
        self.assertFalse(os.path.exists(os.path.join(self.cfg, "instructions.notes.json")))
        self.assertNotIn("grovy/instructions.md", [x["path"] for x in self.call("doc.list", {"session": "a"}, S)["files"]])
        self.assertIn("Be brief", self.call("doc.get", args)["text"])   # you may


if __name__ == "__main__":
    unittest.main()
