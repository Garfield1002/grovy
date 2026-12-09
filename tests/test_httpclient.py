"""The HTTP client (plugins/_http_client.py, part of the http plugin): http.get, http.request.send and
http.download.*, through the registry against real local HTTP(S) servers: success, redirects (each hop authorized,
a private hop refused for a session), DNS pinning, caps, timeouts, TLS, cancel, a restart, grants."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from grovylib import grants, registry, render, store  # noqa: E402

U = registry.Caller.user()
L = registry.Caller("local", cwd="/")


def S(name):
    return registry.Caller("session", name)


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


def load_builtins(st, state_dir):
    with mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"GROVY_STATE_DIR": state_dir}):
        st.plugins = plugins.Plugins(st, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
    return st.plugins


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.answer()

    do_POST = do_PUT = do_HEAD = do_DELETE = do_GET

    def answer(self):
        srv = self.server
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        srv.seen.append({"path": self.path, "method": self.command, "headers": dict(self.headers.items()),
                         "body": body.decode("utf-8", "replace"),
                         "accept_encoding": self.headers.get_all("Accept-Encoding") or []})
        p = u.path
        if p.startswith("/name/"):
            return self.send(200, b"named", "text/plain")
        if p == "/deep":
            return self.send(200, b"[" * 50000, "application/json")
        if p == "/drip":   # a few bytes now and then, for long (never a read's timeout)
            self.send_response(200)
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            for _ in range(int(q.get("n", "300"))):
                try:
                    self.wfile.write(b"d" * 10)
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.1)
            return
        if p == "/hello":
            return self.send(200, b"hello", "text/plain; charset=utf-8")
        if p == "/json":
            return self.send(200, b'{"a": [1, 2]}', "application/json")
        if p == "/echo":
            return self.send(200, json.dumps(srv.seen[-1]).encode(), "application/json")
        if p == "/big":
            data = b"x" * int(q.get("n", "0"))
            return self.send(200, data, "application/octet-stream", length="nolen" not in q)
        if p == "/status":
            return self.send(int(q["code"]), b"nope", "text/plain")
        if p == "/redirect":
            self.send_response(int(q.get("code", "302")))
            self.send_header("Location", q["to"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
            return
        if p == "/slow":   # half, then the rest once the test lets it
            total = int(q.get("n", "200000"))
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            if "nolen" not in q:
                self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(b"y" * (total // 2))
            self.wfile.flush()
            srv.half.set()
            srv.go.wait(20)
            try:
                self.wfile.write(b"y" * (total - total // 2))
            except OSError:
                pass
            return
        if p == "/hang":
            srv.go.wait(20)
            return
        if p == "/cut":   # says 1000 bytes, sends 10
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"z" * 10)
            return
        self.send(404, b"no such page", "text/plain")

    def send(self, code, data, ctype, length=True):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Set-Cookie", "a=1")
        self.send_header("Set-Cookie", "b=2")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def serve(host, tls=None):
    srv = ThreadingHTTPServer((host, 0), Handler)
    srv.daemon_threads = True
    srv.seen, srv.go, srv.half = [], threading.Event(), threading.Event()
    if tls is not None:
        srv.socket = tls.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def self_signed(d):
    key, cert = os.path.join(d, "k.pem"), os.path.join(d, "c.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                    "-days", "1", "-keyout", key, "-out", cert], check=True, capture_output=True)
    return key, cert


class ClientCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.reg.stop()   # sessions with their stable ids (`created`)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = load_builtins(self.store, self.dir)
        self.mod = sys.modules["grovy_plugin_http_client"]
        self.priv = serve("127.0.0.1")       # a loopback server: private for everyone but you and local
        self.pub = serve("127.0.0.2")        # "public" (classify is told so below)
        for s in (self.priv, self.pub):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
            self.addCleanup(s.go.set)
        real = self.mod.classify
        p = mock.patch.object(self.mod, "classify", lambda ip: "public" if str(ip) == "127.0.0.2" else real(ip))
        p.start()
        self.addCleanup(p.stop)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))

    def url(self, srv, path):
        return f"http://{srv.server_address[0]}:{srv.server_address[1]}{path}"

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def body(self, res):
        sid = res["content"]["$stream"]
        out, off = b"", 0
        while True:
            g = self.call("stream.get", {"stream": sid, "from": off, "wait": 10}, U)
            out += base64.b64decode(g["data"])
            off = g["next"]
            if g.get("eof") or g.get("state") == "failed":
                return out, g

    def settle(self, promise, wait=15):
        return self.call("promise.get", {"promise": promise["$promise"], "wait": wait}, U)


class TestRequests(ClientCase):
    def test_get_text_json_headers_and_nothing_of_grovys(self):
        r = self.call("http.get", {"url": self.url(self.priv, "/hello")})
        self.assertEqual((r["status"], r["text"], r["complete"]), (200, "hello", True))
        self.assertEqual(r["headers"]["set-cookie"], "a=1\nb=2")
        self.assertEqual(r["address"], f"loopback/127.0.0.1:{self.priv.server_address[1]}")
        self.assertEqual(self.settle(r["done"])["value"], {"bytes": 5})
        self.assertEqual(self.body(r)[0], b"hello")
        j = self.call("http.get", {"url": self.url(self.priv, "/json")})
        self.assertEqual(j["json"], {"a": [1, 2]})
        e = self.call("http.get", {"url": self.url(self.priv, "/echo"), "headers": ["X-A: 1"]})
        h = {k.lower(): v for k, v in e["json"]["headers"].items()}
        self.assertEqual(h["user-agent"], "grovy")
        self.assertEqual(h["x-a"], "1")
        self.assertNotIn("cookie", h)
        self.assertNotIn("authorization", h)
        self.assertEqual(h["host"], f"127.0.0.1:{self.priv.server_address[1]}")

    def test_send_with_a_body_and_methods(self):
        r = self.call("http.request.send", {"url": self.url(self.priv, "/echo"), "method": "post",
                                            "json": {"k": "v"}})
        self.assertEqual(r["json"]["method"], "POST")
        self.assertEqual(json.loads(r["json"]["body"]), {"k": "v"})
        self.assertEqual(r["json"]["headers"]["Content-Type"], "application/json")
        s = self.call("stream.new", {"text": "from a stream"}, L)
        r = self.call("http.request.send", {"url": self.url(self.priv, "/echo"), "method": "PUT",
                                            "from": s["id"]})
        self.assertEqual(r["json"]["body"], "from a stream")
        h = self.call("http.request.send", {"url": self.url(self.priv, "/hello"), "method": "HEAD"})
        self.assertEqual((h["status"], h["length"], self.body(h)[0]), (200, 5, b""))
        for bad in ({"headers": {"Host": "evil"}}, {"headers": {"X": "a\r\nb"}}, {"method": "CONNECT"},
                    {"text": "a", "json": 1}, {"url": "ftp://x/"}, {"url": "http://u:p@x/"}):
            self.assertEqual(self.err("http.request.send", dict({"url": self.url(self.priv, "/")}, **bad)).code,
                             "invalid", bad)

    def test_redirects_change_method_drop_credentials_and_are_capped(self):
        to = self.url(self.priv, "/echo")
        r = self.call("http.request.send", {"url": self.url(self.priv, "/redirect?code=303&to=" + to),
                                            "method": "POST", "text": "x", "headers": {"Authorization": "t"}})
        self.assertEqual((r["json"]["method"], r["json"]["body"]), ("GET", ""))
        self.assertEqual(r["json"]["headers"]["Authorization"], "t")   # same origin: kept
        self.assertEqual([x["status"] for x in r["redirects"]], [303])
        r = self.call("http.request.send", {"url": self.url(self.priv, "/redirect?code=307&to=" + to),
                                            "method": "POST", "text": "x"})
        self.assertEqual((r["json"]["method"], r["json"]["body"]), ("POST", "x"))
        other = self.url(self.pub, "/echo")
        r = self.call("http.get", {"url": self.url(self.priv, "/redirect?to=" + other),
                                   "headers": {"Authorization": "secret", "Cookie": "c=1", "X-Keep": "1"}})
        self.assertNotIn("Authorization", r["json"]["headers"])
        self.assertNotIn("Cookie", r["json"]["headers"])
        self.assertNotIn("X-Keep", r["json"]["headers"])   # (any header of the caller's but a few safe ones)
        e = self.err("http.get", {"url": self.url(self.priv, "/loop"), "redirects": 3})
        self.assertEqual(e.code, "failed")
        self.assertIn("more than 3 redirects", e.message)
        r = self.call("http.get", {"url": self.url(self.priv, "/loop"), "redirects": 0})
        self.assertEqual(r["status"], 302)

    def test_a_big_body_streams_and_caps_and_a_cut_one_fails(self):
        r = self.call("http.get", {"url": self.url(self.priv, "/big?n=300000")})
        self.assertNotIn("text", r)
        self.assertEqual(self.settle(r["done"])["value"], {"bytes": 300000})
        self.assertEqual(self.body(r)[0], b"x" * 300000)
        e = self.err("http.get", {"url": self.url(self.priv, "/big?n=5000"), "max_bytes": 1000})
        self.assertEqual(e.code, "invalid")   # Content-Length says so: nothing read
        r = self.call("http.get", {"url": self.url(self.priv, "/big?n=300000&nolen=1"), "max_bytes": 100000})
        p = self.settle(r["done"])
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "invalid"))
        data, g = self.body(r)
        self.assertEqual((len(data), g["state"]), (100000, "failed"))
        r = self.call("http.get", {"url": self.url(self.priv, "/cut")})
        self.assertEqual(self.settle(r["done"])["state"], "rejected")
        self.assertFalse(r["complete"])

    def test_timeouts(self):
        t0 = time.monotonic()
        e = self.err("http.get", {"url": self.url(self.priv, "/hang"), "timeout": 0.5})
        self.assertEqual(e.code, "unavailable")
        self.assertLess(time.monotonic() - t0, 5)
        r = self.call("http.get", {"url": self.url(self.priv, "/slow?n=100000"), "timeout": 0.5})
        p = self.settle(r["done"])   # the rest never comes within 0.5 s: the body fails, never a guess
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "unavailable"))
        e = self.err("http.get", {"url": "http://127.0.0.1:1/"})
        self.assertEqual(e.code, "unavailable")

    def test_canonical_url_is_what_grants_see(self):
        write_grants({"deny": ["http.get(http://127.0.0.2:*/private/**)"]})
        port = self.pub.server_address[1]
        for u in (f"http://127.0.0.2:{port}/private/x", f"HTTP://127.0.0.2:{port}/pub/../private/x",
                  f"http://127.0.0.2:{port}/pub/%2e%2E/private/x"):
            self.assertEqual(self.err("http.get", {"url": u}, S("a")).code, "denied", u)
        self.assertEqual(self.call("http.get", {"url": f"http://127.0.0.2:{port}/hello"}, S("a"))["text"], "hello")

    def test_render_shows_headers_and_text(self):
        r = self.call("http.get", {"url": self.url(self.priv, "/hello")})
        desc = self.call("command.get", {"name": "http.get"}, U)
        out = render.lines(r, desc)
        self.assertTrue(any(x.startswith("status ") and x.endswith(" 200") for x in out), out)
        self.assertIn("headers", out)
        self.assertIn("  set-cookie: a=1", out)
        self.assertEqual(out[-2:], ["text:", "hello"])


class TestAddresses(ClientCase):
    """Private / loopback / link-local targets: only you and local by default, on the address connected to, each
    hop; grants open them."""

    def test_a_session_is_refused_a_loopback_address_and_local_is_not(self):
        u = self.url(self.priv, "/hello")
        e = self.err("http.get", {"url": u}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertIn("non-public", e.message)
        self.assertEqual(self.priv.seen, [])   # never connected
        self.assertEqual(self.call("http.get", {"url": u}, L)["text"], "hello")
        self.assertEqual(self.call("http.get", {"url": u}, U)["text"], "hello")
        self.assertEqual(self.call("http.get", {"url": self.url(self.pub, "/hello")}, S("a"))["text"], "hello")

    def test_a_redirect_to_a_private_address_is_refused_for_a_session(self):
        r = self.url(self.pub, "/redirect?to=" + urllib.parse.quote(self.url(self.priv, "/hello")))
        e = self.err("http.get", {"url": r}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(self.priv.seen, [])
        self.assertEqual(len(self.pub.seen), 1)
        self.assertEqual(self.call("http.get", {"url": r}, L)["text"], "hello")   # local: allowed
        # a redirect's URL is decided too
        write_grants({"deny": [f"http.get({self.url(self.pub, '/hello')})"]})
        r2 = self.url(self.pub, "/redirect?to=/hello")
        self.assertEqual(self.err("http.get", {"url": r2}, S("a")).code, "denied")

    def test_grants_open_an_address_and_conditions_choose_who(self):
        port = self.priv.server_address[1]
        write_grants({"allow": [f"http.get(loopback/127.0.0.1:{port})"]})
        self.assertEqual(self.call("http.get", {"url": self.url(self.priv, "/hello")}, S("a"))["text"], "hello")
        self.assertEqual(self.err("http.request.send", {"url": self.url(self.priv, "/hello")}, S("a")).code,
                         "denied")
        write_grants({"allow": [{"rule": "http.*", "when": 'c => c.caller.session == "a"'}]})
        self.assertEqual(self.call("http.get", {"url": self.url(self.priv, "/hello")}, S("a"))["text"], "hello")
        self.assertEqual(self.err("http.get", {"url": self.url(self.priv, "/hello")}, S("b")).code, "denied")
        # a session's own grants only narrow: they never open it
        drop_grants()
        with mock.patch.object(registry, "_own_grants", lambda s: ({"allow": ["http.*"]}, [s])):
            self.assertEqual(self.err("http.get", {"url": self.url(self.priv, "/hello")}, S("a")).code, "denied")

    def test_the_resolved_address_is_pinned_and_each_one_authorized(self):
        port = self.pub.server_address[1]
        answers = []

        def fake(host, p, **k):
            ip = answers.pop(0) if answers else "127.0.0.1"   # a rebinding DNS: public once, then loopback
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
        with mock.patch.object(self.mod, "getaddrinfo", fake):
            answers[:] = ["127.0.0.2"]
            r = self.call("http.get", {"url": f"http://rebind.test:{port}/hello"}, S("a"))
            self.assertEqual((r["text"], r["address"]), ("hello", f"public/127.0.0.2:{port}"))
            self.assertEqual(self.pub.seen[-1]["headers"]["Host"], f"rebind.test:{port}")
            self.assertEqual(self.err("http.get", {"url": f"http://rebind.test:{port}/hello"}, S("a")).code,
                             "denied")
        with mock.patch.object(self.mod, "getaddrinfo", lambda host, p, **k: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", p))]):
            r = self.call("http.get", {"url": f"http://both.test:{port}/hello"}, S("a"))
            self.assertEqual(r["address"], f"public/127.0.0.2:{port}")   # the loopback one skipped, never tried

    def test_a_rule_of_the_user_may_and_another_machines_caller_may_not(self):
        fwd = registry.Caller("peer:hub/local", via="peer")
        self.assertEqual(self.err("http.get", {"url": self.url(self.priv, "/hello")}, fwd).code, "denied")


class TestTls(ClientCase):
    def setUp(self):
        super().setUp()
        key, cert = self_signed(self.d)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        self.tls = serve("127.0.0.1", ctx)
        self.addCleanup(self.tls.server_close)
        self.addCleanup(self.tls.shutdown)
        self.cert = cert
        self.u = f"https://localhost:{self.tls.server_address[1]}/hello"

    def test_a_self_signed_certificate_is_refused(self):
        e = self.err("http.get", {"url": self.u})
        self.assertEqual(e.code, "failed")
        self.assertIn("TLS", e.message)
        self.assertIn("tls", e.data)

    def test_a_trusted_one_works_and_insecure_is_yours_alone(self):
        with mock.patch.object(self.mod, "cafile", self.cert):
            self.assertEqual(self.call("http.get", {"url": self.u})["text"], "hello")
        self.assertEqual(self.err("http.get", {"url": self.u, "insecure": True}, L).code, "denied")
        self.assertEqual(self.err("http.get", {"url": self.u, "insecure": False}, L).code, "failed")   # (false: ok)
        self.assertEqual(self.call("http.get", {"url": self.u, "insecure": True}, U)["text"], "hello")


class TestDownloads(ClientCase):
    def start(self, path, to=None, caller=L, srv=None, **kw):
        return self.call("http.download.new", dict({"url": self.url(srv or self.priv, path),
                                                    "to": to or os.path.join(self.d, "out")}, **kw), caller)

    def parts(self):
        return [n for n in os.listdir(self.d) if n.endswith(".part")]

    def test_downloads_to_a_file_and_into_a_folder(self):
        t = self.start("/big?n=200000")
        p = self.settle(t["result"])
        self.assertEqual(p["state"], "resolved")
        with open(os.path.join(self.d, "out"), "rb") as f:
            self.assertEqual(f.read(), b"x" * 200000)
        g = self.call("http.download.get", {"download": t["download"]})
        self.assertEqual((g["state"], g["bytes"], g["total"], g["status"]), ("done", 200000, 200000, 200))
        os.makedirs(os.path.join(self.d, "dl"))
        t = self.start("/hello", to=os.path.join(self.d, "dl"))
        self.assertEqual(self.settle(t["result"])["state"], "resolved")
        with open(os.path.join(self.d, "dl", "hello")) as f:
            self.assertEqual(f.read(), "hello")
        log = self.call("stream.get", {"stream": t["log"]["$stream"]}, U)
        self.assertIn(b'"placed"', base64.b64decode(log["data"]))
        self.assertEqual(len(self.call("http.download.list")), 2)
        self.assertEqual(self.call("http.download.list", {}, S("a")), [])   # owner-only
        # the server's records and the downloads' are kept apart
        self.assertTrue(os.path.exists(os.path.join(self.dir, "plugins", "http", "jobs-download", "jobs.json")))

    def test_if_absent_and_a_file_that_appears_meanwhile(self):
        open(os.path.join(self.d, "out"), "w").close()
        self.assertEqual(self.err("http.download.new", {"url": self.url(self.priv, "/hello"),
                                                        "to": os.path.join(self.d, "out")}).code, "conflict")
        t = self.start("/hello", if_absent=False)
        self.assertEqual(self.settle(t["result"])["state"], "resolved")
        with open(os.path.join(self.d, "out")) as f:
            self.assertEqual(f.read(), "hello")
        t = self.start("/slow?n=100000", to=os.path.join(self.d, "late"))
        self.assertTrue(self.priv.half.wait(10))
        with open(os.path.join(self.d, "late"), "w") as f:
            f.write("mine")
        self.priv.go.set()
        p = self.settle(t["result"])
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "conflict"))
        with open(os.path.join(self.d, "late")) as f:
            self.assertEqual(f.read(), "mine")   # never overwritten
        self.assertEqual(self.parts(), [])

    def test_failures_save_nothing(self):
        for path, code in (("/status?code=404", "not_found"), ("/big?n=5000", "invalid"),
                           ("/big?n=300000&nolen=1", "invalid"), ("/cut", "failed")):
            t = self.start(path, to=os.path.join(self.d, "f"), max_bytes=4000 if "big" in path else 10 ** 6)
            p = self.settle(t["result"])
            self.assertEqual((p["state"], p["error"]["code"]), ("rejected", code), path)
            self.assertFalse(os.path.exists(os.path.join(self.d, "f")))
            self.assertEqual(self.parts(), [])

    def test_cancel_removes_the_partial_file(self):
        t = self.start("/slow?n=400000")
        self.assertTrue(self.priv.half.wait(10))
        until = time.monotonic() + 10
        while not self.parts() and time.monotonic() < until:
            time.sleep(0.02)
        self.assertEqual(len(self.parts()), 1)
        self.call("http.download.cancel", {"download": t["download"]})
        t0 = time.monotonic()
        p = self.settle(t["result"])   # while the server says nothing more: the read is cut, not waited out
        self.assertLess(time.monotonic() - t0, 5)
        self.priv.go.set()
        self.assertEqual(p["state"], "rejected")
        self.assertEqual(self.call("http.download.get", {"download": t["download"]})["state"], "cancelled")
        self.assertEqual(self.parts(), [])
        self.assertFalse(os.path.exists(os.path.join(self.d, "out")))

    def test_a_restart_says_interrupted_and_removes_the_partial_file(self):
        t = self.start("/slow?n=400000")
        self.assertTrue(self.priv.half.wait(10))
        until = time.monotonic() + 10
        while not self.parts() and time.monotonic() < until:
            time.sleep(0.02)
        part = self.parts()
        self.assertEqual(len(part), 1)
        # grovyd stops while the job is blocked in a read: its thread never gets to clean up (a kill), the next
        # start does, from its journal
        self.host.unload("http")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        load_builtins(st, self.dir)
        self.store = st
        g = self.call("http.download.get", {"download": t["download"]})
        self.assertEqual(g["state"], "interrupted")
        self.assertIn("$unknown", g["bytes"])
        self.assertEqual(self.parts(), [])
        self.priv.go.set()

    def test_a_session_downloading_from_a_private_address_is_refused(self):
        t = self.start("/hello", caller=S("a"))
        p = self.settle(t["result"])
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "denied"))
        self.assertEqual(self.priv.seen, [])
        t = self.start("/redirect?to=" + urllib.parse.quote(self.url(self.priv, "/hello")), caller=S("a"),
                       srv=self.pub)
        p = self.settle(t["result"])
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "denied"))
        self.assertEqual(self.priv.seen, [])
        t = self.start("/hello", caller=S("a"), srv=self.pub, to=os.path.join(self.d, "ok"))
        self.assertEqual(self.settle(t["result"])["state"], "resolved")
        self.assertEqual(self.err("http.download.new", {"url": self.url(self.pub, "/hello"), "insecure": True,
                                                        "to": os.path.join(self.d, "x")}, S("a")).code, "denied")

    def test_revoking_the_grant_stops_a_download(self):
        t = self.start("/slow?n=400000", caller=S("a"), srv=self.pub)
        self.assertTrue(self.pub.half.wait(10))
        write_grants({"deny": ["http.download.new"]})
        until = time.monotonic() + 15   # (its promise is unreadable now: its origin is that grant)
        while self.call("http.download.get", {"download": t["download"]}, U)["state"] == "running" \
                and time.monotonic() < until:
            time.sleep(0.05)
        g = self.call("http.download.get", {"download": t["download"]}, U)
        self.assertEqual((g["state"], (g["error"] or {}).get("code")), ("failed", "denied"), g)
        self.pub.go.set()
        self.assertEqual(self.parts(), [])


class TestHardening(ClientCase):
    """Review round 2: authority re-checked on the hop connected to, canonical paths, this machine's own addresses,
    cancel and caps, a dripping body, deep JSON, embedded IPv4, credentials on redirects, lookups, names."""

    def wait_state(self, did, want, caller=U, wait=15):
        until = time.monotonic() + wait
        while time.monotonic() < until:
            g = self.call("http.download.get", {"download": did}, caller)
            if g["state"] in want:
                return g
            time.sleep(0.05)
        return g

    def test_revoking_an_address_grant_stops_a_body_in_flight(self):
        port = self.priv.server_address[1]
        write_grants({"allow": [f"http.download.new(loopback/127.0.0.1:{port})",
                                f"http.get(loopback/127.0.0.1:{port})"]})
        t = self.call("http.download.new", {"url": self.url(self.priv, "/slow?n=400000"),
                                            "to": os.path.join(self.d, "o")}, S("a"))
        r = self.call("http.get", {"url": self.url(self.priv, "/slow?n=400000")}, S("a"))
        self.assertTrue(self.priv.half.wait(10))
        self.assertNotIn("text", r)
        drop_grants()   # the loopback address is closed again for sessions: what is in flight stops too
        g = self.wait_state(t["download"], ("failed", "done", "cancelled"))
        self.assertEqual((g["state"], (g["error"] or {}).get("code")), ("failed", "denied"), g)
        p = self.settle(r["done"])
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "denied"), p)
        self.priv.go.set()
        self.assertFalse(os.path.exists(os.path.join(self.d, "o")))

    def test_revoking_a_redirect_targets_url_stops_its_body(self):
        port = self.pub.server_address[1]
        t = self.call("http.download.new", {"url": self.url(self.pub, "/redirect?to=/slow%3Fn%3D400000"),
                                            "to": os.path.join(self.d, "o")}, S("a"))
        self.assertTrue(self.pub.half.wait(10))
        write_grants({"deny": [f"http.download.new(http://127.0.0.2:{port}/slow**)"]})
        g = self.wait_state(t["download"], ("failed", "done", "cancelled"))
        self.assertEqual((g["state"], (g["error"] or {}).get("code")), ("failed", "denied"), g)
        self.pub.go.set()

    def test_paths_have_one_canonical_form_and_ambiguous_ones_are_refused(self):
        c = self.mod.canon
        for given, want in (("http://h/%61dmin", "http://h/admin"), ("http://h//admin", "http://h/admin"),
                            ("http://h/a%7e%2D", "http://h/a~-"), ("http://h/a%3ab", "http://h/a%3Ab"),
                            ("http://h/a%zz", "http://h/a%25zz"), ("http://h/x?q=%61%2f", "http://h/x?q=a%2F"),
                            ("http://h/a/%2e%2E/b", "http://h/b"), ("http://h/a;b/c", "http://h/a;b/c")):
            self.assertEqual(c(given).text, want, given)
            self.assertEqual(c(want).text, want, want)   # (idempotent)
        for bad in ("http://h/a/..%2fadmin", "http://h/a/%2F", "http://h/a/..%5cadmin", "http://h/a\\b",
                    "http://h/a/..;/admin", "http://h/a/.;x/b"):
            with self.assertRaises(ValueError, msg=bad):
                c(bad)
        port = self.pub.server_address[1]
        write_grants({"deny": [f"http.get(http://127.0.0.2:{port}/hello)",
                               f"http.get(http://127.0.0.2:{port}/hello/**)"]})
        for path in ("/hello", "/%68ello", "//hello", "/x/..%2fhello", "/x/..;/hello", "/hello/", "/x/../hello"):
            e = self.err("http.get", {"url": self.url(self.pub, path)}, S("a"))
            self.assertIn(e.code, ("denied", "invalid"), path)
        self.assertEqual(self.pub.seen, [])

    def test_this_machines_own_addresses_are_loopback(self):
        ip = ipaddress.ip_address
        self.assertTrue(self.mod.is_local(ip("127.0.0.1")))
        with mock.patch.object(self.mod, "is_local", lambda a: str(a) == "8.8.8.8"):
            self.assertEqual(self.mod.address_value(ip("8.8.8.8"), 80), "loopback/8.8.8.8:80")
            self.assertEqual(self.mod.address_value(ip("8.8.4.4"), 80), "public/8.8.4.4:80")
            self.assertEqual(self.mod.address_value(ip("::ffff:8.8.8.8"), 80), "loopback/[::ffff:8.8.8.8]:80")

    def test_embedded_ipv4_and_site_local_are_not_public(self):
        for a, want in (("::127.0.0.1", "loopback"), ("::ffff:0:127.0.0.1", "loopback"),
                        ("64:ff9b:1::7f00:1", "loopback"), ("::10.0.0.1", "private"), ("fec0::1", "private"),
                        ("::1", "loopback"), ("::", "loopback"), ("::ffff:0:169.254.169.254", "linklocal")):
            self.assertEqual(self.mod.classify(ipaddress.ip_address(a)), want, a)

    def test_cancel_is_heard_while_waiting_for_the_head(self):
        t = self.call("http.download.new", {"url": self.url(self.pub, "/hang"), "to": os.path.join(self.d, "h"),
                                            "timeout": 30}, S("a"))
        until = time.monotonic() + 10
        while not self.pub.seen and time.monotonic() < until:
            time.sleep(0.02)
        t0 = time.monotonic()
        self.call("http.download.cancel", {"download": t["download"]}, S("a"))
        g = self.wait_state(t["download"], ("failed", "done", "cancelled"), wait=10)
        self.assertEqual(g["state"], "cancelled", g)
        self.assertLess(time.monotonic() - t0, 3)
        self.pub.go.set()

    def test_your_downloads_never_wait_behind_others_and_one_owner_takes_two_slots(self):
        hang = [self.call("http.download.new", {"url": self.url(self.pub, "/hang"),
                                                "to": os.path.join(self.d, f"h{i}")}, S("a")) for i in range(3)]
        other = self.call("http.download.new", {"url": self.url(self.pub, "/hang"),
                                                "to": os.path.join(self.d, "o")}, S("b"))
        self.assertEqual(self.wait_state(other["download"], ("running",))["state"], "running")
        states = [self.call("http.download.get", {"download": h["download"]}, U)["state"] for h in hang]
        self.assertEqual(sorted(states), ["queued", "running", "running"])
        more = [self.call("http.download.new", {"url": self.url(self.pub, "/hang"),
                                                "to": os.path.join(self.d, f"b{i}")}, S("b")) for i in range(2)]
        mine = self.call("http.download.new", {"url": self.url(self.priv, "/hello"),
                                               "to": os.path.join(self.d, "mine")}, U)
        self.assertEqual(self.settle(mine["result"], wait=10)["state"], "resolved")
        self.pub.go.set()
        for h in hang + [other] + more:
            self.settle(h["result"], wait=30)

    def test_a_dripping_body_is_cut(self):
        with mock.patch.object(self.mod, "SLOW_WINDOW", 1.0):
            t0 = time.monotonic()
            r = self.call("http.get", {"url": self.url(self.pub, "/drip"), "timeout": 0.5}, S("a"))
            p = self.settle(r["done"], wait=20)
            self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "unavailable"), p)
            self.assertIn("too slow", p["error"]["message"])
            self.assertLess(time.monotonic() - t0, 12)
            t = self.call("http.download.new", {"url": self.url(self.pub, "/drip"), "timeout": 0.5,
                                                "to": os.path.join(self.d, "drip")}, S("a"))
            g = self.wait_state(t["download"], ("failed", "done", "cancelled"))
            self.assertEqual((g["state"], g["error"]["code"]), ("failed", "unavailable"), g)

    def test_deeply_nested_json_is_text_only(self):
        r = self.call("http.get", {"url": self.url(self.priv, "/deep")})
        self.assertEqual((r["status"], len(r["text"])), (200, 50000))
        self.assertNotIn("json", r)
        self.assertEqual(self.settle(r["done"])["state"], "resolved")

    def test_a_redirect_to_another_origin_keeps_only_safe_headers(self):
        other = self.url(self.pub, "/echo")
        r = self.call("http.get", {"url": self.url(self.priv, "/redirect?to=" + other),
                                   "headers": {"X-Api-Key": "k", "PRIVATE-TOKEN": "t", "Accept": "a/b",
                                               "User-Agent": "me"}})
        h = {k.lower(): v for k, v in r["json"]["headers"].items()}
        self.assertNotIn("x-api-key", h)
        self.assertNotIn("private-token", h)
        self.assertEqual((h["accept"], h["user-agent"]), ("a/b", "me"))
        r = self.call("http.get", {"url": self.url(self.priv, "/redirect?to=/echo"), "headers": {"X-Api-Key": "k"}})
        self.assertEqual(r["json"]["headers"]["X-Api-Key"], "k")   # the same origin: kept

    def test_lookups_at_once_are_capped_per_caller_and_never_block_yours(self):
        go = threading.Event()
        self.addCleanup(go.set)
        port = self.pub.server_address[1]

        def slow(host, p, **k):
            if host.startswith("slow"):
                go.wait(30)   # a DNS server that never answers: the lookup outlives its timeout
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", p))]
        with mock.patch.object(self.mod, "getaddrinfo", slow), mock.patch.object(self.mod, "_resolving", {}):
            for i in range(self.mod.RESOLVING_OWNER):
                self.assertEqual(self.err("http.get", {"url": f"http://slow{i}.test/", "timeout": 0.2},
                                          S("a")).code, "unavailable")
            e = self.err("http.get", {"url": f"http://fine.test:{port}/hello"}, S("a"))
            self.assertEqual(e.code, "unavailable")
            self.assertIn("lookups", e.message)
            # another session and you still look names up
            self.assertEqual(self.call("http.get", {"url": f"http://fine.test:{port}/hello"}, S("b"))["text"], "hello")
            self.assertEqual(self.call("http.get", {"url": f"http://fine.test:{port}/hello"}, U)["text"], "hello")
            with mock.patch.object(self.mod, "RESOLVING_MAX", self.mod.RESOLVING_OWNER):
                self.assertEqual(self.err("http.get", {"url": f"http://fine.test:{port}/hello"}, S("b")).code,
                                 "unavailable")
                self.assertEqual(self.call("http.get", {"url": f"http://fine.test:{port}/hello"}, U)["text"],
                                 "hello")
            go.set()

    def drip_head(self):
        """A server that sends its answer's head a byte every 0.2 s, for ever (a read's timeout never comes)."""
        ls = socket.socket()
        ls.bind(("127.0.0.2", 0))
        ls.listen(8)
        stop = threading.Event()
        self.addCleanup(ls.close)
        self.addCleanup(stop.set)

        def conn(c):
            try:
                c.recv(65536)
                c.sendall(b"HTTP/1.0 200 OK\r\nX-Pad: ")
                while not stop.is_set():
                    c.sendall(b"a")
                    time.sleep(0.2)
            except OSError:
                pass
            finally:
                c.close()

        def acc():
            while not stop.is_set():
                try:
                    c, _ = ls.accept()
                except OSError:
                    return
                threading.Thread(target=conn, args=(c,), daemon=True).start()
        threading.Thread(target=acc, daemon=True).start()
        return f"http://127.0.0.2:{ls.getsockname()[1]}/x"

    def test_a_dripping_head_is_cut(self):
        url = self.drip_head()
        with mock.patch.object(self.mod, "HEAD_TIME_MAX", 2):
            t = self.call("http.download.new", {"url": url, "timeout": 0.5, "to": os.path.join(self.d, "d")}, S("a"))
            g = self.wait_state(t["download"], ("failed", "done", "cancelled"), wait=10)
            self.assertEqual((g["state"], (g["error"] or {}).get("code")), ("failed", "unavailable"), g)
            self.assertIn("head", g["error"]["message"])
        # a request: cut at its call's deadline, not left reading after the call gave up
        t0 = time.monotonic()
        with mock.patch.object(self.mod, "HEAD_TIME_MAX", 1000), mock.patch.object(self.mod, "PUMPS_OWNER", 1):
            e = self.err("http.get", {"url": url, "timeout": 0.5}, S("a"))
            self.assertEqual(e.code, "unavailable")
            self.assertLess(time.monotonic() - t0, 40)
            # its pump slot was given back: the next one isn't refused for it
            self.assertEqual(self.call("http.get", {"url": self.url(self.pub, "/hello")}, S("a"))["text"], "hello")

    def test_segments_some_servers_read_as_dots_are_refused(self):
        for bad in ("http://h/a/..%00/b", "http://h/a/.%00/b", "http://h/a/..%3B/b", "http://h/a/..%3bx/b",
                    "http://h/a/%2e%2e%00;/b"):
            with self.assertRaises(ValueError, msg=bad):
                self.mod.canon(bad)
        self.assertEqual(self.mod.canon("http://h/a/../b").text, "http://h/b")
        self.assertEqual(self.mod.canon("http://h/a/..x%00/b").text, "http://h/a/..x%00/b")

    def test_a_failure_right_after_reserving_gives_the_slot_back(self):
        def boom(*a, **k):
            raise RuntimeError("can't start new thread")
        with mock.patch.object(self.mod, "Guard", boom), mock.patch.object(self.mod, "PUMPS_OWNER", 1):
            for _ in range(2):
                with self.assertRaises(Exception):
                    self.call("http.get", {"url": self.url(self.pub, "/hello")}, S("a"))
            self.assertEqual(self.mod._pumps, {})

    def test_accept_encoding_is_sent_once(self):
        self.call("http.get", {"url": self.url(self.priv, "/hello"), "headers": {"Accept-Encoding": "identity, x"}})
        self.assertEqual(self.priv.seen[-1]["accept_encoding"], ["identity, x"])
        self.call("http.get", {"url": self.url(self.priv, "/hello")})
        self.assertEqual(self.priv.seen[-1]["accept_encoding"], ["identity"])

    def test_a_long_name_from_the_url_fits_the_file_system(self):
        os.makedirs(os.path.join(self.d, "dl"))
        ok = "文" * 80   # 240 bytes: a name the file system takes (its partial name must, too)
        t = self.call("http.download.new", {"url": self.url(self.priv, "/name/" + urllib.parse.quote(ok)),
                                            "to": os.path.join(self.d, "dl")})
        self.assertEqual(self.settle(t["result"])["state"], "resolved")
        self.assertTrue(os.path.exists(os.path.join(self.d, "dl", ok)))
        e = self.err("http.download.new", {"url": self.url(self.priv, "/name/" + urllib.parse.quote("文" * 90)),
                                           "to": os.path.join(self.d, "dl")})
        self.assertEqual(e.code, "invalid")

    def test_each_kind_of_job_keeps_its_folder_whatever_the_order(self):
        pdir = os.path.join(self.d, "plugs")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "kinds.py"), "w") as f:
            f.write("import os\n"
                    "def setup(grovy):\n"
                    "    with open(os.path.join(os.path.dirname(__file__), 'order')) as f:\n"
                    "        for n in f.read().split():\n"
                    "            grovy.jobs(n, lambda ctx: None)\n")
        with open(os.path.join(pdir, "order"), "w") as f:
            f.write("a b")
        st = store.Store(self.dir, tmux_live=lambda: {}, paste=lambda *a, **k: None)
        empty = os.path.join(self.d, "none")
        os.makedirs(empty)

        def load():
            with mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.dir}):
                return plugins.Plugins(st, pdir, builtin=empty).load()
        host = load()
        data = os.path.join(self.dir, "plugins", "kinds")
        self.assertTrue(os.path.exists(os.path.join(data, "jobs.json")))
        self.assertTrue(os.path.exists(os.path.join(data, "jobs-b", "jobs.json")))
        host.unload("kinds")
        with open(os.path.join(pdir, "order"), "w") as f:
            f.write("b a")
        host = load()
        self.assertFalse(os.path.exists(os.path.join(data, "jobs-a")))   # a's records are still where they were
        self.assertTrue(os.path.exists(os.path.join(data, "jobs-b", "jobs.json")))
        host.unload("kinds")


class TestGrantsUnit(unittest.TestCase):
    def test_only_the_defaults_allow_all_skips_a_non_public_address(self):
        sets = grants.sources(S("a"))
        res = [("grovy:address", ["private/10.0.0.1:80"])]
        self.assertEqual(grants.decide(sets, "http.get", res, S("a"))[0], "deny")
        self.assertEqual(grants.decide(sets, "http.get", [("grovy:address", ["public/1.1.1.1:80"])], S("a"))[0],
                         "allow")
        self.assertEqual(grants.decide(sets, "http.get", res, L)[0], "allow")
        self.assertEqual(grants.decide(sets, "files.list", [("grovy:path", ["/x"])], S("a"))[0], "allow")

    def test_the_condition_documented_in_design_opens_loopback_only(self):
        cond = 'c => c.resources.all(r => r.type != "grovy:address" || r.value.starts_with("loopback/"))'
        rules = grants.parse({"allow": [{"rule": "http.*", "when": cond}]}, "t")[0]
        sets = [grants.defaults(), rules]
        for addr, want in (("loopback/127.0.0.1:80", "allow"), ("private/10.0.0.1:80", "deny")):
            self.assertEqual(grants.decide(sets, "http.get", [("grovy:address", [addr])], S("a"))[0], want, addr)


if __name__ == "__main__":
    unittest.main()
