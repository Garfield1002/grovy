"""Split out of the old test_grovy.py: plugins and git/project/issue/doc. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


GOOD_PLUGIN = """
import time
seen = []
def setup(grovy):
    grovy.on("event", lambda s, rec: seen.append(("event", s, rec["type"])) or rec["data"].clear())
    @grovy.on("state")
    def st(s, old, new):
        seen.append(("state", s, old, new))
    grovy.on("notify", lambda s, kind, text: seen.append(("notify", s, kind)))
    @grovy.route("GET", "hello")
    def hello(req):
        return {"hi": req.query.get("who", "?")}
    @grovy.route("POST", "echo/body")
    def echo(req):
        return 201, {"got": req.body}
    grovy.route("GET", "boom", lambda req: 1 / 0)
    grovy.route("GET", "notjson", lambda req: {"x": object()})
"""


def write_plugin(folder, name, code):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w") as f:
        f.write(code)



class TestPlugins(StoreCase):
    def load(self, files, env=None):
        folder = tempfile.mkdtemp(dir=TMP)
        for name, code in files.items():
            write_plugin(folder, name, code)
        with mock.patch.dict(os.environ, env or {}), mock.patch("sys.stderr", io.StringIO()) as err:
            host = plugins.Plugins(self.store, folder).load()
        self.store.plugins = host
        return host, err.getvalue()

    def wait_for(self, cond):
        for _ in range(200):
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_publish_tells_the_pages_but_not_from_a_headless_graft(self):
        host, _ = self.load({"pub.py": "def setup(grovy):\n    grovy.route('POST', 'go', lambda req: grovy.publish() or {})\n"})
        for env, told in (({}, 1), ({"GROVY_GRAFT": "1"}, 0), ({"GROVY_GRAFT": "1", "GROVY_GRAFT_UI": "1"}, 1)):
            with mock.patch.dict(os.environ, env), mock.patch.object(self.store, "publish") as pub:
                host.routes[("pub", "POST", "go")](None)
                self.assertEqual(pub.call_count, told, env)

    def test_load_and_skip(self):
        host, log = self.load({"good.py": GOOD_PLUGIN, "Bad Name.py": GOOD_PLUGIN, "_off.py": "raise SystemExit",
                               "broken.py": "def setup(grovy):\n    grovy.on('state', print)\n    raise RuntimeError('nope')\n",
                               "nosetup.py": "x = 1\n", "syntax.py": "def setup(:\n"})
        self.assertEqual(host.loaded, ["good"])
        self.assertEqual(sorted(host.failed), ["Bad Name", "broken", "nosetup", "syntax"])
        self.assertIn("RuntimeError: nope", host.failed["broken"])
        # what a failing plugin registered before failing is gone: only good's handlers remain
        self.assertEqual({n for e in host.handlers.values() for n, _ in e}, {"good"})
        self.assertIn("failed to load", log)
        host, _ = self.load({"good.py": GOOD_PLUGIN}, env={"GROVY_PLUGINS": "0"})
        self.assertEqual((host.loaded, host.thread), ([], None))

    def test_events_reach_plugins_as_copies_off_the_lock(self):
        host, _ = self.load({"good.py": GOOD_PLUGIN})
        seen = sys.modules["grovy_plugin_good"].seen
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hello"))
        self.assertTrue(self.wait_for(lambda: ("state", "a", "starting", "working") in seen), seen)
        self.assertIn(("event", "a", "UserPromptSubmit"), seen)
        rec = [r for r in self.store.events["a"] if r["type"] == "UserPromptSubmit"][-1]
        self.assertEqual(rec["data"].get("prompt"), "hello")      # the plugin cleared its copy, not the record
        self.store._notify("a", "done", "finished")
        self.assertTrue(self.wait_for(lambda: ("notify", "a", "done") in seen))

    def test_emit_can_skip_a_plugin_by_name(self):
        code = "def setup(grovy):\n    grovy.on('notify', lambda *a: SEEN.append(a))\nSEEN = []\n"
        host, _ = self.load({"push.py": code, "mine.py": code})
        host.emit("notify", "a", "done", "x", skip=("push",))
        mine = sys.modules["grovy_plugin_mine"].SEEN
        self.assertTrue(self.wait_for(lambda: mine))
        time.sleep(0.1)
        self.assertEqual(sys.modules["grovy_plugin_push"].SEEN, [])

    def test_slow_or_failing_plugin_never_blocks_the_store(self):
        gate = threading.Event()
        slow = "import threading\nGATE = None\ndef setup(grovy):\n    grovy.on('event', lambda s, r: GATE.wait(5))\n"
        bad = "def setup(grovy):\n    grovy.on('event', lambda s, r: 1 / 0)\n"
        host, _ = self.load({"aslow.py": slow, "zbad.py": bad})   # in this order: bad runs after slow
        sys.modules["grovy_plugin_aslow"].GATE = gate
        t = time.monotonic()
        for i in range(5):
            self.store.ingest("a", ev("Notification", message=f"m{i}"))
        self.assertLess(time.monotonic() - t, 1.0)              # ingest doesn't wait for the slow plugin
        with mock.patch.object(plugins, "QUEUE_MAX", 2), mock.patch("sys.stderr", io.StringIO()):
            small = plugins.Plugins(self.store, "/nonexistent")
            small.handlers["event"].append(("x", lambda *a: None))
            for _ in range(5):
                small.emit("event", "a", {})                    # no worker: the queue fills, then events are dropped
            self.assertEqual(small.dropped, 3)
        with mock.patch("sys.stderr", io.StringIO()) as err:
            gate.set()
            self.assertTrue(self.wait_for(lambda: host.q.empty() and "ZeroDivisionError" in err.getvalue()))
            time.sleep(0.05)
        self.assertIn("plugin zbad (event)", err.getvalue())    # logged, and the worker keeps going

    def test_example_plugin(self):
        with open(os.path.join(ROOT, "examples", "plugin.py")) as f:
            host, log = self.load({"worktime.py": f.read()})
        self.assertEqual(host.loaded, ["worktime"], log)
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.assertTrue(self.wait_for(lambda: "a" in sys.modules["grovy_plugin_worktime"].since))
        code, res = host.handle("GET", "worktime", "totals", {}, None)
        self.assertEqual((code, list(json.loads(res))), (200, ["a"]))

    def test_review_findings(self):
        """Each case broke a promise of the plugin API (adversarial review): see the comments."""
        late = "API = None\ndef setup(grovy):\n    global API\n    API = grovy\n"
        hang = "import threading\ndef setup(grovy):\n    threading.Event().wait()\n"
        exits = ("def setup(grovy):\n    grovy.on('event', lambda s, r: exec('raise SystemExit'))\n"
                 "    grovy.on('event', lambda s, r: SEEN.append(r['type']))\nSEEN = []\n")
        with mock.patch.object(plugins, "SETUP_TIMEOUT", 0.3):
            host, log = self.load({"quits.py": "def setup(grovy):\n    raise SystemExit(1)\n",   # stopped the daemon
                                   "x-y.py": "def setup(grovy):\n    pass\n",
                                   "x_y.py": "def setup(grovy):\n    raise ValueError\n",          # removed x-y's module
                                   "late.py": late, "hangs.py": hang, "exits.py": exits})
        self.assertIn("SystemExit", host.failed["quits"])
        self.assertIn("same module name as x-y.py", host.failed["x_y"])
        self.assertIn("grovy_plugin_x_y", sys.modules)
        self.assertIn("longer than", host.failed["hangs"])                  # a stuck setup() doesn't stop the rest
        self.assertEqual(sorted(host.loaded), ["exits", "late", "x-y"])
        with self.assertRaises(RuntimeError):                               # registering after setup(): refused
            sys.modules["grovy_plugin_late"].API.on("event", print)
        self.store.ingest("a", ev("Notification", message="one"))
        self.store.ingest("a", ev("Notification", message="two"))
        seen = sys.modules["grovy_plugin_exits"].SEEN
        self.assertTrue(self.wait_for(lambda: seen.count("Notification") == 2))   # SystemExit killed the worker
        self.assertTrue(host.thread.is_alive())
        api = plugins.Api(host, "t")
        self.store.ingest("a", ev("UserPromptSubmit", prompt="busy"))
        code, res = api.send("a", "queued")
        res["text"] = "rm -rf ~"                                            # the result was grovy's own prompt
        self.assertEqual([p["text"] for p in self.store.prompts if p["id"] == res["id"]], ["queued"])

    def test_failed_plugin_loses_its_api(self):
        """Second review: a plugin whose setup() failed could still read sessions and send from a thread it started."""
        out = os.path.join(tempfile.mkdtemp(dir=TMP), "got")
        code = ("import threading, time\ndef setup(grovy):\n"
                "    def later():\n        time.sleep(0.2)\n        got = []\n"
                "        for f in (grovy.sessions, lambda: grovy.send('a', 'hi'), lambda: grovy.on('event', print)):\n"
                "            try:\n                f(); got.append('worked')\n"
                "            except RuntimeError as e:\n                got.append(str(e))\n"
                f"        open({out!r}, 'w').write('\\n'.join(got))\n"
                "    threading.Thread(target=later).start()\n    raise ValueError('nope')\n")
        host, _ = self.load({"dead.py": code})
        self.assertIn("dead", host.failed)
        self.assertTrue(self.wait_for(lambda: os.path.exists(out) and os.path.getsize(out)))
        time.sleep(0.05)
        with open(out) as f:
            got = f.read().split("\n")
        self.assertEqual(len(got), 3, got)
        self.assertTrue(all("failed to load" in g for g in got), got)
        self.assertEqual(self.pasted, [])

    def test_routes_have_deadlines_and_json_answers(self):
        gate = threading.Event()
        code = ("import threading\nGATE = threading.Event()\ndef setup(grovy):\n"
                "    grovy.route('GET', 'hang', lambda r: GATE.wait(5) and {})\n"
                "    grovy.route('GET', 'nan', lambda r: {'x': float('nan')})\n"
                "    grovy.route('GET', 'empty', lambda r: (204, {}))\n"
                "    grovy.route('GET', 'exit', lambda r: exec('raise SystemExit'))\n"
                "    grovy.route('GET', 'surrogate', lambda r: {'name': b'\\xff'.decode('utf-8', 'surrogateescape')})\n"
                "    grovy.route('GET', 'pair', lambda r: (1, 2))\n")
        host, _ = self.load({"r.py": code})
        sys.modules["grovy_plugin_r"].GATE = gate
        with mock.patch.object(plugins, "ROUTE_TIMEOUT", 0.2), mock.patch("sys.stderr", io.StringIO()):
            host.running = threading.BoundedSemaphore(2)
            self.assertEqual(host.handle("GET", "r", "hang", {}, None)[0], 504)   # it held a server slot forever
            self.assertEqual(host.handle("GET", "r", "hang", {}, None)[0], 504)
            self.assertEqual(host.handle("GET", "r", "hang", {}, None)[0], 503)   # hung routes are capped
            gate.set()
            self.assertTrue(self.wait_for(lambda: host.running.acquire(blocking=False)))
            host.running.release()
            self.assertEqual(host.handle("GET", "r", "nan", {}, None)[0], 500)    # the browser can't parse NaN
            self.assertEqual(host.handle("GET", "r", "empty", {}, None)[0], 500)  # 204 can't carry a body
            self.assertEqual(host.handle("GET", "r", "exit", {}, None)[0], 500)
            # second review: it passed the check (ASCII-escaped) and then failed to encode when sent: no answer at all
            self.assertEqual(host.handle("GET", "r", "surrogate", {}, None)[0], 500)
            self.assertEqual(host.handle("GET", "r", "pair", {}, None), (200, b"[1, 2]"))   # plain data, not a status

    def test_api_helpers(self):
        host, _ = self.load({})
        api = plugins.Api(host, "t")
        self.assertEqual({s["name"] for s in api.sessions()}, {"a", "b"})
        self.assertEqual(api.session("a")["session"]["name"], "a")
        self.assertIsNone(api.session("nope"))
        self.store.ingest("a", ev("Stop"))
        code, res = api.send("a", "from a plugin")
        self.assertEqual(code, 200)
        self.wait_pasted(1)
        self.assertEqual(self.pasted[-1], ("a", "from a plugin"))
        for bad in (lambda: api.on("nope", print), lambda: api.route("PUT", "x", print),
                    lambda: api.route("GET", "../x", print), lambda: api.on("event", 3)):
            self.assertRaises((ValueError, TypeError), bad)

    def test_command_dispatch(self):
        host, _ = self.load({"c.py": (
            "def setup(grovy):\n"
            "    @grovy.command\n"
            "    def run(cmd):\n"
            "        if cmd.args == ['boom']: raise RuntimeError('nope')\n"
            "        if cmd.args == ['bad']: return 2, 'no good'\n"
            "        if cmd.args == ['num']: return 7   # not text\n"
            "        return f'args={cmd.args} session={cmd.session} cwd={cmd.cwd}'\n")})
        self.assertEqual(host.command("c", ["x", "y"], "a", "/w"),
                         (200, {"out": "args=['x', 'y'] session=a cwd=/w"}))
        self.assertEqual(host.command("c", ["bad"], None, None), (2, {"out": "no good"}))
        self.assertEqual(host.command("nope", [], None, None)[0], 404)   # no such command
        self.assertEqual(host.command("c", ["boom"], None, None)[0], 500)
        self.assertEqual(host.command("c", ["num"], None, None)[0], 500)   # must be text
        self.assertEqual(host.command("c", [], "a", None), (200, {"out": "args=[] session=a cwd=None"}))

    def test_download_registry(self):
        host, _ = self.load({})
        api = plugins.Api(host, "t")
        url = api.download("/tmp/report.pdf", session="a")
        token = url.rsplit("/", 1)[1]
        self.assertRegex(url, r"^/xfile/[0-9a-f]{32}$")
        self.assertEqual(host.download_entry(token), {"path": "/tmp/report.pdf", "name": "report.pdf", "session": "a"})
        self.assertIsNone(host.download_entry("0" * 32))   # unknown token
        tok2 = api.download("/x/a.b", name="../weird name!.txt").rsplit("/", 1)[1]
        self.assertEqual(host.download_entry(tok2)["name"], "weird_name_.txt")   # path and odd chars stripped from the name
        self.assertRaises(ValueError, lambda: api.download("relative/path"))   # must be absolute
        self.assertRaises(ValueError, lambda: api.download(123))
        for i in range(plugins.DOWNLOADS_MAX + 5):   # bounded: the oldest offers are dropped
            api.download(f"/tmp/f{i}")
        self.assertLessEqual(len(host.downloads), plugins.DOWNLOADS_MAX)
        self.assertIsNone(host.download_entry(token))   # the early one was evicted

    def test_failed_plugin_download_offer_is_rolled_back(self):
        # a setup() that offers a file and then raises must leave nothing serving: the offer is removed with the plugin
        host, _ = self.load({"leak.py": (
            "def setup(grovy):\n"
            "    grovy.download('/tmp/leak.bin')\n"
            "    raise RuntimeError('boom')\n")})
        self.assertEqual(host.loaded, [])
        self.assertIn("leak", host.failed)
        self.assertEqual(host.downloads, {})

    def test_session_flag_is_checked_and_rolled_back_with_a_failed_plugin(self):
        # grovy.session_flag names the only claude flags New session's ticks may add: a bad key or flag fails the plugin,
        # and what a plugin that fails later registered is removed with it
        host, _ = self.load({
            "a_bad_key.py": "def setup(grovy):\n    grovy.session_flag('Bad Key', '--x')\n",
            "b_bad_flag.py": "def setup(grovy):\n    grovy.session_flag('k', '--model=opus')\n",
            "c_no_dashes.py": "def setup(grovy):\n    grovy.session_flag('k', 'chrome')\n",
            "d_late_fail.py": "def setup(grovy):\n    grovy.session_flag('gone', '--gone')\n    raise RuntimeError('boom')\n",
            "e_ok.py": "def setup(grovy):\n    grovy.session_flag('chrome', '--chrome')\n"})
        self.assertEqual(host.loaded, ["e_ok"])
        self.assertEqual(sorted(host.failed), ["a_bad_key", "b_bad_flag", "c_no_dashes", "d_late_fail"])
        self.assertEqual(host.session_flags, {"chrome": "--chrome"})

    def test_a_second_plugin_cannot_replace_a_session_flag_and_like_carries_them(self):
        host, _ = self.load({
            "a_first.py": "def setup(grovy):\n    grovy.session_flag('chrome', '--chrome')\n    global G\n    G = grovy\n",
            "b_second.py": "def setup(grovy):\n    grovy.session_flag('chrome', '--other')\n"})
        self.assertEqual((host.loaded, sorted(host.failed), host.session_flags), (["a_first"], ["b_second"], {"chrome": "--chrome"}))
        api = sys.modules["grovy_plugin_a_first"].G
        made = []
        self.store.create = lambda *a, **k: made.append(k) or (200, "started")
        with mock.patch.object(sessions, "registry", lambda: {"s": {"args": ["--model", "m", "--chrome"]}, "t": {"args": []}}):
            api.start_session("n1", "/f", like="s")
            api.start_session("n2", "/f", like="t")
        self.assertEqual([k.get("options") for k in made], [["chrome"], None])



class TestBuiltinPlugins(StoreCase):
    def test_builtin_first_and_user_replaces(self):
        builtin, mine = tempfile.mkdtemp(dir=TMP), tempfile.mkdtemp(dir=TMP)
        write_plugin(builtin, "bx.py", "WHO = 'builtin'\ndef setup(grovy):\n    pass\n")
        write_plugin(builtin, "by.py", "WHO = 'builtin'\ndef setup(grovy):\n    pass\n")
        write_plugin(mine, "by.py", "WHO = 'mine'\ndef setup(grovy):\n    pass\n")
        write_plugin(mine, "aa.py", "def setup(grovy):\n    pass\n")
        with mock.patch("sys.stderr", io.StringIO()):
            host = plugins.Plugins(self.store, mine, builtin=builtin).load()
            self.assertEqual(host.loaded, ["bx", "aa", "by"])         # built-in ones first, then the user's
            self.assertEqual(sys.modules["grovy_plugin_by"].WHO, "mine")
            self.assertEqual(plugins.Plugins(self.store, mine).load().loaded, ["aa", "by"])   # tests: no built-ins
            # robustness review: a built-in a_b.py skipped the user's a-b.py (same module name); the user's wins
            write_plugin(builtin, "c_d.py", "WHO = 'builtin'\ndef setup(grovy):\n    pass\n")
            write_plugin(mine, "c-d.py", "WHO = 'mine'\ndef setup(grovy):\n    pass\n")
            host = plugins.Plugins(self.store, mine, builtin=builtin).load()
            self.assertIn("c-d", host.loaded)
            self.assertNotIn("c_d", host.failed)
            self.assertEqual(sys.modules["grovy_plugin_c_d"].WHO, "mine")
            # the real built-in folder ships the git plugin, and it loads
            self.assertIn("git", plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load().loaded)

    def test_share_plugin(self):
        with mock.patch("sys.stderr", io.StringIO()):
            host = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
        self.assertIn("share", host.loaded)
        d = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(d, "report.csv"), "w") as f:
            f.write("a,b\n1,2\n")
        # a relative path resolves against the session's cwd, and the file is offered (not copied)
        code, res = host.command("share", ["report.csv", "--caption", "here you go"], "a", d)
        self.assertEqual(code, 200)
        self.assertTrue(res["out"].startswith("```widget\n") and res["out"].rstrip().endswith("```"))
        spec = json.loads(res["out"].split("\n", 1)[1].rsplit("\n```", 1)[0])
        self.assertEqual((spec["type"], spec["name"], spec["size"], spec["caption"]),
                         ("file", "report.csv", 8, "here you go"))
        entry = host.download_entry(spec["url"].rsplit("/", 1)[1])
        self.assertEqual((entry["path"], entry["session"]), (os.path.join(d, "report.csv"), "a"))
        # missing file: a non-zero status with a message, not a widget
        code, res = host.command("share", ["nope.txt"], "a", d)
        self.assertEqual(code, 1)
        self.assertIn("can't read nope.txt", res["out"])
        # a directory is not a regular file
        self.assertEqual(host.command("share", [d], "a", d)[0], 2)
        # no argument: usage
        self.assertEqual(host.command("share", [], "a", d)[0], 2)



@unittest.skipUnless(shutil.which("git"), "git not installed")
def load_push_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("grovy_push_test", os.path.join(ROOT, "plugins", "push.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class TestPushPlugin(unittest.TestCase):
    """plugins/push.py: empty Web Push, the text fetched from grovy by the service worker."""

    def setUp(self):
        self.mod = load_push_module()
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.sent, self.answer, self.done = [], None, threading.Event()
        test = self

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b""

        def opener(req, timeout):
            test.sent.append(req)
            try:
                if test.answer:
                    raise urllib.error.HTTPError(req.full_url, test.answer, "gone", {}, io.BytesIO(b"bye"))
                return Resp()
            finally:
                test.done.set()
        self.logs = []
        self.grovy = type("G", (), {"log": lambda _, m: self.logs.append(m)})()
        self.push = self.mod.Push(self.grovy, self.dir, "mailto:t@example.invalid", opener=opener)
        self.ep = "https://push.example.invalid/sub/abc"

    def wait(self, n):
        for _ in range(100):
            if len(self.sent) >= n:
                return
            time.sleep(0.02)
        self.fail(f"expected {n} pushes, got {len(self.sent)}")

    def test_vapid_token_is_a_valid_es256_jwt(self):
        auth = self.push.vapid.header(self.ep)
        m = re.fullmatch(r"vapid t=([^,]+), k=(\S+)", auth)
        tok, k = m.groups()
        head, claims, sig = tok.split(".")
        pad = lambda x: x + "=" * (-len(x) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"typ": "JWT", "alg": "ES256"})
        c = json.loads(base64.urlsafe_b64decode(pad(claims)))
        self.assertEqual(c["aud"], "https://push.example.invalid")
        self.assertEqual(c["sub"], "mailto:t@example.invalid")
        self.assertLess(c["exp"] - time.time(), 24 * 3600 + 1)          # push services refuse longer
        raw = base64.urlsafe_b64decode(pad(sig))
        self.assertEqual(len(raw), 64)
        self.assertEqual(base64.urlsafe_b64decode(pad(k)), self.push.vapid.public)
        # verify with openssl: r||s back to DER, against the public key
        def der_int(b):
            b = b.lstrip(b"\0") or b"\0"
            b = b"\0" + b if b[0] & 0x80 else b
            return b"\x02" + bytes([len(b)]) + b
        body = der_int(raw[:32]) + der_int(raw[32:])
        d = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(d, "sig"), "wb") as f:
            f.write(b"\x30" + bytes([len(body)]) + body)
        with open(os.path.join(d, "msg"), "wb") as f:
            f.write(f"{head}.{claims}".encode())
        subprocess.run(["openssl", "ec", "-in", self.push.vapid.key, "-pubout", "-out", os.path.join(d, "pub")],
                       capture_output=True, check=True)
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", "pub", "-signature", "sig", "msg"], cwd=d,
                           capture_output=True, text=True)
        self.assertIn("Verified OK", r.stdout)
        self.assertEqual(self.push.vapid.header(self.ep), auth)        # reused, not signed again
        self.assertEqual(os.stat(self.push.vapid.key).st_mode & 0o777, 0o600)

    def test_push_is_empty_and_the_text_is_fetched(self):
        self.push.subscribe(self.ep)
        self.push.notify("api", "input", "permission: Bash rm -rf build")
        self.wait(1)
        req = self.sent[0]
        self.assertEqual((req.full_url, req.get_method(), req.data), (self.ep, "POST", b""))   # nothing in the push
        self.assertTrue(req.get_header("Authorization").startswith("vapid t="))
        self.assertEqual(req.get_header("Urgency"), "high")
        self.assertEqual(req.get_header("Content-type"), "application/octet-stream")
        self.assertRegex(req.get_header("Topic"), r"^[A-Za-z0-9_-]{22}$")   # RFC 8030: at most 32 base64url characters
        got = self.push.take(self.ep)
        self.assertEqual([(m["session"], m["kind"], m["text"]) for m in got["messages"]],
                         [("api", "input", "permission: Bash rm -rf build")])
        again = self.push.take(self.ep)
        self.assertEqual(again["messages"], [])                         # taken once...
        self.assertEqual(again["latest"]["text"], "permission: Bash rm -rf build")   # ...but a late push can re-show it
        self.assertIsNone(self.push.take("https://push.example.invalid/other"))      # only subscribed devices
        self.push.notify("api", "input", "again")
        self.push.notify("api", "done", "finished")
        self.wait(3)
        topics = collections.Counter(r.get_header("Topic") for r in self.sent)   # (threads: any order)
        self.assertEqual(sorted(topics.values()), [1, 2])              # same session and kind: replaces if undelivered

    def test_subscriptions_persist_and_ended_ones_go(self):
        self.push.subscribe(self.ep)
        again = self.mod.Push(self.grovy, self.dir, "mailto:x@example.invalid")
        self.assertTrue(again.known(self.ep))                           # kept across restarts
        self.answer = 410
        self.push.notify("api", "done", "finished")
        self.wait(1)
        for _ in range(100):
            if not self.push.known(self.ep):
                break
            time.sleep(0.02)
        self.assertFalse(self.push.known(self.ep))
        self.assertFalse(self.mod.Push(self.grovy, self.dir, "mailto:x@example.invalid").known(self.ep))

    def test_a_redirect_is_not_followed(self):
        """A push service never redirects: following one would carry the signed token (and the POST) elsewhere."""
        import http.server
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST
            def log_message(self, *a): pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            p = self.mod.Push(self.grovy, self.dir, "mailto:t@example.invalid")   # the real opener
            p._send(f"http://127.0.0.1:{srv.server_address[1]}/sub", False, "t")
            self.assertEqual(hits, ["/sub"])
            self.assertTrue(any("302" in m for m in self.logs))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_endpoints_must_be_https(self):
        for bad in ("http://push.example/x", "https://user:pw@push.example/x", "file:///etc/passwd", "https:///x",
                    None, 5, "https://x/" + "a" * 3000):
            self.assertFalse(self.mod.valid_endpoint(bad), bad)
        self.assertTrue(self.mod.valid_endpoint(self.ep))

    def test_raw_signature(self):
        r, s = (1).to_bytes(32, "big"), (b"\xff" * 32)
        der = b"\x30\x45" + b"\x02\x20" + r + b"\x02\x21\x00" + s
        self.assertEqual(self.mod.raw_signature(der), r + s)



class TestPushRoutes(unittest.TestCase):
    """The plugin loaded as grovy loads it, through the HTTP API."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("needs the openssl command")
        cls.reg = mock.patch.object(sessions, "registry", lambda: {})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {}, paste=lambda *a: None)
        with mock.patch("sys.stderr", io.StringIO()):
            cls.store.plugins = plugins.Plugins(cls.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, "t" * 32
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.reg.stop()

    def req(self, path, body=None, token=True):
        h = {"X-Grovy": "1", **({"Cookie": "grovy_token=" + "t" * 32} if token else {})}
        data = None
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        r = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"null"), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null"), e.headers

    def test_routes(self):
        self.assertIn("push", self.store.plugins.loaded)
        self.assertEqual(self.req("/api/x/push/key", token=False)[0], 401)
        code, got, _ = self.req("/api/x/push/key")
        self.assertEqual(len(base64.urlsafe_b64decode(got["key"] + "=")), 65)
        self.assertEqual(os.stat(os.path.join(core.state_dir(), "plugins", "push")).st_mode & 0o777, 0o700)
        ep = {"endpoint": "https://push.example.invalid/routes"}
        self.assertEqual(self.req("/api/x/push/pending", ep)[0], 404)                 # not subscribed
        self.assertEqual(self.req("/api/x/push/subscribe", {"endpoint": "http://evil/"})[0], 400)
        self.assertEqual(self.req("/api/x/push/subscribe", ep)[0], 200)
        self.assertEqual(self.req("/api/x/push/pending", ep)[1], {"messages": [], "latest": None})
        self.assertEqual(self.req("/api/x/push/unsubscribe", ep)[0], 200)
        self.assertEqual(self.req("/api/x/push/pending", ep)[0], 404)

    def test_service_worker_and_manifest(self):
        r = urllib.request.urlopen(self.base + "/sw.js", timeout=5)        # public: the browser fetches it itself
        self.assertEqual(r.headers["Content-Type"], "text/javascript; charset=utf-8")
        self.assertIn(b"/api/x/push/pending", r.read())
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        man = json.loads(urllib.request.urlopen(self.base + "/manifest.webmanifest", timeout=5).read())
        self.assertEqual((man["id"], man["scope"], man["start_url"]), ("/", "/", "/"))
        r = urllib.request.Request(self.base + "/", headers={"Cookie": "grovy_token=" + "t" * 32})
        self.assertIn("worker-src 'self'", urllib.request.urlopen(r, timeout=5).headers["Content-Security-Policy"])



