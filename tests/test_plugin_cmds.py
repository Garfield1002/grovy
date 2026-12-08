"""Plugin commands (phase 5 of docs/commands.md): grovy.define / grovy.type / grovy.call / grovy.cell / grovy.stream /
grovy.invalidate in the plugin Api, and the built-in plugins' commands (git, github, worktrees, doc, overleaf, share)
next to their older routes."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import registry  # noqa: E402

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
        self.assertEqual((c.owner, c.read, c.doc), ("demo", True, "A thing."))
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


if __name__ == "__main__":
    unittest.main()