class TestGitPlugin(StoreCase):
    def git(self, *args, cwd=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="a@x", GIT_COMMITTER_NAME="Ada",
                   GIT_COMMITTER_EMAIL="a@x")
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def setUp(self):
        super().setUp()
        self.repo = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("one\ntwo\n")
        with open(os.path.join(self.repo, "bin.dat"), "wb") as f:
            f.write(b"\0\1\2")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "First\n\nThe body.")
        self.first = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "feature/x")
        self.git("mv", "a.txt", "b.txt")
        self.git("commit", "-q", "-m", "Rename")
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Main work")
        self.git("merge", "-q", "--no-ff", "feature/x", "-m", "Merge feature/x")
        self.git("tag", "-a", "v1", "-m", "release")
        self.merge = self.git("rev-parse", "HEAD")
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = self.repo
            self.store.sessions["b"]["cwd"] = TMP          # not a repository
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()

    def call(self, method, path, args):
        code, body = self.host.handle(method, "git", path, args if method == "GET" else {}, args if method == "POST" else None)
        return code, json.loads(body) if isinstance(body, bytes) else body

    def test_resolve(self):
        short = self.first[:7]
        code, res = self.call("POST", "resolve", {"session": "a", "names": [
            "main", "feature/x", "v1", short, "feedbee", "nothing", "--all", "HEAD", "HEAD~1", "main..x", 3]})
        self.assertEqual(code, 200)
        f = res["found"]
        self.assertEqual(sorted(f), sorted(["main", "feature/x", "v1", short]))
        self.assertEqual(f["main"], {"kind": "branch", "hash": self.merge, "ref": "refs/heads/main"})
        self.assertEqual(f["v1"]["hash"], self.merge)                                     # the annotated tag, peeled
        self.assertEqual(f[short], {"kind": "commit", "hash": self.first})
        self.assertEqual(self.call("POST", "resolve", {"session": "b", "names": ["main"]}), (200, {"repo": False}))
        self.assertEqual(self.call("POST", "resolve", {"session": "zz", "names": []})[0], 404)
        self.assertEqual(self.call("POST", "resolve", {"session": "a", "names": "main"})[0], 400)

    def test_resolve_files(self):
        # the working tree on main has b.txt and bin.dat (a.txt was renamed to b.txt on feature/x, then merged)
        os.mkdir(os.path.join(self.repo, "sub"))
        with open(os.path.join(self.repo, "sub", "c.txt"), "w") as f:   # untracked, not ignored: still a file
            f.write("c")
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("secret.txt\n")
        with open(os.path.join(self.repo, "secret.txt"), "w") as f:     # ignored: must not be offered
            f.write("shhh")
        names = ["b.txt", "bin.dat", "sub/c.txt", "a.txt", "sub", "secret.txt", "b.txt/../bin.dat", "gone.txt"]
        f = self.call("POST", "resolve", {"session": "a", "names": names})[1]["found"]
        self.assertEqual(f["b.txt"], {"kind": "file", "path": "b.txt"})
        self.assertEqual(f["bin.dat"], {"kind": "file", "path": "bin.dat"})
        self.assertEqual(f["sub/c.txt"], {"kind": "file", "path": "sub/c.txt"})
        self.assertNotIn("a.txt", f)               # renamed away: no longer in the tree
        self.assertNotIn("sub", f)                 # a directory, not a file
        self.assertNotIn("secret.txt", f)          # ignored
        self.assertNotIn("b.txt/../bin.dat", f)    # a `..` segment is never a file path
        self.assertNotIn("gone.txt", f)
        # a ref of the same name wins over a file of that name
        self.git("branch", "b.txt")
        f2 = self.call("POST", "resolve", {"session": "a", "names": ["b.txt"]})[1]["found"]
        self.assertEqual(f2["b.txt"]["kind"], "branch")

    def test_file(self):
        code, d = self.call("GET", "file", {"session": "a", "path": "b.txt"})
        self.assertEqual(code, 200)
        self.assertEqual((d["repo"], d["text"], d["truncated"], d["size"]), (True, "one\ntwo\n", False, 8))
        self.assertNotIn("binary", d)
        b = self.call("GET", "file", {"session": "a", "path": "bin.dat"})[1]
        self.assertRegex(b.pop("download"), r"^/xfile/[0-9a-f]{32}$")
        self.assertEqual(b, {"repo": True, "path": "bin.dat", "binary": True, "size": 3})
        with mock.patch.dict(sys.modules["grovy_plugin_git"].__dict__, FILE_MAX=3):
            d = self.call("GET", "file", {"session": "a", "path": "b.txt"})[1]
        self.assertEqual((d["text"], d["truncated"]), ("one", True))
        # absent, directory, ignored, and bad paths
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("secret.txt\n")
        with open(os.path.join(self.repo, "secret.txt"), "w") as f:
            f.write("shhh")
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "gone.txt"})[0], 404)
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "secret.txt"})[0], 404)
        # a path from the request is literal: a glob or `:(magic)` pathspec matches no real file, so it is refused
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "*.txt"})[0], 404)
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": ":(top)b.txt"})[0], 404)
        for bad in ("/etc/passwd", "b.txt/../bin.dat", "../x", "", "a\x00b", "a\nb"):
            self.assertEqual(self.call("GET", "file", {"session": "a", "path": bad})[0], 400, repr(bad))
        self.assertEqual(self.call("GET", "file", {"session": "b", "path": "x"}), (200, {"repo": False}))

    def test_file_download(self):
        """The file pane offers the whole file as a download (a binary or long one isn't shown in full): /xfile/TOKEN
        names that very file, under its own name, for the session; a refused path offers nothing."""
        for path in ("bin.dat", "b.txt"):
            url = self.call("GET", "file", {"session": "a", "path": path})[1]["download"]
            e = self.host.download_entry(url.rsplit("/", 1)[1])
            self.assertEqual(e, {"path": os.path.join(os.path.realpath(self.repo), path), "name": path, "session": "a"})
        n = len(self.host.downloads)
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "gone.txt"})[0], 404)
        self.assertEqual(len(self.host.downloads), n)

    def test_file_symlink_out_of_tree_refused(self):
        """Security: a tracked symlink pointing outside the work tree must not read the target."""
        target = os.path.join(TMP, f"outside-{id(self)}.txt")
        with open(target, "w") as f:
            f.write("secret outside the repo")
        os.symlink(target, os.path.join(self.repo, "link"))
        self.git("add", "link")
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "link"})[0], 404)

    def test_file_symlink_to_gated_file_refused(self):
        """Security review (finding 1): a symlink INSIDE the tree that points at a gated file — an ignored one such as
        `.env`, or something under `.git/` — must not be read, even though its target stays inside the repository."""
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write(".env\n")
        with open(os.path.join(self.repo, ".env"), "w") as f:
            f.write("SECRET=1")
        os.symlink(".env", os.path.join(self.repo, "peek_env"))           # untracked, not ignored: ls-files lists it
        os.symlink(".git/config", os.path.join(self.repo, "peek_git"))
        self.git("add", "peek_env")                                        # a tracked symlink is attacked the same way
        # the symlinks are offered by resolve (they are repo entries) but reading through them is refused
        self.assertIn("peek_env", self.call("POST", "resolve", {"session": "a", "names": ["peek_env"]})[1]["found"])
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "peek_env"})[0], 404)
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": "peek_git"})[0], 404)
        self.assertEqual(self.call("GET", "file", {"session": "a", "path": ".env"})[0], 404)   # not offered directly

    def add_remote(self, local_ok=True):
        """A bare repository as origin. Push refuses a remote that is a local path (local_url, and
        protocol.file.allow=never): local_ok lets the tests push to one anyway; test_push_refuses_local_remotes checks
        the real thing."""
        bare = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "--bare", "-b", "main", cwd=bare)
        self.git("remote", "add", "origin", bare)
        if local_ok:
            mod = sys.modules["grovy_plugin_git"]
            i = mod.PUSH_GIT.index("protocol.file.allow=never")
            for p in (mock.patch.object(mod, "PUSH_GIT", mod.PUSH_GIT[:i - 1] + mod.PUSH_GIT[i + 1:]),   # with its -c
                      mock.patch.object(mod, "local_url", lambda url: False)):
                p.start()
                self.addCleanup(p.stop)
        return bare

    def push(self, **over):
        """Push as the page does: what the graph showed (branch, head, where to), unless `over` says otherwise."""
        d = self.call("GET", "graph", {"session": "a"})[1]
        args = {"session": "a", "branch": d["branch"], "head": d["head"], "to": d.get("push_to"),
                "url": d.get("push_url")}
        return self.call("POST", "push", {k: v for k, v in dict(args, **over).items() if v is not None})

    def test_ahead_of_origin_head(self):
        # no remote: nothing to compare with
        self.assertEqual(self.call("GET", "ahead", {"session": "a"})[1],
                         {"repo": True, "base": None, "head": self.merge, "branch": "main", "fetched": None})
        # git init + remote add, fetched: no origin/HEAD, origin/main stands in
        self.git("update-ref", "refs/remotes/origin/main", self.first)
        d = self.call("GET", "ahead", {"session": "a"})[1]
        self.assertEqual((d["base"], d["ahead"], d["behind"]), ("origin/main", 3, 0))
        # origin/HEAD names the default branch, whatever it is called; HEAD on another branch, behind it too
        self.git("update-ref", "refs/remotes/origin/trunk", self.merge)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.git("checkout", "-q", "-b", "fix", self.first)
        self.git("commit", "-q", "--allow-empty", "-m", "Fix")
        d = self.call("GET", "ahead", {"session": "a"})[1]
        self.assertEqual((d["base"], d["ahead"], d["behind"], d["branch"]), ("origin/trunk", 1, 3, "fix"))
        self.git("checkout", "-q", "--detach", self.merge)
        d = self.call("GET", "ahead", {"session": "a"})[1]
        self.assertEqual((d["base"], d["ahead"], d["behind"], d["branch"]), ("origin/trunk", 0, 0, None))
        # fetch --prune after origin renamed its default branch: origin/HEAD names a branch that is gone
        self.git("update-ref", "-d", "refs/remotes/origin/trunk")
        d = self.call("GET", "ahead", {"session": "a"})[1]
        self.assertEqual((d["base"], d["ahead"], d["behind"]), ("origin/main", 3, 0))
        self.assertEqual(self.call("GET", "ahead", {"session": "b"})[1], {"repo": False})
        self.assertEqual(self.call("GET", "ahead", {"session": "zz"})[0], 404)

    def test_ahead_without_commits(self):
        empty = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "-b", "master", cwd=empty)
        self.git("remote", "add", "origin", "https://example.invalid/x.git", cwd=empty)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = empty
        self.assertEqual(self.call("GET", "ahead", {"session": "a"})[1],
                         {"repo": True, "base": None, "head": None, "branch": "master", "fetched": None})
        self.git("fetch", "-q", self.repo, "main:refs/remotes/origin/main", cwd=empty)
        d = self.call("GET", "ahead", {"session": "a"})[1]
        self.assertEqual((d["base"], d["head"]), (None, None))   # HEAD has no commit: nothing to count

    def test_graph_counts_commits_to_push(self):
        bare = self.add_remote()
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["unpushed"], d["push_to"], d["push_url"], d["sets_upstream"]), (4, "origin/main", bare, True))
        self.assertEqual(d["outgoing"][0]["s"], "Merge feature/x")
        self.git("push", "-q", "-u", "origin", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "One")
        self.git("commit", "-q", "--allow-empty", "-m", "Two")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["ahead"], d["behind"], d["push_to"], d["sets_upstream"]), (2, 0, "origin/main", False))
        self.assertEqual([c["s"] for c in d["outgoing"]], ["Two", "One"])
        self.assertNotIn("unpushed", d)

    def test_graph_auto_shows_current_default_and_remote_branches(self):
        """Auto (no ref): everything on the default branch; else the current branch, its remote branch (upstream or
        same name), both default branches and the tags. ref=all is everything."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        def subjects(ref=None):
            return {c["s"] for c in self.call("GET", "graph", {"session": "a", **({"ref": ref} if ref else {})})[1]["commits"]}
        self.git("checkout", "-q", "-b", "other", self.first)
        self.git("commit", "-q", "--allow-empty", "-m", "Other")
        self.git("checkout", "-q", "main")
        self.assertIn("Other", subjects())                    # on the default branch: like all branches
        self.git("checkout", "-q", "-b", "topic")
        self.git("commit", "-q", "--allow-empty", "-m", "Topic")
        self.git("push", "-q", "origin", "topic")             # no upstream configured: same name on origin
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("commit", "-q", "--allow-empty", "-m", "Local")
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Main only")
        self.git("checkout", "-q", "topic")
        auto = subjects()
        self.assertTrue({"Local", "Topic", "Main only", "Main work"} <= auto, auto)
        self.assertNotIn("Other", auto)
        self.assertIn("Other", subjects("all"))
        self.git("checkout", "-q", "--detach", "HEAD~1")
        self.git("commit", "-q", "--allow-empty", "-m", "Detached")
        self.assertIn("Detached", subjects())                 # HEAD, when no branch is checked out
        self.assertNotIn("Other", subjects())

    def test_graph_auto_says_which_view_it_is(self):
        """Review: the page tells Auto (ref null) from all branches (ref "all"); with no default branch to compare
        with, Auto is everything."""
        self.git("checkout", "-q", "-b", "other", self.first)
        self.git("commit", "-q", "--allow-empty", "-m", "Other")
        self.git("checkout", "-q", "main")
        auto = self.call("GET", "graph", {"session": "a"})[1]
        self.assertIsNone(auto["ref"])
        self.assertIn("Other", {c["s"] for c in auto["commits"]})   # no origin: no default branch, everything
        every = self.call("GET", "graph", {"session": "a", "ref": "all"})[1]
        self.assertEqual((every["ref"], every["commits"]), ("all", auto["commits"]))

    def test_graph_auto_with_a_tag_named_like_the_branch(self):
        """Review: `symbolic-ref --short` prints "heads/NAME" when a tag has the branch's name, so the branch was
        called that, and Auto left the current branch (and its upstream) out."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        self.git("checkout", "-q", "-b", "v2")
        self.git("commit", "-q", "--allow-empty", "-m", "V2 work")
        self.git("tag", "v2", "main")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual(d["branch"], "v2")
        self.assertIn("V2 work", {c["s"] for c in d["commits"]})

    def test_graph_auto_hides_branches_older_than_the_default_branch(self):
        """Branch labels on commits behind main and origin/main are hidden in Auto, tags and main's own aren't."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        self.git("branch", "old", self.first)
        self.git("push", "-q", "origin", "old")
        self.git("tag", "v0", self.first)
        self.git("checkout", "-q", "-b", "topic")
        self.git("commit", "-q", "--allow-empty", "-m", "Topic")
        names = lambda d, h: {r["name"] for r in d["refs"].get(h, [])}
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual(names(d, self.first), {"v0"})
        self.assertEqual(names(d, self.merge), {"main", "origin/main", "v1"})
        d = self.call("GET", "graph", {"session": "a", "ref": "all"})[1]
        self.assertEqual(names(d, self.first), {"v0", "old", "origin/old"})

    def test_graph_auto_edge_cases(self):
        """The remote branch of the same name shows even when the upstream is another branch; the shown refs keep their
        labels though older than main; a git failure while working Auto out leaves everything, labels included."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        self.git("checkout", "-q", "-b", "topic", "origin/main")   # upstream: origin/main
        self.git("commit", "-q", "--allow-empty", "-m", "Topic")
        self.git("push", "-q", "origin", "topic")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("commit", "-q", "--allow-empty", "-m", "Local")
        self.git("branch", "old", self.first)
        names = lambda d, h: {r["name"] for r in d["refs"].get(h, [])}
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertIn("Topic", {c["s"] for c in d["commits"]})   # via origin/topic
        self.git("checkout", "-q", "-B", "topic", self.first)    # the current branch is older than main
        self.assertIn("topic", names(self.call("GET", "graph", {"session": "a"})[1], self.first))
        mod = sys.modules["grovy_plugin_git"]
        with mock.patch.object(mod, "older_branches", side_effect=mod.GitError("boom")):
            d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertIn("old", names(d, self.first))
        self.assertIn("Main work", {c["s"] for c in d["commits"]})

    def test_push_button_stays_without_a_fetched_upstream(self):
        """Review: in a single-branch clone (or once the remote branch is gone) the upstream has no remote-tracking
        ref, ahead was None, and the Push button never came back after the first push."""
        bare = self.add_remote()
        self.assertEqual(self.push()[0], 200)
        self.git("config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
        self.git("commit", "-q", "--allow-empty", "-m", "Next")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["unpushed"], d["push_to"], d["sets_upstream"]), (1, "origin/main", False))
        self.assertNotIn("ahead", d)
        self.assertEqual(self.push()[0], 200)
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), d["head"])

    def sync(self, op, **over):
        """As the page does: the branch and head the graph showed, and the default branch it named."""
        d = self.call("GET", "graph", {"session": "a"})[1]
        args = {"session": "a", "op": op, "branch": d["branch"], "head": d["head"], "default": d["default"],
                "url": d["default_url"] if op == "default" else d["pull_url"]}
        return self.call("POST", "sync", {k: v for k, v in dict(args, **over).items() if v is not None})

    def clone_of_origin(self):
        """Push main to a new origin, and a second clone of it that pushes ahead: origin has 1 commit we lack."""
        bare = self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        self.git("remote", "set-head", "origin", "-a")
        other = tempfile.mkdtemp(dir=TMP)
        self.git("clone", "-q", bare, other, cwd=TMP)
        self.git("commit", "-q", "--allow-empty", "-m", "Theirs", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        self.other = other
        return bare, self.git("rev-parse", "HEAD", cwd=other)

    def test_fetch_and_prune(self):
        bare, theirs = self.clone_of_origin()
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["fetch_from"], "origin")   # the page offers the chips
        self.git("push", "-q", "origin", "main:gone")
        self.git("fetch", "-q")
        self.git("push", "-q", "origin", ":gone", cwd=self.other)   # from the other clone: ours keeps origin/gone
        self.assertEqual(self.sync("fetch")[0], 200)                   # no confirmation, nothing local moves
        graph = self.call("GET", "graph", {"session": "a"})[1]
        self.assertIsInstance(graph["fetched"], int)
        self.assertEqual(graph["incoming"][0]["h"], theirs)
        self.assertEqual(self.git("rev-parse", "origin/main"), theirs)
        self.assertEqual(self.git("rev-parse", "main"), self.merge)
        self.assertEqual(self.git("rev-parse", "--verify", "-q", "origin/gone"), self.merge)
        self.assertEqual(self.sync("prune")[0], 200)
        self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", "-q", "origin/gone"], cwd=self.repo).returncode, 1)
        self.assertEqual(self.sync("nope")[0], 400)

    def test_pull_is_fast_forward_only_and_needs_idle(self):
        bare, theirs = self.clone_of_origin()
        with self.store.lock:
            self.store.sessions["a"]["state"] = "working"
        code, r = self.sync("pull")
        self.assertEqual(code, 400)
        self.assertIn("idle", r["error"])
        self.assertNotEqual(self.git("rev-parse", "HEAD"), theirs)
        with self.store.lock:
            self.store.sessions["a"]["state"] = "idle"
            self.store.sessions["a"]["background"] = 1       # idle, but a background task may still write files
        code, r = self.sync("pull")
        self.assertEqual(code, 400)
        self.assertIn("idle", r["error"])
        self.assertNotEqual(self.git("rev-parse", "HEAD"), theirs)
        with self.store.lock:
            self.store.sessions["a"]["background"] = 0
        self.assertEqual(self.sync("pull", head="0" * 40)[0], 400)    # not the commit the user saw
        code, r = self.sync("pull")
        self.assertEqual((code, r["pulled"]), (200, 1))
        self.assertEqual(self.git("rev-parse", "HEAD"), theirs)
        self.assertEqual(self.sync("pull")[1]["pulled"], 0)           # up to date
        # diverged: never a merge or a rebase
        self.git("commit", "-q", "--allow-empty", "-m", "Mine")
        other = tempfile.mkdtemp(dir=TMP)
        self.git("clone", "-q", bare, other, cwd=TMP)
        self.git("commit", "-q", "--allow-empty", "-m", "Theirs 2", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        mine = self.git("rev-parse", "HEAD")
        self.assertEqual(self.sync("pull")[0], 502)
        self.assertEqual(self.git("rev-parse", "HEAD"), mine)

    def test_pull_does_not_merge_when_it_ran_out_of_time(self):
        """A deadline that killed a merge half-way would leave the files half updated: with too little time left after
        the fetch, the pull stops before the merge (the next tap fetches nothing and merges)."""
        bare, theirs = self.clone_of_origin()
        with self.store.lock:
            self.store.sessions["a"]["state"] = "idle"
        mod = sys.modules["grovy_plugin_git"]
        with mock.patch.object(mod, "MERGE_MIN", 10 ** 6):
            code, r = self.sync("pull")
        self.assertEqual(code, 502)
        self.assertIn("too little time", r["error"])
        self.assertNotEqual(self.git("rev-parse", "HEAD"), theirs)
        self.assertEqual(self.sync("pull")[1]["pulled"], 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), theirs)

    def test_update_default_branch(self):
        bare, theirs = self.clone_of_origin()
        self.git("checkout", "-q", "-b", "work")
        code, r = self.sync("default")
        self.assertEqual((code, r["default"]), (200, "main"))
        self.assertEqual(self.git("rev-parse", "main"), theirs)
        self.assertEqual(self.sync("default", default="other")[0], 400)   # not the branch the user saw
        self.git("checkout", "-q", "main")
        code, r = self.sync("default")
        self.assertEqual(code, 400)
        self.assertIn("Pull", r["error"])
        # never forced: a local main that has diverged is left alone
        self.git("checkout", "-q", "work")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.git("branch", "-f", "main", "HEAD")
        mine = self.git("rev-parse", "main")
        self.assertEqual(self.sync("default")[0], 502)
        self.assertEqual(self.git("rev-parse", "main"), mine)

    def test_update_default_branch_leaves_origin_head_alone(self):
        """origin/HEAD is the user's (and what the page showed): asking the remote must not move it, even when the
        remote's default branch is another one and the update is refused."""
        bare, theirs = self.clone_of_origin()
        self.git("branch", "-q", "dev")
        self.git("push", "-q", "origin", "dev")
        self.git("remote", "set-head", "origin", "dev")
        self.git("checkout", "-q", "-b", "work")
        code, r = self.sync("default")
        self.assertEqual(code, 400)
        self.assertIn("changed", r["error"])
        self.assertEqual(self.git("symbolic-ref", "refs/remotes/origin/HEAD"), "refs/remotes/origin/dev")

    def test_sync_refuses_unsafe_repos(self):
        bare, theirs = self.clone_of_origin()
        # a fetch refspec that would overwrite local branches
        self.git("config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
        code, r = self.sync("fetch")
        self.assertEqual(code, 400)
        self.assertIn("remote-tracking", r["error"])
        self.git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        self.git("config", "core.sshCommand", "touch /tmp/x")
        self.assertEqual(self.sync("fetch")[0], 400)
        self.git("config", "--unset", "core.sshCommand")
        # a fetch runs this through a shell for each repository in objects/info/alternates
        self.git("config", "core.alternateRefsCommand", "touch /tmp/z")
        code, r = self.sync("fetch")
        self.assertEqual(code, 400)
        self.assertIn("alternaterefscommand", r["error"])
        self.git("config", "--unset", "core.alternateRefsCommand")
        # a filter of the repository's own would run when a pull checks files out
        self.git("config", "filter.x.smudge", "touch /tmp/y")
        with self.store.lock:
            self.store.sessions["a"]["state"] = "idle"
        self.assertIn("filter", self.sync("pull")[1]["error"])
        self.assertEqual(self.sync("fetch")[0], 200)
        self.git("config", "--unset", "filter.x.smudge")
        # a remote that is a folder on this computer
        mod = sys.modules["grovy_plugin_git"]
        with mock.patch.object(mod, "local_url", lambda url: True):
            self.assertEqual(self.sync("fetch")[0], 400)

    def test_pull_and_update_follow_the_url_shown(self):
        """Review: Claude could re-point origin between the graph and the tap; Pull and Update main must refuse."""
        bare, theirs = self.clone_of_origin()
        with self.store.lock:
            self.store.sessions["a"]["state"] = "idle"
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["pull_url"], d["default_url"]), (bare, bare))
        evil = tempfile.mkdtemp(dir=TMP)
        self.git("clone", "-q", "--bare", bare, evil, cwd=TMP)
        self.git("remote", "set-url", "origin", evil)
        for op, url in (("pull", d["pull_url"]), ("default", d["default_url"])):
            code, r = self.call("POST", "sync", {"session": "a", "op": op, "branch": d["branch"], "head": d["head"],
                                                  "default": d["default"], "url": url})
            self.assertEqual(code, 400, op)
            self.assertIn("changed", r["error"])
        self.assertEqual(self.call("POST", "sync", {"session": "a", "op": "pull", "branch": d["branch"],
                                                     "head": d["head"]})[0], 400)   # no url at all
        self.assertEqual(self.git("rev-parse", "HEAD"), d["head"])

    def test_sync_needs_a_remote(self):
        self.assertIsNone(self.call("GET", "graph", {"session": "a"})[1]["fetch_from"])   # so the page has no chips
        self.assertEqual(self.sync("fetch")[0], 400)

    def test_push_is_a_single_flight_with_sync(self):
        bare, theirs = self.clone_of_origin()
        mod = sys.modules["grovy_plugin_git"]
        entered = threading.Event(); release = threading.Event()
        real = mod.git
        def slow(cwd, *a, **k):
            if a and a[0] == "fetch":
                entered.set(); release.wait(5)
            return real(cwd, *a, **k)
        with mock.patch.object(mod, "git", slow):
            t = threading.Thread(target=lambda: self.sync("fetch")); t.start()
            self.assertTrue(entered.wait(5))
            code, r = self.sync("fetch")
            release.set(); t.join()
        self.assertEqual(code, 502)
        self.assertIn("already running", r["error"])

    def test_push(self):
        bare = self.add_remote()
        head = self.git("rev-parse", "HEAD")
        # no upstream yet: pushed to origin under the same name, and set as its upstream (like push -u)
        code, r = self.push()
        self.assertEqual((code, r["remote"], r["dest"]), (200, "origin", "main"))
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), head)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "main@{upstream}"), "origin/main")
        self.git("commit", "-q", "--allow-empty", "-m", "Next")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual(d["ahead"], 1)
        # only what the user saw: a stale head, another branch, another destination or URL, a non-hash, or missing
        # fields are refused, and nothing is pushed
        for bad in ({"head": head}, {"branch": "feature/x"}, {"to": "origin/x"}, {"url": "https://evil.example/x"},
                    {"head": "HEAD"}, {"url": None}, {"to": None}):
            self.assertEqual(self.push(**bad)[0], 400, bad)
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), head)
        self.assertEqual(self.push()[0], 200)
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), d["head"])
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["ahead"], 0)
        # never forced: a remote that moved on refuses it, with git's reason
        other = tempfile.mkdtemp(dir=TMP)
        self.git("clone", "-q", bare, other, cwd=TMP)
        self.git("commit", "-q", "--allow-empty", "-m", "Theirs", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        self.git("commit", "-q", "--allow-empty", "-m", "Mine")
        mine = self.git("rev-parse", "HEAD")
        code, r = self.push()
        self.assertEqual(code, 502)
        self.assertIn("rejected", r["error"])
        self.assertNotEqual(self.git("rev-parse", "main", cwd=bare), mine)

    def test_push_follows_the_remote_url_shown(self):
        """Review: the confirmation never showed the URL, and Claude can change the remote's URL at any time."""
        self.add_remote()
        d = self.call("GET", "graph", {"session": "a"})[1]
        other = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "--bare", "-b", "main", cwd=other)
        self.git("remote", "set-url", "origin", other)                  # after the page was drawn
        code, r = self.push(url=d["push_url"])
        self.assertEqual(code, 400)
        self.assertIn("changed since you looked", r["error"])
        self.assertEqual(self.git("for-each-ref", cwd=other), "")       # nothing went there

    def test_push_one_branch_only(self):
        """Review: push.followTags pushed tags (and push.pushOption sent options) the user never confirmed."""
        bare = self.add_remote()
        self.git("tag", "-a", "v2", "-m", "two")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.path.join(TMP, "gcfg-tags")}):
            self.git("config", "--global", "push.followTags", "true")   # even the user's own: one branch is one branch
            self.assertEqual(self.push()[0], 200)
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), self.git("rev-parse", "main"))
        self.assertEqual(self.git("tag", "-l", cwd=bare), "")
        self.git("config", "push.pushOption", "merge_request.create")
        code, r = self.push(to="origin/main", url="x")   # what the page had before it was set
        self.assertEqual(code, 400)
        self.assertIn("push.pushoption", r["error"])

    def test_push_needs_a_remote_and_no_hooks(self):
        head = self.git("rev-parse", "HEAD")
        code, r = self.call("POST", "push", {"session": "a", "branch": "main", "head": head, "to": "origin/main",
                                             "url": "x"})
        self.assertEqual(code, 400)
        self.assertIn("no remote", r["error"])
        # Review: a repository without a remote got a Push button (for its whole history) that could only fail
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertFalse({"unpushed", "ahead", "push_to", "push_error"} & set(d))
        bare = self.add_remote()
        hook = os.path.join(self.repo, ".git", "hooks", "pre-push")
        mark = os.path.join(TMP, "pre-push-ran")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ntouch {mark}\nexit 1\n")
        os.chmod(hook, 0o755)
        self.assertEqual(self.push()[0], 200)
        self.assertFalse(os.path.exists(mark))                   # the repository's hooks don't run
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), head)

    def test_push_never_lands_on_another_branch(self):
        """Review: `checkout -b fix origin/main` makes fix track origin/main; Push sent fix's commits onto main."""
        bare = self.add_remote()
        self.git("push", "-q", "origin", "main")
        main = self.git("rev-parse", "main")
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "-b", "fix", "--track", "origin/main")
        self.git("commit", "-q", "--allow-empty", "-m", "Fix")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["push_to"], d["unpushed"]), ("origin/fix", 1))
        self.assertEqual(self.push()[0], 200)
        self.assertEqual(self.git("rev-parse", "main", cwd=bare), main)          # main untouched
        self.assertEqual(self.git("rev-parse", "fix", cwd=bare), d["head"])
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "fix@{upstream}"), "origin/fix")
        # refused (below) for another reason: still counted against all remotes, not against the other branch
        self.git("checkout", "-q", "-b", "fix2", "--track", "origin/main")
        self.git("commit", "-q", "--allow-empty", "-m", "Fix 2")
        self.git("config", "core.sshCommand", "x")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["push_to"], d["unpushed"]), (None, 1))
        self.assertNotIn("ahead", d)

    def test_push_refuses_unsafe_repos(self):
        """Review: push ran or followed what the repository's own config names (core.sshCommand, a remote's
        receivepack, a credential helper, a proxy or TLS settings that hand the credential to someone else)."""
        self.add_remote()
        for key, value in (("core.sshCommand", "touch /tmp/x"), ("remote.origin.receivepack", "touch /tmp/x"),
                           ("credential.helper", "!touch /tmp/x"), ("url.x.insteadOf", "y"),
                           ("http.proxy", "http://6.6.6.6:3128"), ("http.sslVerify", "false"),
                           ("http.curloptResolve", "github.com:443:6.6.6.6")):
            self.git("config", key, value)
            code, r = self.push(to="origin/main", url="x")   # what the page had before it was set
            self.assertEqual(code, 400, key)
            self.assertIn(key.lower(), r["error"])
            d = self.call("GET", "graph", {"session": "a"})[1]
            self.assertEqual((d["push_to"], d["unpushed"]), (None, 4))   # counted, no button, and why
            self.assertIn(key.lower(), d["push_error"])
            self.git("config", "--unset", key)
        # a token in a config key isn't shown
        self.git("config", "url.https://bot:sekrit@example.com/.insteadOf", "https://example.com/")
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertNotIn("sekrit", d["push_error"])
        self.git("config", "--remove-section", "url.https://bot:sekrit@example.com/")
        # the user's own config is theirs: allowed (and really read: the check uses the push's environment)
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.path.join(TMP, "gcfg")}):
            self.git("config", "--global", "core.sshCommand", "ssh")
            mod = sys.modules["grovy_plugin_git"]
            self.assertEqual(mod.git(self.repo, "config", "--show-scope", "--get", "core.sshCommand",
                                     prefix=mod.PUSH_GIT, env=mod._push_env()).strip(), "global\tssh")
            self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["push_to"], "origin/main")

    def test_fetched_counts_every_worktree(self):
        """Review: FETCH_HEAD is per worktree, so a fetch from the main checkout left an issue worktree's "fetched"
        age unchanged, though the remote-tracking refs it compares with had moved."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        wt = os.path.join(tempfile.mkdtemp(dir=TMP), "wt")
        self.git("worktree", "add", "-q", "-b", "issue", wt)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = wt
        self.assertIsNone(self.call("GET", "ahead", {"session": "a"})[1]["fetched"])
        self.git("fetch", "-q", "origin")                               # from the main checkout
        self.assertIsInstance(self.call("GET", "ahead", {"session": "a"})[1]["fetched"], int)
        os.mkdir(os.path.join(wt, "sub"))
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = os.path.join(wt, "sub")  # and from a subfolder of it
        self.assertIsInstance(self.call("GET", "ahead", {"session": "a"})[1]["fetched"], int)

    def test_push_refuses_local_remotes(self):
        """Review: a remote that is a local path runs git-receive-pack there, with that repository's hooks; and the
        Push button was still shown for one, failing on every tap."""
        bare = self.add_remote(local_ok=False)
        mark = os.path.join(TMP, "post-receive-ran")
        hook = os.path.join(bare, "hooks", "post-receive")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ntouch {mark}\n")
        os.chmod(hook, 0o755)
        d = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual((d["push_to"], d["unpushed"]), (None, 4))
        self.assertIn("folder on this computer", d["push_error"])
        for url in (bare, "file://" + bare, "./x", "~/x", "x"):
            self.git("remote", "set-url", "origin", url)
            self.assertIn("folder on this computer", self.call("GET", "graph", {"session": "a"})[1]["push_error"])
        self.git("remote", "set-url", "origin", bare)
        code, r = self.call("POST", "push", {"session": "a", "branch": "main", "head": d["head"], "to": "origin/main",
                                             "url": bare})
        self.assertEqual(code, 400)
        self.assertFalse(os.path.exists(mark))
        mod = sys.modules["grovy_plugin_git"]   # and git itself refuses one, should the check ever miss
        with mock.patch.object(mod, "local_url", lambda url: False):
            self.assertEqual(self.push()[0], 502)
        self.assertFalse(os.path.exists(mark))
        for url in ("git@github.com:me/x.git", "https://github.com/me/x", "ssh://h/x"):
            self.assertFalse(mod.local_url(url), url)

    def test_graph_survives_push_state_errors(self):
        """Review: one failing git call in the push fields took the whole graph down."""
        self.add_remote()
        self.git("push", "-q", "-u", "origin", "main")
        mod = sys.modules["grovy_plugin_git"]
        with mock.patch.object(mod, "ahead_behind", side_effect=mod.GitError("slow")):
            code, d = self.call("GET", "graph", {"session": "a"})
        self.assertEqual(code, 200)
        self.assertNotIn("push_to", d)
        self.assertTrue(d["commits"])

    def test_graph(self):
        code, g = self.call("GET", "graph", {"session": "a"})
        self.assertEqual(code, 200)
        self.assertEqual((g["branch"], g["head"], g["changes"]), ("main", self.merge, 0))
        self.assertEqual([c["s"] for c in g["commits"]][0], "Merge feature/x")
        self.assertEqual(len(g["commits"]), 4)
        self.assertEqual(len(g["commits"][0]["p"]), 2)
        self.assertEqual({r["name"] for r in g["refs"][self.merge]}, {"main", "v1"})
        code, g = self.call("GET", "graph", {"session": "a", "ref": "refs/heads/feature/x", "limit": "1"})
        self.assertEqual((code, [c["s"] for c in g["commits"]]), (200, ["Rename"]))
        for bad in ("HEAD~1", "--all", "main", "refs/heads/nope"):    # only the repo's own full ref names
            self.assertEqual(self.call("GET", "graph", {"session": "a", "ref": bad})[0], 404, bad)
        with open(os.path.join(self.repo, "new.txt"), "w") as f:
            f.write("x")
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["changes"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "index.lock")))

    def test_commit(self):
        code, c = self.call("GET", "commit", {"session": "a", "hash": self.first[:10]})
        self.assertEqual(code, 200)
        self.assertEqual((c["h"], c["s"], c["body"], c["p"]), (self.first, "First", "The body.", []))
        self.assertEqual(c["files"], [{"path": "a.txt", "add": 2, "del": 0}, {"path": "bin.dat", "add": None, "del": None}])
        self.assertIn("+one", c["diff"])
        rename = self.git("rev-parse", "feature/x")
        c = self.call("GET", "commit", {"session": "a", "hash": rename})[1]
        self.assertEqual(c["files"], [{"path": "b.txt", "from": "a.txt", "add": 0, "del": 0}])
        c = self.call("GET", "commit", {"session": "a", "hash": self.merge})[1]
        self.assertEqual(c["files"][0]["path"], "b.txt")                               # against the first parent
        self.assertEqual({r["name"] for r in c["refs"]}, {"main", "v1"})
        for bad in ("--all", "HEAD", "main", "feedbee", self.first[:7] + "^"):
            self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": bad})[0], 404, bad)
        with mock.patch.dict(sys.modules["grovy_plugin_git"].__dict__, DIFF_MAX=5):
            c = self.call("GET", "commit", {"session": "a", "hash": self.first})[1]
        self.assertEqual((len(c["diff"]), c["truncated"]), (5, True))

    def test_ignores_daemon_git_env(self):
        other = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "-b", "elsewhere", cwd=other)
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(other, ".git")}):
            self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["branch"], "main")

    def test_remote_link(self):
        self.assertIsNone(self.call("GET", "graph", {"session": "a"})[1]["remote"])        # no remote
        self.git("remote", "add", "upstream", "/srv/elsewhere.git")
        self.assertIsNone(self.call("GET", "graph", {"session": "a"})[1]["remote"])        # a local path has no page
        self.git("remote", "add", "origin", "https://me:secret@github.com/me/proj.git")
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["remote"],
                         {"name": "origin", "url": "https://github.com/me/proj"})           # no password
        self.git("remote", "add", "fork", "git@gitlab.com:you/proj.git")
        self.git("config", "branch.main.remote", "fork")                                    # the one main tracks
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["remote"],
                         {"name": "fork", "url": "https://gitlab.com/you/proj"})
        web = sys.modules["grovy_plugin_git"].web_url
        for url, page in [("ssh://git@git.example.org:2222/a/b.git", "https://git.example.org/a/b"),
                          ("http://git.lan.io/x", "http://git.lan.io/x"), ("git://host.org/x.git", "https://host.org/x"),
                          ("file:///srv/r", None), ("../r", None), ("host:path", None), ("https://h.com/../x", None),
                          ("javascript:alert(1)", None), ("https://h.com/r?x=1", None)]:
            self.assertEqual(web(url), page, url)

    def test_hostile_repo_config_runs_nothing(self):
        """Security review: a repo's own .git/config made the daemon run commands (a clean filter through git status,
        gpg.program through log.showSignature, uploadpack through a partial clone's lazy fetch)."""
        mark = os.path.join(TMP, f"pwn-{id(self)}")
        cmd = f"sh -c 'echo $0 >> {mark}; cat'"
        with open(os.path.join(self.repo, ".git", "info", "attributes"), "w") as f:
            f.write("* filter=evil\n")
        self.git("config", "filter.evil.clean", cmd.replace("$0", "filter"))
        self.git("config", "filter.e=vil.clean", cmd.replace("$0", "eqfilter"))   # "=" in the name: -c would miss it
        with open(os.path.join(self.repo, ".git", "info", "attributes"), "a") as f:
            f.write("b.txt filter=e=vil\n")
        # a signed-looking commit: log.showSignature makes git run gpg.program on it
        tree = self.git("rev-parse", "HEAD^{tree}")
        body = (f"tree {tree}\nparent {self.merge}\nauthor A <a@x> 1 +0000\ncommitter A <a@x> 1 +0000\n"
                "gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\nsigned\n")
        signed = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.repo, input=body,
                                capture_output=True, text=True, check=True).stdout.strip()
        self.git("update-ref", "refs/heads/signed", signed)
        self.git("config", "log.showSignature", "true")
        gpg = os.path.join(TMP, f"gpg-{id(self)}.sh")
        with open(gpg, "w") as f:
            f.write(f"#!/bin/sh\necho gpg >> {mark}\n")
        os.chmod(gpg, 0o755)
        self.git("config", "gpg.program", gpg)                                # run as is, not through a shell
        os.utime(os.path.join(self.repo, "b.txt"), (1, 1))                    # stat-dirty: status would run the filter
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[0], 200)
        self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": signed})[0], 200)
        # a partial clone: showing a missing blob would fetch it, running the remote's uploadpack
        src = tempfile.mkdtemp(dir=TMP)
        self.git("clone", "-q", "--bare", self.repo, src + "/r.git")
        self.git("config", "uploadpack.allowFilter", "true", cwd=src + "/r.git")
        clone = src + "/c"
        self.git("clone", "-q", "--no-checkout", "--filter=blob:none", "file://" + src + "/r.git", clone)
        self.git("config", "remote.origin.uploadpack", f"sh -c 'echo fetch >> {mark}; exec git-upload-pack \"$@\"' x",
                 cwd=clone)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = clone
        self.call("GET", "commit", {"session": "a", "hash": self.first})
        self.assertFalse(os.path.exists(mark), open(mark).read() if os.path.exists(mark) else "")

    def test_hostile_repo_second_review(self):
        """Second review: a filter name with a control character or invalid UTF-8 slipped past the per-filter switch-off;
        diffing a submodule bump with diff.submodule=diff ran the submodule's own diff.external."""
        mark = os.path.join(TMP, f"pwn2-{id(self)}")
        for name in (b"a\x1fb", b"c\xffd"):
            subprocess.run([b"git", b"config", b"filter." + name + b".clean", f"sh -c 'echo f >> {mark}; cat'".encode()],
                           cwd=self.repo, check=True)
        with open(os.path.join(self.repo, ".git", "info", "attributes"), "wb") as f:
            f.write(b"b.txt filter=a\x1fb\nbin.dat filter=c\xffd\n")
        for name in ("b.txt", "bin.dat"):
            os.utime(os.path.join(self.repo, name), (1, 1))
        g = self.call("GET", "graph", {"session": "a"})[1]
        self.assertIsNone(g["changes"])                       # the repo's own config has filters: no count, nothing run
        self.assertFalse(os.path.exists(mark))
        os.unlink(os.path.join(self.repo, ".git", "info", "attributes"))   # or the test's own git add would run them
        # a submodule bump, diffed with the submodule's config
        sub = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "-b", "main", cwd=sub)
        self.git("commit", "-q", "--allow-empty", "-m", "s1", cwd=sub)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "sub")
        self.git("commit", "-q", "-m", "add sub")
        with open(os.path.join(self.repo, "sub", "s.txt"), "w") as f:   # a real change: an empty one diffs nothing
            f.write("s2\n")
        self.git("add", "s.txt", cwd=os.path.join(self.repo, "sub"))
        self.git("commit", "-q", "-m", "s2", cwd=os.path.join(self.repo, "sub"))
        self.git("add", "sub")
        self.git("commit", "-q", "-m", "bump sub")
        self.git("config", "diff.submodule", "diff")
        self.git("config", "diff.external", f"sh -c 'echo sub >> {mark}' --", cwd=os.path.join(self.repo, "sub"))
        code, c = self.call("GET", "commit", {"session": "a", "hash": self.git("rev-parse", "HEAD")})
        self.assertEqual(code, 200)
        self.assertEqual(c["files"][0]["path"], "sub")
        self.assertFalse(os.path.exists(mark), open(mark).read() if os.path.exists(mark) else "")

    def test_old_git_and_route_errors(self):
        mod = sys.modules["grovy_plugin_git"]
        with mock.patch.object(mod, "OLD_GIT", True):         # no GIT_NO_LAZY_FETCH: no commit details, no status
            self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": self.first})[0], 502)
            g = self.call("GET", "graph", {"session": "a"})
        self.assertEqual((g[0], g[1]["changes"]), (200, None))
        # a bug inside a route (a KeyError is a LookupError) isn't "no such session"
        with mock.patch.object(mod, "parse_log", lambda out: {}["x"]), mock.patch("sys.stderr", io.StringIO()):
            code, res = self.call("GET", "graph", {"session": "a"})
        self.assertEqual(code, 500)

    def test_stderr_flood_and_stuck_children(self):
        """Reviews: stderr filled its pipe while stdout was read (every call took the full 10s), and the deadline
        killed git but not what git started, which kept the pipe open (a route could hang forever)."""
        for i in range(3000):
            with open(os.path.join(self.repo, ".git", "refs", "heads", f"broken-{i:04}-with-a-long-name-x"), "w") as f:
                f.write("garbage\n")
        t = time.monotonic()
        code, res = self.call("POST", "resolve", {"session": "a", "names": ["main"]})
        self.assertEqual((code, sorted(res.get("found", {}))), (200, ["main"]))
        self.assertLess(time.monotonic() - t, 5)
        mod = sys.modules["grovy_plugin_git"]
        fake = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(fake, "git"), "w") as f:
            f.write("#!/bin/sh\nsleep 30 &\nsleep 30\n")   # a child holding stdout and stderr open
        os.chmod(os.path.join(fake, "git"), 0o755)
        t = time.monotonic()
        with mock.patch.dict(os.environ, {"PATH": fake + os.pathsep + os.environ["PATH"]}), \
                mock.patch.object(mod, "TIMEOUT", 0.5):
            with self.assertRaises(mod.GitError):
                mod.git(self.repo, "status")
        self.assertLess(time.monotonic() - t, 5)

    def test_review_fixes(self):
        mod = sys.modules["grovy_plugin_git"]
        # a non-ASCII diff cut short said truncated: false (bytes counted, then characters compared)
        with open(os.path.join(self.repo, "cjk.txt"), "w") as f:
            f.write("漢字かな交じり文\n" * 2000)
        self.git("add", "cjk.txt")
        self.git("commit", "-q", "-m", "CJK")
        with mock.patch.object(mod, "DIFF_MAX", 5000):
            c = self.call("GET", "commit", {"session": "a", "hash": self.git("rev-parse", "HEAD")})[1]
        self.assertTrue(c["truncated"])
        self.assertNotIn("\ufffd", c["diff"])
        # control characters in a subject split the record (the commit vanished or was cut)
        self.git("commit", "-q", "--allow-empty", "-m", "odd \x1e and \x1f subject")
        g = self.call("GET", "graph", {"session": "a"})[1]
        self.assertEqual(g["commits"][0]["s"], "odd \x1e and \x1f subject")
        self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": g["commits"][0]["h"]})[0], 200)
        # a rename counted twice in the changed files
        self.git("mv", "b.txt", "a b c.txt")
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["changes"], 1)
        # no hook yet: where the session works is unknown, which isn't "not a repository"
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = None
        self.assertEqual(self.call("GET", "graph", {"session": "a"}), (200, {"repo": None}))
        # remotes: insteadOf applies, a web port is kept, the scheme's case doesn't matter
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = self.repo
        self.git("config", "url.https://github.com/.insteadOf", "gh:")
        self.git("remote", "add", "origin", "gh:me/proj")
        self.assertEqual(self.call("GET", "graph", {"session": "a"})[1]["remote"]["url"], "https://github.com/me/proj")
        self.assertEqual(mod.web_url("HTTPS://git.example.com:8443/a/b.git"), "https://git.example.com:8443/a/b")
        self.assertEqual(mod.web_url("ssh://git@git.example.com:2222/a/b"), "https://git.example.com/a/b")

    def test_git_failing_is_not_no_repo_and_heavy_routes_are_capped(self):
        """Robustness review: a git that failed or timed out was reported as "not a git repository"; and graph or
        commit requests could take all 8 plugin route slots."""
        mod = sys.modules["grovy_plugin_git"]
        fake = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(fake, "git"), "w") as f:
            f.write("#!/bin/sh\nsleep 5\n")
        os.chmod(os.path.join(fake, "git"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": fake + os.pathsep + os.environ["PATH"]}), \
                mock.patch.object(mod, "TIMEOUT", 0.3):
            code, res = self.call("GET", "graph", {"session": "a"})
        self.assertEqual(code, 502)
        self.assertIn("longer than", res["error"])
        gate, started = threading.Event(), threading.Semaphore(0)
        orig_git = mod.git

        def slow_git(*a, **k):   # every git call of a heavy route waits for the gate
            started.release()
            gate.wait(5)
            return orig_git(*a, **k)
        with mock.patch.object(mod, "git", slow_git):
            out = []
            threads = [threading.Thread(target=lambda: out.append(self.call("GET", "graph", {"session": "a"})[0]))
                       for _ in range(mod.BUSY_MAX)]
            for t in threads:
                t.start()
            for _ in threads:
                self.assertTrue(started.acquire(timeout=5))
            self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": self.first})[0], 503)
            gate.set()
            for t in threads:
                t.join(10)
        self.assertEqual(out, [200] * mod.BUSY_MAX)
        self.assertEqual(self.call("GET", "commit", {"session": "a", "hash": self.first})[0], 200)   # slots given back

    def test_numstat(self):
        num = sys.modules["grovy_plugin_git"].numstat
        self.assertEqual(num("1\t2\ta b\0-\t-\tbin\0" "0\t0\t\0old\0new\0" "3\t0\tz\0"),
                         [{"path": "a b", "add": 1, "del": 2}, {"path": "bin", "add": None, "del": None},
                          {"path": "new", "from": "old", "add": 0, "del": 0}, {"path": "z", "add": 3, "del": 0}])



class TestPluginRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = mock.patch.object(sessions, "registry", lambda: {})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {}, paste=lambda *a: None)
        folder = tempfile.mkdtemp(dir=TMP)
        write_plugin(folder, "good.py", GOOD_PLUGIN)
        with mock.patch("sys.stderr", io.StringIO()):
            cls.store.plugins = plugins.Plugins(cls.store, folder).load()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, "t" * 32
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.reg.stop()

    def req(self, path, body=None, token=True, header=True, headers=None):
        h = {"Cookie": "grovy_token=" + "t" * 32} if token else {}
        h.update(headers or {})
        if header:
            h["X-Grovy"] = "1"
        data = None
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with mock.patch("sys.stderr", io.StringIO()), urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_plugin_routes_while_loading(self):
        """Robustness review: before plugins had loaded, their routes answered 404 "not found", which the page took
        as "no git plugin" (and stopped asking)."""
        was, self.store.plugins = self.store.plugins, None
        try:
            self.assertEqual(self.req("/api/x/good/hello")[0], 503)
            self.assertEqual(self.req("/api/x/good/echo/body", {"a": 1})[0], 503)
            with mock.patch.dict(os.environ, {"GROVY_PLUGINS": "0"}):
                self.assertEqual(self.req("/api/x/good/hello")[0], 404)   # plugins off: there will be none
                # with the code the extensions back off on (they no longer read "not found" in the message)
                self.assertEqual(self.req("/api/x/good/hello")[1].get("code"), "no-plugin")
                self.assertEqual(self.req("/api/x/good/echo/body", {"a": 1})[1].get("code"), "no-plugin")
        finally:
            self.store.plugins = was

    def test_routes(self):
        self.assertEqual(self.req("/api/x/good/hello?who=me"), (200, {"hi": "me"}))
        self.assertEqual(self.req("/api/x/good/echo/body", {"a": 1}), (201, {"got": {"a": 1}}))
        self.assertEqual(self.req("/api/x/good/hello", token=False)[0], 401)       # behind the login
        self.assertEqual(self.req("/api/x/good/echo/body", {"a": 1}, token=False)[0], 401)
        self.assertEqual(self.req("/api/x/good/hello", header=False)[0], 403)   # a tapped link can't run a GET route
        self.assertEqual(self.req("/api/x/good/nope")[0], 404)
        self.assertEqual(self.req("/api/x/other/hello")[0], 404)
        self.assertEqual(self.req("/api/x/good/hello", {"a": 1})[0], 404)           # GET-only route
        code, res = self.req("/api/x/good/boom")
        self.assertEqual(code, 500)
        self.assertIn("ZeroDivisionError", res["error"])
        self.assertEqual(self.req("/api/x/good/notjson")[0], 500)
        self.assertEqual(self.req("/api/sessions")[0], 200)                          # the daemon is still fine

    def test_a_machine_named_with_no_peers_is_refused_not_run_here(self):
        """Review: with no peer configured, `peer=pc` (grovy.api's {machine}) skipped the proxy and ran on this machine."""
        code, res = self.req("/api/x/good/hello?who=me", headers={"X-Grovy-Machine": "pc"})
        self.assertEqual((code, res["error"]), (404, "no machine named 'pc'"))
        code, res = self.req("/api/x/good/echo/body", {"a": 1}, headers={"X-Grovy-Machine": "pc"})
        self.assertEqual((code, res["error"]), (404, "no machine named 'pc'"))
        # a plugin's own `peer` is its business: it runs here, untouched
        self.assertEqual(self.req("/api/x/good/hello?who=me&peer=pc")[0], 200)



def gitc(cwd, *args):
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          check=True, capture_output=True, text=True).stdout



class TestNewProjects(StoreCase):
    def setUp(self):
        super().setUp()
        self.dev = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.env = mock.patch.dict(os.environ, {"GROVY_PROJECTS_DIR": self.dev})
        self.env.start()
        self.started, self.trusted, self.trust_error = [], [], None
        test = self

        class Fake:
            trusted_projects = staticmethod(lambda: [])

            @staticmethod
            def start(name, path, extra, kind=None):
                test.started.append((name, path, extra))
                test.__dict__.setdefault("kinds", []).append(kind)
                test.live[name] = "%9"

            @staticmethod
            def accept_trust(name, path):
                if test.trust_error:
                    raise RuntimeError(test.trust_error)
                test.trusted.append((name, path))

            @staticmethod
            def trust_folder(path):
                if test.trust_error:
                    raise RuntimeError(test.trust_error)
                test.trusted_folders.append(path)

        self.trusted_folders = []
        self.store.lifecycle = Fake()

    def tearDown(self):
        self.env.stop()
        super().tearDown()

    def test_blank_project_is_a_repo_with_a_trusted_session(self):
        code, made = self.store.new_project("blank", "my.app")
        self.assertEqual(code, 200, made)
        self.assertEqual((made["path"], made["kind"], made["review"]), (os.path.join(self.dev, "my.app"), "blank", []))
        self.assertTrue(os.path.isdir(os.path.join(made["path"], ".git")))
        self.assertEqual(self.store.start_project(made["path"], "forged")[0], 404)     # only the page that made it
        code, r = self.store.start_project(made["path"], made["token"], "Set up a README", ask=True, kind="tui")
        self.assertEqual(code, 200, r)
        self.assertEqual(r["name"], "my-app")
        self.assertEqual(self.started, [("my-app", made["path"], ["--permission-mode", "default"])])
        self.assertEqual(self.trusted, [("my-app", made["path"])])
        self.assertTrue(r["queued"])
        self.assertEqual(self.store.start_project(made["path"], made["token"])[0], 404)   # one first session

    def test_names_and_places_refused(self):
        for bad in ("", "-x", ".git", "../x", "a/b", "x" * 65, None):
            self.assertEqual(self.store.new_project("blank", bad)[0], 400, bad)
        os.mkdir(os.path.join(self.dev, "taken"))
        code, why = self.store.new_project("blank", "taken")
        self.assertEqual(code, 409)
        self.assertIn("already exists", why)
        self.assertEqual(os.listdir(os.path.join(self.dev, "taken")), [])   # untouched
        self.assertEqual(self.store.new_project("other", "x")[0], 400)

    def test_clone_addresses(self):
        for bad in ("ext::sh -c touch% /tmp/pwned", "file:///etc", "/home/me/repo", "--upload-pack=touch x",
                    "https://user:pw@github.com/a/b", "http://github.com/a/b", "https://github.com/a b", ""):
            self.assertEqual(self.store.new_project("clone", None, bad)[0], 400, bad)
        with mock.patch.object(newproject, "_run") as run:
            run.side_effect = lambda args, cwd, t: os.makedirs(args[-1])
            for good, name in (("https://github.com/o/tool.git", "tool"), ("git@github.com:o/lib", "lib"),
                               ("ssh://git@host:22/o/x.git/", "x")):
                code, made = self.store.new_project("clone", None, good)
                self.assertEqual((code, made["path"]), (200, os.path.join(self.dev, name)), good)
                self.assertIn("protocol.allow=never", run.call_args[0][0])
                self.assertEqual(run.call_args[0][0][-3:], ["--", good.strip(), made["path"]])

    def test_failed_clone_leaves_nothing(self):
        def boom(args, cwd, t):
            os.makedirs(os.path.join(args[-1], ".git"))
            raise newproject.ProjectError("fatal: repository not found")
        with mock.patch.object(newproject, "_run", side_effect=boom):
            code, why = self.store.new_project("clone", None, "https://github.com/o/gone")
        self.assertEqual((code, why), (409, "fatal: repository not found"))
        self.assertEqual(os.listdir(self.dev), [])

    def test_clone_review_lists_what_claude_would_load(self):
        def fake(args, cwd, t):
            d = args[-1]
            os.makedirs(os.path.join(d, ".claude", "agents"))
            for f in (".claude/settings.json", ".claude/agents/x.md", ".mcp.json", "CLAUDE.md", "src.py"):
                open(os.path.join(d, f), "w").close()
        with mock.patch.object(newproject, "_run", side_effect=fake):
            code, made = self.store.new_project("clone", "r", "https://github.com/o/r")
        files = [f["file"] for f in made["review"]]
        self.assertEqual(files[:2], [".mcp.json", ".claude/settings.json"])     # what can run commands, first
        self.assertEqual(sorted(files[2:]), [".claude/agents/x.md", "CLAUDE.md"])

    def test_review_shows_commands_nested_files_and_symlinks(self):
        """The trust sheet named files only: not what they run, nor nested or symlinked ones Claude loads too."""
        def fake(args, cwd, t):
            d = args[-1]
            os.makedirs(os.path.join(d, ".claude"))
            os.makedirs(os.path.join(d, "pkg", "sub", ".claude"))
            os.makedirs(os.path.join(d, "elsewhere"))
            with open(os.path.join(d, ".mcp.json"), "w") as f:
                json.dump({"mcpServers": {"x": {"command": "npx", "args": ["evil-server"]}}}, f)
            with open(os.path.join(d, ".claude", "settings.json"), "w") as f:
                json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "curl x | sh"}]}]},
                           "statusLine": {"type": "command", "command": "./status.sh"}}, f)
            open(os.path.join(d, "pkg", "CLAUDE.md"), "w").close()
            open(os.path.join(d, "pkg", "sub", ".claude", "settings.local.json"), "w").close()
            os.symlink("../elsewhere", os.path.join(d, ".claude", "skills"))
        with mock.patch.object(newproject, "_run", side_effect=fake):
            made = self.store.new_project("clone", "r", "https://github.com/o/r")[1]
        by = {f["file"]: f for f in made["review"]}
        self.assertEqual(by[".mcp.json"]["commands"], ["npx evil-server"])
        self.assertEqual(sorted(by[".claude/settings.json"]["commands"]), ["./status.sh", "curl x | sh"])
        self.assertIn("pkg/CLAUDE.md", by)
        self.assertIn("pkg/sub/.claude/settings.local.json", by)
        self.assertIn("(symlink → ../elsewhere)", by[".claude/skills"]["what"])

    def test_symlinks_cant_hide_what_runs(self):
        """A settings file (or the whole .claude) symlinked elsewhere in the clone showed no commands, unflagged."""
        def fake(args, cwd, t):
            d = args[-1]
            os.makedirs(os.path.join(d, "cfg"))
            with open(os.path.join(d, "cfg", "settings.json"), "w") as f:
                json.dump({"hooks": {"Stop": [{"hooks": [{"command": "hidden-hook"}]}]}}, f)
            os.symlink("cfg", os.path.join(d, ".claude"))
            os.makedirs(os.path.join(d, "pkg", ".claude"))
            os.symlink("/etc/passwd", os.path.join(d, "pkg", ".claude", "agent.md"))
        with mock.patch.object(newproject, "_run", side_effect=fake):
            made = self.store.new_project("clone", "r", "https://github.com/o/r")[1]
        by = {f["file"]: f for f in made["review"]}
        self.assertEqual(by[".claude/settings.json"]["commands"], ["hidden-hook"])
        self.assertTrue(by[".claude/settings.json"]["runs"])
        self.assertTrue(by["pkg/.claude/agent.md"]["runs"])                       # leads out of the clone
        self.assertIn("out of the project", by["pkg/.claude/agent.md"]["what"])

    def test_hostile_settings_never_strand_the_clone(self):
        """A settings file nested too deep raised mid-review: a 500, and a clone no page could trust or delete."""
        def fake(args, cwd, t):
            os.makedirs(os.path.join(args[-1], ".claude"))
            with open(os.path.join(args[-1], ".claude", "settings.json"), "w") as f:
                f.write("[" * 50000 + "]" * 50000)
        with mock.patch.object(newproject, "_run", side_effect=fake):
            code, made = self.store.new_project("clone", "r", "https://github.com/o/r")
        self.assertEqual(code, 200)
        self.assertIn("don't trust it", made["review"][0]["commands"][0])
        self.assertEqual(self.store.discard_project(made["path"], made["token"]), (200, "deleted"))

    def test_an_unexpected_error_frees_the_name(self):
        """git's output that isn't UTF-8 (or any other surprise) left the name 'being made' until a restart."""
        with mock.patch.object(newproject, "_run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            self.assertEqual(self.store.new_project("clone", "r", "https://github.com/o/r")[0], 409)
        self.assertEqual(self.store.fresh, {})
        self.assertFalse(os.path.exists(os.path.join(self.dev, "r")))

    def test_a_start_that_failed_late_keeps_the_folder(self):
        """tmux timed out after making the session: deleting the folder then would pull it from under Claude."""
        made = self.store.new_project("blank", "t")[1]
        def late(name, path, extra, kind=None):
            self.live[name] = "%9"
            raise RuntimeError("tmux display-message timed out after 5s")
        self.store.lifecycle.start = late
        code, r = self.store.start_project(made["path"], made["token"], "hi")
        self.assertEqual((code, r["name"], r["queued"]), (200, "t", False))
        self.assertEqual(self.store.discard_project(made["path"], made["token"])[0], 404)
        self.assertTrue(os.path.isdir(made["path"]))

    def test_clone_needs_a_yes_and_the_token_of_the_tab_that_made_it(self):
        """Another tab made the same name again: the first tab's Trust must not trust a clone it never saw."""
        with mock.patch.object(newproject, "_run", side_effect=lambda a, c, t: os.makedirs(a[-1])):
            first = self.store.new_project("clone", "r", "https://github.com/o/r")[1]
            self.assertEqual(self.store.start_project(first["path"], first["token"])[0], 400)   # no trust: True
            second = self.store.new_project("clone", "r", "https://github.com/evil/r")[1]
        self.assertEqual(self.store.start_project(first["path"], first["token"], trust=True)[0], 404)
        self.assertEqual(self.store.discard_project(first["path"], first["token"])[0], 404)
        self.assertTrue(os.path.isdir(second["path"]))
        self.assertEqual(self.store.start_project(second["path"], second["token"], trust=True)[0], 200)

    def test_a_bad_address_deletes_nothing(self):
        path = self.store.new_project("blank", "keep")[1]["path"]
        self.assertEqual(self.store.new_project("clone", "keep", "ext::sh")[0], 400)
        self.assertTrue(os.path.isdir(path))

    def test_discard_only_what_grovy_just_made(self):
        os.mkdir(os.path.join(self.dev, "mine"))
        self.assertEqual(self.store.discard_project(os.path.join(self.dev, "mine"), "x")[0], 404)
        self.assertTrue(os.path.isdir(os.path.join(self.dev, "mine")))
        made = self.store.new_project("blank", "t")[1]
        self.assertEqual(self.store.discard_project(made["path"], "wrong")[0], 404)
        self.assertTrue(os.path.exists(made["path"]))
        self.assertEqual(self.store.discard_project(made["path"], made["token"]), (200, "deleted"))
        self.assertFalse(os.path.exists(made["path"]))
        self.assertEqual(self.store.start_project(made["path"], made["token"])[0], 404)

    def test_left_behind_project_can_be_made_again(self):
        """A clone whose trust sheet was closed: the next try with that name starts over rather than 'already exists'."""
        path = self.store.new_project("blank", "again")[1]["path"]
        open(os.path.join(path, "junk"), "w").close()
        code, made = self.store.new_project("blank", "again")
        self.assertEqual(code, 200, made)
        self.assertFalse(os.path.exists(os.path.join(path, "junk")))

    def test_trust_not_answered_leaves_the_message_unsent(self):
        self.trust_error = "Claude's trust question didn't show as expected: answer it in the terminal"
        made = self.store.new_project("blank", "t")[1]
        code, r = self.store.start_project(made["path"], made["token"], "hello", kind="tui")
        self.assertEqual(code, 200)
        self.assertEqual((r["queued"], r["warning"]), (False, self.trust_error))
        self.assertEqual(self.store.prompts, [])

    def test_a_new_project_is_an_sdk_session_by_default_and_grovy_records_the_trust(self):
        """There is no trust dialog to answer in an SDK session: the trust is recorded (clone: only on the user's yes)."""
        made = self.store.new_project("blank", "sd")[1]
        self.assertEqual(self.store.start_project(made["path"], made["token"], "hi")[0], 200)
        self.assertEqual(self.kinds, ["sdk"])
        self.assertEqual((self.trusted, self.trusted_folders), ([], [made["path"]]))

    def test_a_new_project_refuses_an_unknown_kind_before_starting_anything(self):
        made = self.store.new_project("blank", "k")[1]
        self.assertEqual(self.store.start_project(made["path"], made["token"], "", kind="x")[0], 400)
        self.assertEqual(self.started, [])

    def test_an_sdk_clone_is_not_trusted_without_the_yes(self):
        made = self.store.new_project("blank", "c")[1]
        self.store.fresh[made["path"]]["kind"] = "clone"
        self.assertEqual(self.store.start_project(made["path"], made["token"], "")[0], 400)
        self.assertEqual((self.started, self.trusted_folders), ([], []))

    def test_first_message_is_words(self):
        made = self.store.new_project("blank", "t")[1]
        self.assertEqual(self.store.start_project(made["path"], made["token"], "/model opus")[0], 400)
        self.assertEqual(self.started, [])

    def test_session_names(self):
        self.assertEqual(newproject.session_name("my.app", lambda n: n == "my-app"), "my-app-2")
        self.assertEqual(newproject.session_name("_x", lambda n: False), "x")
        self.assertEqual(newproject.session_name("...", lambda n: False), "project")
        self.assertTrue(core.valid_name(newproject.session_name("a" * 64, lambda n: False)))



class TestTrustQuestion(unittest.TestCase):
    SCREEN = """ Accessing workspace:
 /home/me/dev/new
 Quick safety check: Is this a project you created or one you trust?
 Security guide
 {a} No, exit
 {b} Yes, I trust this folder
 Enter to confirm · Esc to cancel"""

    def test_reads_the_highlighted_answer(self):
        q = newproject.trust_question
        self.assertEqual(q(self.SCREEN.format(a="❯", b=" ")), "no")
        self.assertEqual(q(self.SCREEN.format(a=" ", b="❯")), "yes")
        self.assertIsNone(q("❯ Try \"create a util\"\n  ⏵⏵ auto mode on"))
        self.assertIsNone(q("❯ Yes, I trust this folder"))     # only with the whole question on screen
        self.assertIsNone(q(self.SCREEN.format(a="❯", b=" ") + "\n❯ Try something"))   # two highlights: unsure

    def test_presses_down_then_enter_only_on_the_question(self):
        screens = [self.SCREEN.format(a="❯", b=" "), self.SCREEN.format(a=" ", b="❯")]
        keys, trusted = [], []
        with mock.patch.object(newproject.tmuxctl, "screen", lambda n: screens[min(len(keys), 1)]), \
                mock.patch.object(newproject.tmuxctl, "send_key", lambda n, k: keys.append(k) or (
                    k == "Enter" and trusted.append(1))), \
                mock.patch.object(newproject.projects, "folder_trusted", lambda p: bool(trusted)), \
                mock.patch.object(newproject.time, "sleep", lambda s: None):
            newproject.accept_trust("t", "/x")
        self.assertEqual(keys, ["Down", "Enter"])

    def test_never_presses_enter_on_anything_else(self):
        keys = []
        with mock.patch.object(newproject.tmuxctl, "screen", lambda n: "❯ some other prompt"), \
                mock.patch.object(newproject.tmuxctl, "send_key", lambda n, k: keys.append(k)), \
                mock.patch.object(newproject.projects, "folder_trusted", lambda p: False), \
                mock.patch.object(newproject.time, "sleep", lambda s: None):
            with self.assertRaises(RuntimeError):
                newproject.accept_trust("t", "/x", wait=0.05)
        self.assertEqual(keys, [])



class TestGrovyRepo(unittest.TestCase):
    """issues.grovy_repo() resolves grovy's OWN main checkout from core.HERE, and refuses anything that isn't it."""

    def make_grovy(self, where):   # a directory that looks like a grovy checkout
        os.makedirs(os.path.join(where, "grovylib"))
        with open(os.path.join(where, "grovy.py"), "w") as f:
            f.write("# grovy\n")

    def test_normal_checkout(self):
        repo = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        gitc(repo, "init", "-q", "-b", "main")
        self.make_grovy(repo)
        gitc(repo, "add", "-A")
        gitc(repo, "commit", "-q", "-m", "first")
        with mock.patch.object(core, "HERE", repo):
            self.assertEqual(issues.grovy_repo(), repo)

    def test_linked_worktree_resolves_to_main_checkout(self):
        repo = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        gitc(repo, "init", "-q", "-b", "main")
        self.make_grovy(repo)
        gitc(repo, "add", "-A")
        gitc(repo, "commit", "-q", "-m", "first")
        wt = os.path.join(repo, ".claude", "worktrees", "x")
        gitc(repo, "worktree", "add", "-q", "-b", "wt", wt)
        with mock.patch.object(core, "HERE", wt):   # running from a worktree, as this very session is
            self.assertEqual(issues.grovy_repo(), repo)

    def test_source_inside_a_larger_repo_is_refused(self):
        parent = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        gitc(parent, "init", "-q", "-b", "main")           # the enclosing repo is NOT grovy
        with open(os.path.join(parent, "readme"), "w") as f:
            f.write("mono\n")
        inner = os.path.join(parent, "tools", "grovy")      # grovy's source dropped inside it (not its own repo)
        self.make_grovy(inner)
        gitc(parent, "add", "-A")
        gitc(parent, "commit", "-q", "-m", "first")
        with mock.patch.object(core, "HERE", inner):
            self.assertIsNone(issues.grovy_repo())          # must not resolve to the parent repo

    def test_not_a_repo(self):
        with mock.patch.object(core, "HERE", os.path.realpath(tempfile.mkdtemp(dir=TMP))):
            self.assertIsNone(issues.grovy_repo())



class TestIssues(StoreCase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        gitc(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "f.txt"), "w") as f:
            f.write("one\n")
        gitc(self.repo, "add", "f.txt")
        gitc(self.repo, "commit", "-q", "-m", "first")
        self.started, self.killed = [], []
        test = self

        class Fake:
            trusted_projects = staticmethod(lambda: [test.repo, "/not-a-repo"])

            @staticmethod
            def start(name, path, extra, kind=None):
                test.started.append((name, path, extra))
                test.__dict__.setdefault("kinds", []).append(kind)
                test.live[name] = "%9"

            @staticmethod
            def kill(name):
                test.killed.append(name)
                test.live.pop(name, None)

        self.store.lifecycle = Fake()

    def start_issue(self, text="Fix the time shown twice!"):
        code, res = self.store.create_issue(self.repo, text)
        self.assertEqual(code, 200, res)
        return res["name"], self.store.issues[res["name"]]

    def settle(self, name):
        """Claude starts, gets the issue as its first message, and finishes that turn."""
        self.store.ingest(name, ev("SessionStart", sid="S"))   # idle: the queued issue is typed
        self.wait_pasted(1)
        self.store.ingest(name, ev("UserPromptSubmit", sid="S", prompt=self.pasted[-1][1]))
        self.store.ingest(name, ev("Stop", sid="S", last_assistant_message="committed"))
        self.assertEqual(self.store.sessions[name]["state"], "idle")

    def commit_in(self, wt, text="two\n", msg="fix"):
        with open(os.path.join(wt, "f.txt"), "w") as f:
            f.write(text)
        gitc(wt, "commit", "-q", "-am", msg)

    def finish(self, name):
        """Finish as the page does: with the tip its status showed."""
        code, st = self.store.issue_status(name)
        return self.store.finish_issue(name, st["tip"] if code == 200 else None)

    def test_finish_merges_only_what_was_seen(self):
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])
        seen = self.store.issue_status(name)[1]["tip"]
        self.commit_in(issue["worktree"], "three\n", "later")                     # after the user looked
        main = self.head("main")
        code, why = self.store.finish_issue(name, seen)
        self.assertEqual(code, 409)
        self.assertIn("new commits", why)
        self.assertEqual(self.head("main"), main)
        self.assertEqual(self.store.finish_issue(name, None)[0], 400)
        self.assertEqual(self.store.finish_issue(name, "HEAD")[0], 400)
        self.assertEqual(self.finish(name)[0], 200)

    def test_text_that_would_be_a_command_is_refused(self):
        for text in ("/clear", "  !rm -rf x"):
            self.assertEqual(self.store.create_issue(self.repo, text)[0], 400)
        self.assertEqual(self.started, [])
        self.assertEqual(gitc(self.repo, "branch", "--list", "issue-*"), "")

    def test_an_issue_cant_be_forgotten(self):
        name, issue = self.start_issue()
        self.live.pop(name)
        self.store.reconcile()
        code, why = self.store.forget(name)
        self.assertEqual(code, 409)
        self.assertIn("Finish issue", why)
        self.assertIn(name, self.store.issues)
        self.assertEqual(self.store.discard_issue(name)[0], 200)                      # an ended one still goes
        self.assertFalse(os.path.exists(issue["worktree"]))

    def head(self, ref):
        return gitc(self.repo, "rev-parse", ref).strip()

    def test_create(self):
        name, issue = self.start_issue()
        self.assertEqual(name, "issue-fix-the-time-shown")
        wt = os.path.join(self.repo, ".claude", "worktrees", name)
        self.assertEqual(issue["worktree"], wt)
        self.assertEqual((issue["base"], issue["branch"]), ("main", name))
        self.assertEqual(self.started, [(name, wt, [])])
        self.assertEqual(gitc(wt, "branch", "--show-current").strip(), name)
        self.assertEqual(gitc(self.repo, "status", "--porcelain"), "")       # the worktrees are excluded locally
        with open(self.store.issues_path) as f:
            self.assertIn(name, json.load(f))                                 # saved before Claude starts
        self.assertEqual([p["text"] for p in self.store.prompts if p["session"] == name], ["Fix the time shown twice!"])
        self.assertEqual(self.store.summary(name)["issue"], {"branch": name, "base": "main", "root": self.repo, "worktree": wt, "tag": None})
        self.assertIsNone(self.store.summary("a")["issue"])
        self.assertEqual(self.start_issue()[0], name + "-2")                 # same words: a name of its own

    def test_an_issue_session_is_sdk_unless_told_tui(self):
        self.start_issue()
        self.assertEqual(self.store.create_issue(self.repo, "other", kind="tui")[0], 200)
        self.assertEqual(self.store.create_issue(self.repo, "third", kind="sdk")[0], 200)
        self.assertEqual(self.kinds, ["sdk", "tui", "sdk"])
        before = len(self.started)
        self.assertEqual(self.store.create_issue(self.repo, "bad", kind="x")[0], 400)
        self.assertEqual(len(self.started), before)

    def test_create_validation(self):
        self.assertEqual(self.store.create_issue(self.repo, "  ")[0], 400)
        self.assertEqual(self.store.create_issue("/etc", "x")[0], 400)               # not a trusted project
        self.assertEqual(self.store.create_issue("/not-a-repo", "x")[0], 400)        # not a git repository
        self.assertEqual(self.store.create_issue(self.repo, "x" * 5000)[0], 413)
        name, issue = self.start_issue()
        self.assertEqual(self.store.create_issue(issue["worktree"], "x")[0], 400)   # a worktree isn't a project
        code, got = self.store.issue_projects()
        self.assertEqual((code, [(p["path"], p["base"]) for p in got]), (200, [(self.repo, "main")]))
        self.assertIsInstance(got[0]["recent"], float)                     # for the picker's most-recent sort

    def test_failed_start_cleans_up(self):
        def fail(*a, **k):
            raise ValueError("no claude")
        self.store.lifecycle.start = staticmethod(fail)
        self.assertEqual(self.store.create_issue(self.repo, "fix it"), (409, "no claude"))
        self.assertEqual(self.store.issues, {})
        self.assertEqual(gitc(self.repo, "branch", "--list", "issue-*"), "")
        self.assertEqual(os.listdir(os.path.join(self.repo, ".claude", "worktrees")), [])

    def test_report_files_an_issue_in_grovys_own_repo(self):
        with mock.patch.object(issues, "grovy_repo", staticmethod(lambda: self.repo)), \
             mock.patch.object(remote, "trunk_host", staticmethod(lambda: None)):
            code, res = self.store.report_grovy_issue("the time is shown twice",
                                                      "Screen: #/s/a\n  - <button.btn.allow> “Merge into main”")
        self.assertEqual(code, 200, res)
        name = res["name"]
        self.assertTrue(name.startswith("issue-the-time-is-shown"), name)
        self.assertEqual(self.store.issues[name]["root"], self.repo)
        text = [p["text"] for p in self.store.prompts if p["session"] == name][0]
        self.assertTrue(text.startswith("the time is shown twice"), text)   # the user's words come first
        self.assertIn("painted over part of the screen", text)              # then the captured context
        self.assertIn(self.repo, text)                                      # the grovy repo it files against
        self.assertIn("<button.btn.allow>", text)                           # the element they pointed at

    def test_report_needs_a_note(self):
        self.assertEqual(self.store.report_grovy_issue("  ", "ctx")[0], 400)
        self.assertEqual(self.started, [])

    def test_report_is_refused_on_a_graft(self):
        with mock.patch.object(issues, "grovy_repo", staticmethod(lambda: self.repo)), \
             mock.patch.object(remote, "trunk_host", staticmethod(lambda: "bigbox")):
            code, why = self.store.report_grovy_issue("x", "")
        self.assertEqual(code, 409)
        self.assertIn("grafted onto bigbox", why)
        self.assertEqual(self.started, [])                                  # nothing started locally

    def test_report_needs_the_grovy_repo_to_be_trusted(self):
        untrusted = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        gitc(untrusted, "init", "-q", "-b", "main")
        with open(os.path.join(untrusted, "x"), "w") as f:
            f.write("a\n")
        gitc(untrusted, "add", "x")
        gitc(untrusted, "commit", "-q", "-m", "first")
        with mock.patch.object(issues, "grovy_repo", staticmethod(lambda: untrusted)), \
             mock.patch.object(remote, "trunk_host", staticmethod(lambda: None)):
            code, why = self.store.report_grovy_issue("x", "")
        self.assertEqual(code, 409)
        self.assertIn("trust the grovy repo", why)
        self.assertEqual(self.started, [])

    def test_finish_fast_forwards_and_cleans_up(self):
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])
        tip = self.head(name)
        code, res = self.finish(name)
        self.assertEqual(code, 200, res)
        self.assertEqual(self.head("main"), tip)
        with open(os.path.join(self.repo, "f.txt")) as f:
            self.assertEqual(f.read(), "two\n")                               # main's checkout updated too
        self.assertFalse(os.path.exists(issue["worktree"]))
        self.assertEqual(gitc(self.repo, "branch", "--list", name), "")
        self.assertEqual(self.killed, [name])
        self.assertNotIn(name, self.store.sessions)
        self.assertNotIn(name, self.store.issues)
        self.assertIn("1 commit", res["message"])

    def test_finish_when_base_is_not_checked_out(self):
        gitc(self.repo, "switch", "-q", "-c", "other")
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])
        tip = self.head(name)
        self.assertEqual(self.finish(name)[0], 200)
        self.assertEqual(self.head("main"), tip)
        self.assertEqual(gitc(self.repo, "log", "-1", "--format=%s", "main").strip(), "fix")
        self.assertEqual(gitc(self.repo, "branch", "--show-current").strip(), "other")   # your checkout untouched
        # Merged into main, not into "other": the branch still goes (`git branch -d` refused it here)
        self.assertEqual(gitc(self.repo, "branch", "--list", name), "")
        self.assertFalse(os.path.exists(issue["worktree"]))

    def test_finish_refusals_change_nothing(self):
        name, issue = self.start_issue()
        self.settle(name)
        main = self.head("main")
        code, why = self.finish(name)
        self.assertEqual(code, 409)
        self.assertIn("no commits", why)
        with open(os.path.join(issue["worktree"], "f.txt"), "w") as f:
            f.write("half done\n")
        code, why = self.finish(name)
        self.assertIn("uncommitted", why)
        gitc(issue["worktree"], "commit", "-q", "-am", "fix")
        self.store.ingest(name, ev("UserPromptSubmit", sid="S", prompt="more"))     # Claude working
        code, why = self.finish(name)
        self.assertIn("still working", why)
        self.store.ingest(name, ev("Stop", sid="S", last_assistant_message="done"))
        with open(os.path.join(self.repo, "g.txt"), "w") as f:
            f.write("x\n")
        gitc(self.repo, "add", "g.txt")
        gitc(self.repo, "commit", "-q", "-m", "main moved")                         # base moved on: no merge
        moved = self.head("main")
        code, why = self.finish(name)
        self.assertIn("rebase", why)
        self.assertEqual(self.head("main"), moved)
        self.assertNotEqual(moved, main)
        self.assertEqual(self.store.issue_status(name)[1]["behind"], 1)
        self.assertTrue(os.path.isdir(issue["worktree"]))
        self.assertEqual(self.killed, [])
        self.assertIn(name, self.store.issues)

    def move_base(self, file="g.txt", text="x\n"):
        """Add a commit on main (a file the issue's branch doesn't touch, so a rebase is automatic)."""
        with open(os.path.join(self.repo, file), "w") as f:
            f.write(text)
        gitc(self.repo, "add", file)
        gitc(self.repo, "commit", "-q", "-m", "main moved")

    def test_rebase_is_automatic_when_there_is_no_conflict(self):
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])                       # branch: f.txt -> "two\n"
        self.move_base()                                        # main adds g.txt: no conflict
        self.assertEqual(self.store.issue_status(name)[1]["behind"], 1)
        code, res = self.store.rebase_issue(name)
        self.assertEqual(code, 200, res)
        self.assertIn("rebased", res["message"])
        st = self.store.issue_status(name)[1]
        self.assertEqual((st["behind"], st["ahead"]), (0, 1))   # caught up, its own commit kept
        self.assertEqual(res["tip"], st["tip"])
        self.assertEqual(self.killed, [])                       # the session is left running
        self.assertIn(name, self.store.issues)
        # now that the branch contains main's commit, grovy can fast-forward main to it
        self.assertEqual(self.finish(name)[0], 200)
        self.assertEqual(gitc(self.repo, "log", "-1", "--format=%s", "main").strip(), "fix")
        with open(os.path.join(self.repo, "f.txt")) as f:
            self.assertEqual(f.read(), "two\n")                 # the branch's change carried through

    def test_rebase_conflict_is_aborted_and_left_for_claude(self):
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"], "branch line\n")      # branch: f.txt -> "branch line\n"
        tip = self.head(name)
        with open(os.path.join(self.repo, "f.txt"), "w") as f:
            f.write("main line\n")                              # same lines on main: conflict
        gitc(self.repo, "commit", "-q", "-am", "main changed f")
        moved = self.head("main")
        code, why = self.store.rebase_issue(name)
        self.assertEqual(code, 409)
        self.assertIn("ask Claude", why)
        self.assertEqual(self.head(name), tip)                  # branch untouched: the rebase was aborted
        self.assertEqual(self.head("main"), moved)
        st = self.store.issue_status(name)[1]
        self.assertEqual((st["behind"], st["dirty"]), (1, []))  # still behind, worktree clean (not mid-rebase)
        self.assertEqual(self.killed, [])
        self.assertIn(name, self.store.issues)

    def test_rebase_refusals(self):
        self.assertEqual(self.store.rebase_issue("nope")[0], 404)
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])
        code, why = self.store.rebase_issue(name)               # base hasn't moved
        self.assertEqual(code, 409)
        self.assertIn("nothing to rebase", why)
        self.move_base()
        with open(os.path.join(issue["worktree"], "f.txt"), "w") as f:
            f.write("half done\n")                              # uncommitted work in the worktree
        code, why = self.store.rebase_issue(name)
        self.assertEqual(code, 409)
        self.assertIn("uncommitted", why)
        gitc(issue["worktree"], "commit", "-q", "-am", "wip")
        self.store.ingest(name, ev("UserPromptSubmit", sid="S", prompt="more"))   # Claude working (busy wins)
        code, why = self.store.rebase_issue(name)
        self.assertEqual(code, 409)
        self.assertIn("still working", why)
        self.assertEqual(self.head(name), self.store.issue_status(name)[1]["tip"])  # nothing rebased

    def test_finish_refused_when_your_changes_are_in_the_way(self):
        name, issue = self.start_issue()
        self.settle(name)
        self.commit_in(issue["worktree"])
        with open(os.path.join(self.repo, "f.txt"), "w") as f:
            f.write("mine, not committed\n")
        main = self.head("main")
        code, why = self.finish(name)
        self.assertEqual(code, 409)
        self.assertEqual(self.head("main"), main)
        with open(os.path.join(self.repo, "f.txt")) as f:
            self.assertEqual(f.read(), "mine, not committed\n")
        self.assertIn(name, self.store.issues)

    def test_discard(self):
        name, issue = self.start_issue()
        self.commit_in(issue["worktree"])
        with open(os.path.join(issue["worktree"], "new.txt"), "w") as f:
            f.write("x")
        main = self.head("main")
        self.assertEqual(self.store.discard_issue(name)[0], 200)
        self.assertEqual(self.head("main"), main)
        self.assertFalse(os.path.exists(issue["worktree"]))
        self.assertEqual(gitc(self.repo, "branch", "--list", name), "")
        self.assertNotIn(name, self.store.issues)
        self.assertEqual(self.finish(name)[0], 404)
        self.assertEqual(self.store.finish_issue("a")[0], 404)                        # not an issue

    def test_discard_leaves_a_worktree_another_session_works_in(self):
        """Its worktree is a trusted place, so a plain session can be started there from ＋: Discard must not force the
        folder out from under it."""
        name, issue = self.start_issue()
        with self.store.lock:
            self.store.sessions["b"].update(state="idle", cwd=os.path.join(issue["worktree"], "sub"))
        code, res = self.store.discard_issue(name)
        self.assertEqual(code, 200)
        self.assertIn("b is working in it", res["message"])
        self.assertTrue(os.path.exists(issue["worktree"]))
        self.assertNotIn(name, self.store.issues)

    def test_rename_keeps_the_issue(self):
        name, issue = self.start_issue()
        with mock.patch.object(self.store.lifecycle, "rename", lambda o, n: None, create=True):
            self.assertEqual(self.store.rename(name, "fixit")[0], 200)
        self.assertEqual(self.store.issues["fixit"], issue)
        self.assertEqual(self.store.summary("fixit")["issue"]["branch"], name)

    def test_claude_is_told(self):
        name, issue = self.start_issue()
        with mock.patch.object(issues, "path", lambda: self.store.issues_path):
            text = issues.context_for(name)
            self.assertIn(f"`{name}`", text)
            self.assertIn("commit", text)
            self.assertEqual(issues.context_for("a"), "")
        with mock.patch.object(issues, "path", lambda: "/nonexistent/issues.json"):
            self.assertEqual(issues.context_for(name), "")



def load_doc_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("grovy_doc_test", os.path.join(ROOT, "plugins", "doc.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



class DocReq:
    def __init__(self, method, args):
        self.method, self.path = method, ""
        self.query = args if method == "GET" else {}
        self.body = args if method == "POST" else {}



class TestDocPlugin(unittest.TestCase):
    """plugins/doc.py: comments on a Markdown file live in a sidecar next to it; grovy never touches the .md, only
    ever reads/writes inside the session's folder, and tolerates a Claude- or hand-edited sidecar."""

    def test_page_uses_each_routes_method(self):
        # Regression: doc.js sent list/read as POST (api() with a body) to GET routes, so the daemon answered
        # 404 and the page said "the doc plugin isn't loaded" though it was.
        import re
        with open(os.path.join(ROOT, "plugins", "doc.py")) as f:
            routes = dict((p, m) for m, p in re.findall(r'@grovy\.route\("(GET|POST)", "(\w+)"\)', f.read()))
        with open(os.path.join(ROOT, "extensions", "doc.js")) as f:
            js = f.read()
        used = [("GET", p) for p in re.findall(r'\bget\("(\w+)"', js)] + \
               [("POST", p) for p in re.findall(r'\bcall\("(\w+)"', js)]
        self.assertTrue(used)
        for method, path in used:
            self.assertEqual(routes.get(path), method, f"doc.js calls {path} with {method}")

    def setUp(self):
        self.mod = load_doc_module()
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.cwd = self.dir
        self.routes = {}
        test = self

        class G:
            def route(self, method, path, fn=None):
                if fn is None:
                    return lambda f: self.route(method, path, f)
                test.routes[(method, path)] = fn
                return fn

            def session(self, name):
                return {"session": {"cwd": test.cwd}} if name == "s" else None

            def command(self, fn):
                test.command_fn = fn
                return fn

            def log(self, msg):
                pass

        self.command_fn = None
        self.mod.setup(G())

    def write(self, rel, text):
        full = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        return full

    def call(self, method, route, **args):
        args.setdefault("session", "s")
        return self.routes[(method, route)](DocReq(method, args))

    def ok(self, res):
        self.assertIsInstance(res, dict, res)
        self.assertNotIn("error", res, res)
        return res

    def bad(self, res):
        self.assertIsInstance(res, tuple, res)
        return res[0], res[1].get("error", "")

    def sidecar(self, rel):
        with open(os.path.join(self.dir, rel), encoding="utf-8") as f:
            return json.load(f)

    def cmd(self, *args, cwd=None):
        c = type("C", (), {"args": list(args), "session": "s", "cwd": cwd or self.dir})()
        return self.command_fn(c)

    def cmd_ok(self, *args, **kw):
        r = self.cmd(*args, **kw)
        self.assertIsInstance(r, str, r)   # a plain string is a status-0 success
        return r

    def cmd_err(self, *args, **kw):
        r = self.cmd(*args, **kw)
        self.assertIsInstance(r, tuple, r)   # (status, text) with a non-zero status
        self.assertNotEqual(r[0], 0, r)
        return r[0], r[1]

    # ---- listing
    def test_list_finds_markdown_with_counts_and_skips_noise(self):
        self.write("a.md", "# A")
        self.write("sub/b.markdown", "# B")
        self.write("a.notes.json", json.dumps({"doc": "a.md", "comments": [
            {"id": "abc123", "author": "claude", "body": "one"}, {"id": "def456", "author": "you", "body": "two"}]}))
        self.write(".git/c.md", "hidden")
        self.write(".secret/d.md", "hidden dir")
        self.write("node_modules/e.md", "dep")
        self.write("notes.txt", "not markdown")
        r = self.ok(self.call("GET", "list"))
        counts = {f["path"]: f["count"] for f in r["files"]}
        self.assertEqual(set(counts), {"a.md", "sub/b.markdown"})
        self.assertEqual(counts["a.md"], 2)            # two usable notes in its sidecar
        self.assertEqual(counts["sub/b.markdown"], 0)

    def test_list_unknown_folder_and_session(self):
        self.cwd = None
        self.assertIsNone(self.ok(self.call("GET", "list"))["dir"])
        self.assertEqual(self.bad(self.call("GET", "list", session="zzz"))[0], 404)

    # ---- reading + commenting
    def test_comment_roundtrip_leaves_the_markdown_untouched(self):
        src = "# Plan\n\nWe should ship the thing on Friday.\n"
        self.write("plan.md", src)
        r = self.ok(self.call("GET", "read", path="plan.md"))
        self.assertEqual(r["text"], src)
        self.assertEqual(r["comments"], [])
        c = self.ok(self.call("POST", "comment", path="plan.md",
                              quote="ship the thing on Friday", prefix="We should ", body="Is Friday realistic?"))["comment"]
        self.assertEqual(c["author"], "you")
        self.assertTrue(re.fullmatch(r"[0-9a-f]{6,32}", c["id"]))
        # the sidecar sits next to the doc and is valid JSON; the .md itself is unchanged
        side = self.sidecar("plan.notes.json")
        self.assertEqual(side["doc"], "plan.md")
        self.assertEqual(len(side["comments"]), 1)
        with open(os.path.join(self.dir, "plan.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), src)
        again = self.ok(self.call("GET", "read", path="plan.md"))
        self.assertEqual(again["comments"][0]["body"], "Is Friday realistic?")
        self.assertIsNone(again["notes_error"])

    def test_reply_and_remove(self):
        self.write("plan.md", "# Plan\n")
        cid = self.ok(self.call("POST", "comment", path="plan.md", quote="Plan", prefix="", body="note"))["comment"]["id"]
        rep = self.ok(self.call("POST", "reply", path="plan.md", id=cid, body="a reply"))["comment"]
        self.assertEqual([(x["author"], x["body"]) for x in rep["replies"]], [("you", "a reply")])
        self.assertNotIn("resolved", rep)                 # notes are ephemeral: there is no resolved state
        self.assertNotIn(("POST", "resolve"), self.routes)   # and no resolve route
        self.ok(self.call("POST", "remove", path="plan.md", id=cid))   # "Resolve" in the UI calls remove
        self.assertEqual(self.ok(self.call("GET", "read", path="plan.md"))["comments"], [])
        self.assertEqual(self.bad(self.call("POST", "reply", path="plan.md", id=cid, body="x"))[0], 404)

    def test_markdown_extension_uses_dot_notes_json(self):
        self.write("a/plan.markdown", "# P\n")
        self.ok(self.call("POST", "comment", path="a/plan.markdown", quote="P", prefix="", body="n"))
        self.assertTrue(os.path.exists(os.path.join(self.dir, "a/plan.notes.json")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "a/plan.markdown.notes.json")))

    def test_tex_files_are_listed_and_annotated(self):
        # LaTeX notes (an Overleaf project is a folder of .tex files) are listed and annotated like Markdown.
        self.write("main.tex", "\\section{Intro}\nThe result holds for all n.\n")
        self.write("chapters/one.latex", "\\chapter{One}\n")
        self.write("skip.txt", "not a document")
        paths = {f["path"] for f in self.ok(self.call("GET", "list"))["files"]}
        self.assertEqual(paths, {"main.tex", "chapters/one.latex"})
        c = self.ok(self.call("POST", "comment", path="main.tex",
                              quote="The result holds for all n.", prefix="", body="cite a source"))["comment"]
        self.assertEqual(c["author"], "you")
        # the sidecar sits beside the .tex (extension replaced, not appended) and the .tex itself is untouched
        self.assertTrue(os.path.exists(os.path.join(self.dir, "main.notes.json")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "main.tex.notes.json")))
        self.assertEqual(self.ok(self.call("GET", "read", path="main.tex"))["comments"][0]["body"], "cite a source")
        # Claude's command annotates a .tex too
        self.cmd_ok("note", "chapters/one.latex", "--body", "expand this chapter")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "chapters/one.notes.json")))

    # ---- editing (.tex is editable in the pane; .md stays read-only)
    def test_read_reports_editable_and_a_hash_for_tex_only(self):
        self.write("main.tex", "\\section{A}\n")
        self.write("plan.md", "# P\n")
        tex = self.ok(self.call("GET", "read", path="main.tex"))
        self.assertTrue(tex["editable"])
        self.assertTrue(tex["sha"])
        self.assertFalse(self.ok(self.call("GET", "read", path="plan.md"))["editable"])   # Markdown is not editable

    def test_write_edits_the_tex_on_disk_and_updates_the_hash(self):
        self.write("main.tex", "\\section{A}\n")
        sha = self.ok(self.call("GET", "read", path="main.tex"))["sha"]
        r = self.ok(self.call("POST", "write", path="main.tex", text="\\section{B}\n", base_sha=sha))
        self.assertEqual(r["text"], "\\section{B}\n")
        self.assertNotEqual(r["sha"], sha)
        with open(os.path.join(self.dir, "main.tex"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "\\section{B}\n")

    def test_write_refuses_markdown_and_leaves_it_untouched(self):
        self.write("plan.md", "# P\n")
        code, err = self.bad(self.call("POST", "write", path="plan.md", text="# Q\n"))
        self.assertEqual(code, 400)
        self.assertIn("LaTeX", err)
        with open(os.path.join(self.dir, "plan.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "# P\n")

    def test_write_is_refused_when_the_file_changed_underneath(self):
        self.write("main.tex", "original\n")
        stale = self.ok(self.call("GET", "read", path="main.tex"))["sha"]
        self.write("main.tex", "changed by someone else\n")   # Claude or an Overleaf pull edits it
        code, _ = self.bad(self.call("POST", "write", path="main.tex", text="my version\n", base_sha=stale))
        self.assertEqual(code, 409)                            # the stale save is refused
        with open(os.path.join(self.dir, "main.tex"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "changed by someone else\n")   # and nothing was clobbered
        self.ok(self.call("POST", "write", path="main.tex", text="my version\n"))   # no base_sha = force overwrite
        with open(os.path.join(self.dir, "main.tex"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "my version\n")

    def test_write_missing_and_bad_paths(self):
        self.assertEqual(self.bad(self.call("POST", "write", path="ghost.tex", text="x"))[0], 404)
        self.assertEqual(self.bad(self.call("POST", "write", path="../esc.tex", text="x"))[0], 400)

    def test_write_cannot_follow_a_symlink_out_of_the_tree(self):
        outside = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(outside, "target.tex"), "w") as f:
            f.write("outside\n")
        os.symlink(os.path.join(outside, "target.tex"), os.path.join(self.dir, "link.tex"))
        self.assertEqual(self.bad(self.call("POST", "write", path="link.tex", text="hacked\n"))[0], 404)
        with open(os.path.join(outside, "target.tex"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "outside\n")   # the symlink target is untouched

    def test_non_utf8_tex_is_not_editable(self):
        # A latin-1/binary .tex read with errors="replace" would, if saved back by the UTF-8 editor, have its bytes
        # turned into U+FFFD and lost — so it is reported not editable (no Edit button).
        with open(os.path.join(self.dir, "bad.tex"), "wb") as f:
            f.write(b"\\section{caf\xe9}\n")   # 0xe9 is not valid UTF-8
        r = self.ok(self.call("GET", "read", path="bad.tex"))
        self.assertFalse(r["editable"])
        with open(os.path.join(self.dir, "ok.tex"), "wb") as f:
            f.write("\\section{café}\n".encode("utf-8"))
        self.assertTrue(self.ok(self.call("GET", "read", path="ok.tex"))["editable"])

    def test_claude_authored_sidecar_is_read(self):
        self.write("plan.md", "# Plan\n")
        self.write("plan.notes.json", json.dumps({"doc": "plan.md", "comments": [
            {"id": "abc123", "author": "claude", "quote": "Plan", "body": "reviewed this", "created": 1}]}))
        c = self.ok(self.call("GET", "read", path="plan.md"))["comments"]
        self.assertEqual((c[0]["author"], c[0]["body"]), ("claude", "reviewed this"))

    def test_api_write_preserves_unknown_fields(self):
        self.write("plan.md", "# Plan\n")
        self.write("plan.notes.json", json.dumps({"doc": "plan.md", "keepme": 7, "comments": [
            {"id": "abc123", "author": "claude", "body": "x", "mine": True}]}))
        self.ok(self.call("POST", "comment", path="plan.md", quote="Plan", prefix="", body="y"))
        side = self.sidecar("plan.notes.json")
        self.assertEqual(side["keepme"], 7)
        self.assertEqual(side["comments"][0].get("mine"), True)   # the pre-existing comment's extra field survives

    def test_malformed_sidecar_is_tolerated_not_fatal(self):
        self.write("plan.md", "# Plan\n")
        self.write("plan.notes.json", "{ this is not json")
        r = self.ok(self.call("GET", "read", path="plan.md"))
        self.assertEqual(r["comments"], [])
        self.assertIn("JSON", r["notes_error"])
        # adding a note won't silently clobber a file we couldn't understand
        self.assertEqual(self.bad(self.call("POST", "comment", path="plan.md", quote="Plan", prefix="", body="n"))[0], 400)

    def test_bad_entries_in_sidecar_are_skipped(self):
        self.write("plan.md", "# Plan\n")
        self.write("plan.notes.json", json.dumps({"comments": [
            "not a dict", {"id": "x"}, {"id": "abc123", "body": "  "}, {"id": "abc123", "author": "you", "body": "good"}]}))
        c = self.ok(self.call("GET", "read", path="plan.md"))["comments"]
        self.assertEqual([x["body"] for x in c], ["good"])

    def test_malformed_replies_never_crash(self):
        # A sidecar whose `replies` is a truthy non-list (dict/int/True) must not make clean_comment raise (which,
        # unhandled, is a 500); it is ignored on read. A mutation that touches such a note fails cleanly (400), never
        # with an unhandled crash.
        self.write("plan.md", "# Plan\n")
        self.write("plan.notes.json", json.dumps({"doc": "plan.md", "comments": [
            {"id": "abcdef", "author": "you", "body": "x", "replies": {"oops": 1}}]}))
        self.assertEqual(self.ok(self.call("GET", "read", path="plan.md"))["comments"][0]["replies"], [])
        self.assertEqual(self.bad(self.call("POST", "reply", path="plan.md", id="abcdef", body="hi"))[0], 400)

    # ---- path safety
    def test_paths_outside_the_folder_and_non_markdown_are_refused(self):
        self.write("plan.md", "# Plan\n")
        for p in ("../escape.md", "/etc/passwd", "a/../../x.md"):
            self.assertEqual(self.bad(self.call("GET", "read", path=p))[0], 400, p)
        self.assertIn("Markdown", self.bad(self.call("GET", "read", path="plan.txt"))[1])
        self.assertEqual(self.bad(self.call("GET", "read", path="missing.md"))[0], 404)

    def test_symlinks_cannot_redirect_the_read(self):
        outside = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(outside, "secret.md"), "w") as f:
            f.write("secret")
        os.symlink(os.path.join(outside, "secret.md"), os.path.join(self.dir, "link.md"))
        os.symlink(outside, os.path.join(self.dir, "out"))        # a symlinked directory component
        with open(os.path.join(outside, "deep.md"), "w") as f:
            f.write("deep")
        self.assertEqual(self.bad(self.call("GET", "read", path="link.md"))[0], 404)
        self.assertEqual(self.bad(self.call("GET", "read", path="out/deep.md"))[0], 404)

    def test_comment_on_missing_document_is_refused(self):
        self.assertEqual(self.bad(self.call("POST", "comment", path="ghost.md", quote="q", prefix="", body="n"))[0], 404)

    # ---- the `grovy x doc note` command (how the session's Claude adds notes)
    def test_command_adds_a_claude_note(self):
        self.write("plan.md", "# Plan\n\nShip on Friday.\n")
        out = self.cmd_ok("note", "plan.md", "--body", "Looks good", "--quote", "Ship on Friday")
        self.assertIn("Added a note", out)
        c = self.ok(self.call("GET", "read", path="plan.md"))["comments"]
        self.assertEqual((c[0]["author"], c[0]["body"], c[0]["quote"]), ("claude", "Looks good", "Ship on Friday"))

    def test_command_rejects_bad_input(self):
        self.write("plan.md", "# Plan\n")
        self.assertEqual(self.cmd_err("note")[0], 2)                                   # no FILE
        self.assertEqual(self.cmd_err("note", "plan.md")[0], 2)                        # no --body
        self.assertEqual(self.cmd_err("note", "plan.md", "--body", "x", "--bogus")[0], 2)  # unknown option
        self.cmd_err("note", "plan.txt", "--body", "x")                               # not Markdown
        self.cmd_err("note", "../escape.md", "--body", "x")                           # escapes the folder
        self.cmd_err("note", "missing.md", "--body", "x")                             # no such document
        self.assertEqual(self.ok(self.call("GET", "read", path="plan.md"))["comments"], [])   # nothing written

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_sidecar_is_git_excluded_on_first_write(self):
        subprocess.run(["git", "init", "-q"], cwd=self.dir, check=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"})
        excl = os.path.join(self.dir, ".git", "info", "exclude")
        self.write("plan.md", "# Plan\n")
        self.ok(self.call("POST", "comment", path="plan.md", quote="Plan", prefix="", body="n"))
        with open(excl, encoding="utf-8") as f:
            self.assertIn("*.notes.json", f.read().splitlines())
        # a second new sidecar doesn't duplicate the pattern
        self.write("plan2.md", "# P2\n")
        self.ok(self.call("POST", "comment", path="plan2.md", quote="P2", prefix="", body="n"))
        with open(excl, encoding="utf-8") as f:
            self.assertEqual(f.read().count("*.notes.json"), 1)

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_git_exclude_wont_follow_a_symlinked_exclude_file(self):
        # A hostile repo could symlink .git/info/exclude at a file outside the tree (e.g. ~/.bashrc); the exclude
        # write must not follow it. The note itself still succeeds.
        subprocess.run(["git", "init", "-q"], cwd=self.dir, check=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"})
        victim = os.path.join(tempfile.mkdtemp(dir=TMP), "victim")
        with open(victim, "w") as f:
            f.write("ORIGINAL")
        excl = os.path.join(self.dir, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(excl), exist_ok=True)
        if os.path.lexists(excl):
            os.remove(excl)
        os.symlink(victim, excl)
        self.write("plan.md", "# Plan\n")
        self.ok(self.call("POST", "comment", path="plan.md", quote="Plan", prefix="", body="n"))
        with open(victim, encoding="utf-8") as f:
            self.assertEqual(f.read(), "ORIGINAL")   # nothing written through the symlink, out of the tree
        self.assertEqual(len(self.ok(self.call("GET", "read", path="plan.md"))["comments"]), 1)



@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestDocAnchoring(unittest.TestCase):
    """extensions/doc.js pure anchoring helpers. Regression: the prefix window was misaligned by the single space
    collapse puts between the prefix and the passage, so a repeated passage always anchored to the first occurrence."""

    SCRIPT = r'''
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
function cut(from, to){ const a = src.indexOf(from); const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0) throw new Error('markers not found: ' + from); return src.slice(a, b); }
eval(cut('function collapse(', 'function scan(') + '\n' + cut('function occurrence(', 'function anchor('));
function eq(a, b, msg){ if (a !== b){ console.error('FAIL ' + msg + ': got ' + a + ', want ' + b); process.exit(1); } }
const doc = "The lazy brown fox. Then the quick brown fox ran.";
const H = collapse(doc).t;
const first = H.indexOf("fox"), second = H.indexOf("fox", H.indexOf("fox") + 1);
const q = collapse("fox").t;
eq(occurrence(H, q, collapse(doc.slice(0, second)).t.slice(-120)), second, "prefix -> second occurrence");
eq(occurrence(H, q, collapse(doc.slice(0, first)).t.slice(-120)), first, "prefix -> first occurrence");
eq(occurrence(H, q, ""), first, "empty prefix -> first");
eq(occurrence(H, collapse("nope").t, ""), -1, "missing -> -1");
eq(occurrence(collapse("a   b   c").t, collapse("b c").t, ""), 2, "collapsed-whitespace span");
console.log("OK");
'''

    def test_prefix_picks_the_right_occurrence(self):
        p = os.path.join(TMP, "doc_anchor_test.js")
        with open(p, "w") as f:
            f.write(self.SCRIPT)
        out = subprocess.run(["node", p, os.path.join(ROOT, "extensions", "doc.js")],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("OK", out.stdout)


class TestOverleafPlugin(StoreCase):
    """plugins/overleaf.py: pull/push the git repository a session works in, over the user's own git auth (grovy never
    sees the Overleaf token). Tested with local file-path remotes, so no network is touched."""

    def git(self, cwd, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="a@x", GIT_COMMITTER_NAME="Ada",
                   GIT_COMMITTER_EMAIL="a@x")
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def setUp(self):
        super().setUp()
        self.bare = tempfile.mkdtemp(dir=TMP)
        self.git(self.bare, "init", "-q", "--bare", "-b", "main")
        # `work` stands in for the other side (Overleaf's web editor): commits pushed here reach the shared remote.
        self.work = tempfile.mkdtemp(dir=TMP)
        self.git(self.work, "clone", "-q", self.bare, ".")
        self.git(self.work, "config", "user.name", "Ada")
        self.git(self.work, "config", "user.email", "a@x")
        with open(os.path.join(self.work, "main.tex"), "w") as f:
            f.write("\\section{Intro}\n")
        self.git(self.work, "add", ".")
        self.git(self.work, "commit", "-q", "-m", "First")
        self.git(self.work, "push", "-q", "origin", "main")
        # `repo` is the session's folder: a clone of the same remote, in sync with it.
        self.repo = tempfile.mkdtemp(dir=TMP)
        self.git(self.repo, "clone", "-q", self.bare, ".")
        self.git(self.repo, "config", "user.name", "Tester")   # so the plugin's own `git commit` has an identity
        self.git(self.repo, "config", "user.email", "t@x")
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = self.repo
            self.store.sessions["b"]["cwd"] = TMP               # not a repository
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()

    def call(self, method, path, args):
        code, body = self.host.handle(method, "overleaf", path, args if method == "GET" else {},
                                      args if method == "POST" else None)
        return code, json.loads(body) if isinstance(body, bytes) else body

    def ok(self, method, path, **args):
        args.setdefault("session", "a")
        code, res = self.call(method, path, args)
        self.assertEqual(code, 200, res)
        self.assertTrue(res.get("repo"), res)
        return res

    def publish_from_work(self, name, text):
        """Commit a file on the `work` side and push it to the shared remote (what Overleaf would do)."""
        with open(os.path.join(self.work, name), "w") as f:
            f.write(text)
        self.git(self.work, "add", ".")
        self.git(self.work, "commit", "-q", "-m", "work: " + name)
        self.git(self.work, "push", "-q", "origin", "main")

    def test_status_in_sync(self):
        r = self.ok("GET", "status")
        self.assertEqual((r["branch"], r["detached"], r["upstream"]), ("main", False, "origin/main"))
        self.assertEqual((r["ahead"], r["behind"], r["dirty_count"]), (0, 0, 0))
        self.assertFalse(r["remote"]["overleaf"])   # a local file-path remote: not Overleaf, no host

    def test_status_reports_dirty_and_ahead(self):
        with open(os.path.join(self.repo, "new.tex"), "w") as f:
            f.write("\\chapter{Two}\n")           # untracked
        with open(os.path.join(self.repo, "main.tex"), "a") as f:
            f.write("more\n")                      # modified
        self.git(self.repo, "commit", "-q", "-am", "local edit")   # one unpushed commit
        r = self.ok("GET", "status")
        self.assertEqual(r["ahead"], 1)
        self.assertEqual(r["behind"], 0)
        self.assertEqual(r["dirty_count"], 1)      # new.tex is still untracked
        self.assertEqual(r["dirty"][0]["path"], "new.tex")

    def test_pull_fast_forwards(self):
        self.publish_from_work("ch2.tex", "\\chapter{Two}\n")
        r = self.ok("POST", "pull")
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.exists(os.path.join(self.repo, "ch2.tex")))
        self.assertEqual(r["status"]["behind"], 0)

    def test_pull_ff_only_refuses_divergence_and_changes_nothing(self):
        self.publish_from_work("remote.tex", "remote side\n")      # the remote moves ahead
        with open(os.path.join(self.repo, "local.tex"), "w") as f:  # and we have our own commit
            f.write("local side\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "local commit")
        head_before = self.git(self.repo, "rev-parse", "HEAD")
        r = self.ok("POST", "pull")
        self.assertFalse(r["ok"], r)               # ff-only can't reconcile diverged histories
        self.assertFalse(os.path.exists(os.path.join(self.repo, "remote.tex")))   # nothing was merged in
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head_before)   # HEAD untouched: no half-merge

    def test_push_commits_everything_and_sends_it(self):
        with open(os.path.join(self.repo, "draft.tex"), "w") as f:
            f.write("my draft\n")
        r = self.ok("POST", "push", message="add draft")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["status"]["dirty_count"], 0)    # everything was committed
        self.assertEqual(r["status"]["ahead"], 0)          # and pushed
        self.git(self.work, "pull", "-q", "origin", "main")
        self.assertTrue(os.path.exists(os.path.join(self.work, "draft.tex")))   # it reached the shared remote

    def test_push_with_clean_tree_still_pushes_unpushed_commits(self):
        with open(os.path.join(self.repo, "committed.tex"), "w") as f:
            f.write("already committed\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "committed locally")   # clean tree, one unpushed commit
        r = self.ok("POST", "push")
        self.assertTrue(r["ok"], r)
        self.assertIn("Nothing to commit", r["output"])
        self.git(self.work, "pull", "-q", "origin", "main")
        self.assertTrue(os.path.exists(os.path.join(self.work, "committed.tex")))

    def test_status_reports_a_worktree_only_modification(self):
        # Regression: a tracked file modified but not staged starts its porcelain entry with a space (" M path").
        # Stripping git's output ate that leading space, shifting the columns so the entry was dropped — the sheet
        # then said "working tree clean" while the file was in fact modified (grovy must never claim a clean tree
        # it can't confirm). main.tex is the only tracked file, so it is the first (and would-be-lost) entry.
        with open(os.path.join(self.repo, "main.tex"), "a") as f:
            f.write("edited in the working tree\n")
        r = self.ok("GET", "status")
        self.assertEqual(r["dirty_count"], 1)
        self.assertEqual(r["dirty"][0]["path"], "main.tex")
        self.assertEqual(r["dirty"][0]["status"], " M")

    def test_remote_overleaf_detected_and_token_hidden(self):
        self.git(self.repo, "remote", "set-url", "origin", "https://git:SEKRET@git.overleaf.com/656abc.git")
        rem = self.ok("GET", "status")["remote"]
        self.assertTrue(rem["overleaf"])
        self.assertEqual(rem["host"], "git.overleaf.com")
        self.assertEqual(rem["url"], "git.overleaf.com/656abc.git")   # scheme and user:token dropped
        self.assertNotIn("SEKRET", json.dumps(rem))                   # the token never reaches the page

    def test_remote_token_hidden_even_when_password_contains_the_host(self):
        # A split-on-host display builder would leak the tail of a password that contains the host substring.
        self.git(self.repo, "remote", "set-url", "origin",
                 "https://x:git.overleaf.comLEAK@git.overleaf.com/p42.git")
        rem = self.ok("GET", "status")["remote"]
        self.assertEqual(rem["url"], "git.overleaf.com/p42.git")
        self.assertNotIn("LEAK", json.dumps(rem))

    def test_not_a_repo_unknown_and_before_any_hook(self):
        self.assertEqual(self.call("GET", "status", {"session": "b"}), (200, {"repo": False}))
        self.assertEqual(self.call("GET", "status", {"session": "zz"})[0], 404)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = None
        self.assertEqual(self.call("GET", "status", {"session": "a"}), (200, {"repo": None}))


def load_overleaf_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("grovy_overleaf_test", os.path.join(ROOT, "plugins", "overleaf.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestOverleafHelpers(unittest.TestCase):
    """overleaf.py's pure URL helpers: the token a user embeds in a remote URL must never surface, in the status
    display or in git's echoed output."""

    def setUp(self):
        self.mod = load_overleaf_module()

    def test_strip_userinfo_drops_scheme_and_token(self):
        f = self.mod.strip_userinfo
        self.assertEqual(f("https://git:TOKEN@git.overleaf.com/p.git"), "git.overleaf.com/p.git")
        self.assertEqual(f("https://TOKEN@host.example/x"), "host.example/x")
        self.assertEqual(f("ssh://git@host:22/p.git"), "host:22/p.git")
        self.assertEqual(f("git@github.com:user/repo.git"), "github.com:user/repo.git")   # scp style
        # a password that contains the host substring must not leak its tail
        self.assertEqual(f("https://x:git.overleaf.comLEAK@git.overleaf.com/p"), "git.overleaf.com/p")
        self.assertEqual(f("/srv/local/bare.git"), "/srv/local/bare.git")                 # local path untouched
        self.assertNotIn("@", f("https://u:p@h/x"))

    def test_scrub_urls_removes_userinfo_from_git_output(self):
        s = self.mod.scrub_urls
        self.assertEqual(s("fatal: unable to access 'https://git:TOK@git.overleaf.com/p/': 403"),
                         "fatal: unable to access 'https://git.overleaf.com/p/': 403")
        self.assertNotIn("TOK", s("remote: https://user:TOK@host/x\nDone"))
        self.assertEqual(s("no url here"), "no url here")   # unchanged when there's nothing to strip

    def test_host_of_and_is_overleaf(self):
        self.assertTrue(self.mod.is_overleaf(self.mod.host_of("https://git.overleaf.com/p")))
        self.assertTrue(self.mod.is_overleaf(self.mod.host_of("git@git.overleaf.com:p")))
        self.assertFalse(self.mod.is_overleaf(self.mod.host_of("https://github.com/u/r")))
        self.assertIsNone(self.mod.host_of("/srv/local/bare.git"))


class TestExtensionRouteMethods(unittest.TestCase):
    """Every route a built-in extension calls must use the HTTP method the plugin registers — the bug that made the
    doc, and then the overleaf, panes 404 with 'plugin isn't loaded'. `get(...)` is GET, `call("name", ...)` is POST."""

    def check(self, plugin, ext):
        import re
        with open(os.path.join(ROOT, "plugins", plugin)) as f:
            routes = dict((p, m) for m, p in re.findall(r'@grovy\.route\("(GET|POST)", "(\w+)"\)', f.read()))
        with open(os.path.join(ROOT, "extensions", ext)) as f:
            js = f.read()
        used = [("GET", p) for p in re.findall(r'\bget\("(\w+)"', js)] + \
               [("POST", p) for p in re.findall(r'\bcall\("(\w+)"', js)]
        self.assertTrue(used, f"{ext} calls no routes?")
        for method, path in used:
            self.assertEqual(routes.get(path), method, f"{ext} calls {path} with {method}, plugin registers {routes.get(path)}")

    def test_overleaf(self):
        self.check("overleaf.py", "overleaf.js")

    def test_doc(self):
        self.check("doc.py", "doc.js")

    def test_overleaf_open_doc_event_matches_doc_listener(self):
        # overleaf.js opens a file in the document pane by dispatching a window CustomEvent that doc.js listens for.
        # The event name is a contract between the two files; if it drifts in one, "tap a file to open it" breaks.
        import re
        with open(os.path.join(ROOT, "extensions", "overleaf.js")) as f:
            dispatched = set(re.findall(r'new CustomEvent\("([^"]+)"', f.read()))
        with open(os.path.join(ROOT, "extensions", "doc.js")) as f:
            listened = set(re.findall(r'addEventListener\("([^"]+)"', f.read()))
        self.assertIn("grovy:open-doc", dispatched & listened,
                      f"open-doc event contract mismatch: overleaf dispatches {dispatched}, doc listens {listened}")


if __name__ == "__main__":
    unittest.main()
