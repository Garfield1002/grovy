"""The http plugin (plugins/http.py): managed static servers as jobs, through the public interface: the registry,
real HTTP requests (raw sockets, so every byte of the path is ours), watches, rules, the socket, a restarted Store,
a hub and its peer."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401
from grovylib import core, grants, registry, rules  # noqa: E402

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


def until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


def load_builtins(st, state_dir):
    with mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"GROVY_STATE_DIR": state_dir}):
        st.plugins = plugins.Plugins(st, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
    return st.plugins


def raw(port, request, host="127.0.0.1", timeout=10):
    """Send `request` (bytes, as is) and read the whole answer: (status, headers dict lowercased, body)."""
    s = socket.create_connection((host, port), timeout=timeout)
    try:
        s.sendall(request)
        data = b""
        while True:
            b = s.recv(65536)
            if not b:
                break
            data += b
    finally:
        s.close()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else None
    hdrs = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, body


def cap(srv):
    """The server's capability prefix, /SECRET (its url's path, without the last /)."""
    return urllib.parse.urlsplit(srv["url"]).path[:-1]


def get(srv, path, method="GET", host="127.0.0.1", header=None, bare=False):
    """A request for `path` under the server's capability (bare: path as is), Host: header (default the url's)."""
    target = path if bare else cap(srv) + path
    header = header or urllib.parse.urlsplit(srv["url"]).netloc
    return raw(srv["port"], f"{method} {target} HTTP/1.0\r\nHost: {header}\r\n\r\n".encode(), host)


def port_free(port):
    """Nothing listens on it any more: a new listener (SO_REUSEADDR, as servers bind) can have it."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class HttpCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.reg.stop()   # sessions with their stable ids (`created`)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = load_builtins(self.store, self.dir)
        self.mod = sys.modules["grovy_plugin_http"]
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.root = os.path.join(self.d, "site")
        os.makedirs(os.path.join(self.root, "sub"))
        with open(os.path.join(self.root, "a.txt"), "w") as f:
            f.write("alpha")
        with open(os.path.join(self.root, "page.html"), "w") as f:
            f.write("<p>hi</p>")
        with open(os.path.join(self.root, "sub", "b.css"), "w") as f:
            f.write("b{}")
        with open(os.path.join(self.root, "<odd & name>.txt"), "w") as f:
            f.write("odd")
        with open(os.path.join(self.root, ".secret"), "w") as f:
            f.write("dot")
        with open(os.path.join(self.d, "outside.txt"), "w") as f:
            f.write("OUTSIDE")
        os.makedirs(os.path.join(self.d, "outdir"))
        with open(os.path.join(self.d, "outdir", "x.txt"), "w") as f:
            f.write("OUTSIDE")
        os.symlink(os.path.join(self.d, "outside.txt"), os.path.join(self.root, "out.txt"))
        os.symlink(os.path.join(self.d, "outdir"), os.path.join(self.root, "outdir"))
        os.symlink("a.txt", os.path.join(self.root, "in.txt"))   # a link that stays inside: refused too
        self.servers = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for s in self.servers:
            try:
                self.store.registry.call(self.store, "http.server.stop", {"server": s}, U)
            except registry.CmdError:
                pass

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def start(self, caller=L, **args):
        s = self.call("http.server.new", dict({"root": self.root}, **args), caller)
        self.servers.append(s["server"])
        until(lambda: self.call("http.server.get", {"server": s["server"]}, U)["state"] == "serving")
        return s

    def log(self, s, caller=L):
        r = self.call("stream.get", {"stream": s["requests"]["$stream"]}, caller)
        return [json.loads(x) for x in base64.b64decode(r["data"]).decode().splitlines()]


class TestServe(HttpCase):
    def test_serves_files_logs_and_stops(self):
        s = self.start()
        self.assertEqual(set(s), {"server", "url", "address", "port", "state", "requests", "result", "stop", "watch"})
        self.assertEqual(s["stop"], {"cmd": "http.server.stop", "args": {"server": s["server"]}})
        self.assertEqual(s["watch"], {"cmd": "http.server.get", "args": {"server": s["server"]}})
        self.assertEqual(s["address"], "127.0.0.1")
        self.assertRegex(s["url"], rf"\Ahttp://127\.0\.0\.1:{s['port']}/[0-9a-f]{{32}}/\Z")
        st, h, body = get(s, "/a.txt")
        self.assertEqual((st, body, h["content-length"], h["content-type"]), (200, b"alpha", "5", "text/plain"))
        self.assertEqual(h["x-content-type-options"], "nosniff")
        st, h, body = get(s, "/page.html", "HEAD")
        self.assertEqual((st, body, h["content-length"], h["content-type"]), (200, b"", "9", "text/html"))
        self.assertEqual(get(s, "/sub/b.css")[2], b"b{}")
        self.assertEqual(get(s, "/%3Codd%20%26%20name%3E.txt")[2], b"odd")
        self.assertEqual(get(s, "/a.txt?x=1#f")[2], b"alpha")
        self.assertEqual(get(s, "/nope")[0], 404)
        st, h, _ = get(s, "/a.txt", "POST")
        self.assertEqual((st, h["allow"]), (405, "GET, HEAD"))
        # the request log: one line per request, and the record counts them (the last one too, once quiet)
        until(lambda: len(self.log(s)) == 7)
        first = self.log(s)[0]
        self.assertEqual({k: first[k] for k in ("method", "path", "status", "bytes", "remote")},
                         {"method": "GET", "path": "/a.txt", "status": 200, "bytes": 5, "remote": "127.0.0.1"})
        self.assertIsInstance(first["time"], float)
        self.assertEqual(sorted(x["status"] for x in self.log(s)), [200] * 5 + [404, 405])
        rec = until(lambda: (lambda r: r if r["served"] == 7 else None)(
            self.call("http.server.get", {"server": s["server"]})))
        self.assertEqual(rec["state"], "serving")
        self.assertEqual(rec["root"], self.root)
        # its cell hears the last request too (told at the end of the publish interval, though nothing follows)
        until(lambda: self.store.objects.get(s["state"]["$watch"])["value"]["served"] == 7, 3)
        # stop: the port is closed at once, the record says stopped, the promise resolves, the log ends
        v = self.call("http.server.stop", {"server": s["server"]})
        self.assertEqual(v["state"], "stopped")
        self.assertTrue(port_free(s["port"]))
        p = self.call("promise.get", {"promise": s["result"]["$promise"], "wait": 10})
        self.assertEqual((p["state"], p["value"]["state"]), ("resolved", "stopped"))
        self.assertEqual(self.call("stream.get", {"stream": s["requests"]["$stream"]})["state"], "closed")
        self.assertEqual(self.err("http.server.stop", {"server": s["server"]}).code, "conflict")
        # remove: refused while serving, forgets a stopped one
        s2 = self.start()
        self.assertEqual(self.err("http.server.remove", {"server": s2["server"]}).code, "conflict")
        self.call("http.server.remove", {"server": s["server"]})
        self.assertEqual(self.err("http.server.get", {"server": s["server"]}).code, "not_found")
        self.assertEqual([x["server"] for x in self.call("http.server.list", {"where": '_.state == "serving"'})],
                         [s2["server"]])

    def test_the_log_has_exact_statuses(self):
        s = self.start()
        for p in ("/a.txt", "/nope", "/a.txt"):
            get(s, p)
        until(lambda: len(self.log(s)) == 3)
        self.assertEqual([(x["path"], x["status"]) for x in self.log(s)],
                         [("/a.txt", 200), ("/nope", 404), ("/a.txt", 200)])

    def test_nothing_outside_the_root_and_no_odd_path(self):
        s = self.start(listing=True)
        port = s["port"]
        refused = {
            "/../outside.txt": 400, "/sub/../../outside.txt": 400, "/%2e%2e/outside.txt": 400,
            "/%2E%2E%2Foutside.txt": 400, "/sub/%2e%2e/%2e%2e/outside.txt": 400, "/.%2e/outside.txt": 400,
            "/..%5coutside.txt": 400, "/..\\outside.txt": 400, "/a.txt%00.html": 400, "/a%0a.txt": 400,
            "/./a.txt": 400,
            "/out.txt": 403, "/outdir/x.txt": 403, "/outdir/": 403, "/in.txt": 403,   # links: never followed
            "/.secret": 404, "/sub/.hidden/x": 404, "/%2esecret": 404,               # dotfiles
        }
        for path, want in refused.items():
            st, _, body = get(s, path)
            self.assertEqual(st, want, path)
            self.assertNotIn(b"OUTSIDE", body, path)
        # absolute-form and asterisk targets aren't paths here
        self.assertEqual(get(s, "http://127.0.0.1/../outside.txt", bare=True)[0], 400)
        self.assertEqual(raw(port, b"OPTIONS * HTTP/1.0\r\n\r\n")[0], 405)
        # an absolute path is relative to the root (never the file system's /)
        with open(os.path.join(self.root, "etc"), "w") as f:
            f.write("not /etc")
        self.assertEqual(get(s, "//etc")[2], b"not /etc")
        self.assertEqual(get(s, "/etc/passwd")[0], 404)
        # a link swapped in for a folder after start: still never followed
        os.rename(os.path.join(self.root, "sub"), os.path.join(self.root, "sub-real"))
        os.symlink(os.path.join(self.d, "outdir"), os.path.join(self.root, "sub"))
        self.assertEqual(get(s, "/sub/x.txt")[0], 403)

    def test_grovys_own_folders_are_never_served(self):
        state = os.path.realpath(os.environ["GROVY_STATE_DIR"])
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "token-test"), "w") as f:
            f.write("SECRET")
        parent, name = os.path.split(state)
        # anyone else can't serve a folder holding them at all (TestTreesAndOwnFolders); you can, and even then
        # they are hidden
        self.assertEqual(self.err("http.server.new", {"root": parent}).code, "denied")
        s = self.start(U, root=parent, listing=True)
        self.assertEqual(get(s, f"/{name}/token-test")[0], 404)
        self.assertNotIn(f'href="{name}/"'.encode(), get(s, "/")[2])
        e = self.err("http.server.new", {"root": state}, U)
        self.assertEqual(e.code, "invalid")
        self.assertIn("grovy's own folder", e.message)
        os.makedirs(os.path.join(state, "plugins"), exist_ok=True)
        self.assertEqual(self.err("http.server.new", {"root": os.path.join(state, "plugins")}, U).code, "invalid")
        self.assertEqual(self.err("http.server.new", {"root": state}).code, "denied")

    def test_listing_off_and_on_and_index(self):
        s = self.start()
        self.assertEqual(get(s, "/")[0], 404)
        st, h, _ = get(s, "/sub")
        self.assertEqual((st, h["location"]), (301, cap(s) + "/sub/"))
        # a folder URL starting with // redirects within the site, never to a host
        os.makedirs(os.path.join(self.root, "evil.com"))
        self.assertEqual(get(s, "//evil.com")[1]["location"], cap(s) + "/evil.com/")
        s2 = self.start(listing=True)
        st, h, body = get(s2, "/")
        self.assertEqual((st, h["content-type"]), (200, "text/html; charset=utf-8"))
        self.assertIn(b'<a href="a.txt">a.txt</a>', body)
        self.assertIn(b'<a href="sub/">sub/</a>', body)
        self.assertIn(b"&lt;odd &amp; name&gt;.txt", body)   # escaped
        self.assertIn(b'href="%3Codd%20%26%20name%3E.txt"', body)
        self.assertNotIn(b"<odd", body)
        for hidden in (b".secret", b"out.txt", b"in.txt", b"outdir"):
            self.assertNotIn(hidden, body)
        with open(os.path.join(self.root, "sub", "index.html"), "w") as f:
            f.write("INDEX")
        self.assertEqual(get(s, "/sub/")[2], b"INDEX")    # served even with listing off
        self.assertEqual(get(s2, "/sub/")[2], b"INDEX")

    def test_schema_bind_and_what_is_refused_before_starting(self):
        self.assertEqual(self.err("http.server.new", {}).code, "invalid")
        self.assertEqual(self.err("http.server.new", {"root": self.d + "/nope"}).code, "not_found")
        self.assertEqual(self.err("http.server.new", {"root": self.root + "/a.txt"}).code, "invalid")
        self.assertEqual(self.err("http.server.new", {"root": self.root, "port": 70000}).code, "invalid")
        # bind is yours alone: anyone else serves on loopback, and can't name an address at all
        for c in (L, S("a")):
            for b in ("0.0.0.0", "127.0.0.1"):
                e = self.err("http.server.new", {"root": self.root, "bind": b}, c)
                self.assertEqual(e.code, "denied")
        d = self.call("command.get", {"name": "http.server.new"})
        self.assertEqual(d["user_only_args"], ["bind"])
        self.assertEqual(d["args"]["properties"]["root"]["$ref"], "grovy:path")
        self.assertEqual(self.err("http.server.new", {"root": self.root, "bind": "localhost"}, U).code, "invalid")
        self.assertEqual(self.err("http.server.new", {"root": self.root, "bind": "192.0.2.1"}, U).code, "invalid")
        s = self.start(U, bind="127.0.0.1")
        self.assertEqual(get(s, "/a.txt")[2], b"alpha")
        # relative roots are the caller's
        r = self.call("http.server.new", {"root": "site"}, registry.Caller("local", cwd=self.d))
        self.servers.append(r["server"])
        self.assertEqual(self.call("http.server.get", {"server": r["server"]})["root"], self.root)

    def test_port_conflict(self):
        held = socket.socket()
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        self.addCleanup(held.close)
        port = held.getsockname()[1]
        e = self.err("http.server.new", {"root": self.root, "port": port})
        self.assertEqual((e.code, e.data), ("conflict", {"address": "127.0.0.1", "port": port}))
        s = self.start()
        e = self.err("http.server.new", {"root": self.root, "port": s["port"]})
        self.assertEqual(e.code, "conflict")
        self.assertEqual(self.call("http.server.list", {"where": '_.state != "stopped"'})[0]["server"], s["server"])
        self.assertEqual(len(self.call("http.server.list")), 1)   # a refused one leaves nothing behind

    def test_ipv6_loopback(self):
        if not socket.has_ipv6:
            self.skipTest("no IPv6")
        try:
            s = self.start(U, bind="::1")
        except registry.CmdError as e:
            self.skipTest(f"no ::1 here ({e.message})")
        self.assertRegex(s["url"], rf"\Ahttp://\[::1\]:{s['port']}/[0-9a-f]{{32}}/\Z")
        self.assertEqual(get(s, "/a.txt", host="::1")[2], b"alpha")

    def test_the_grants_decide_and_revoking_stops_it(self):
        write_grants({"deny": [f"http.server.new({self.d}/**)"]})
        self.assertEqual(self.err("http.server.new", {"root": self.root}).code, "denied")
        write_grants({"ask": ["http.server.new"]})   # it makes handles: an ask can't cover it
        self.assertEqual(self.err("http.server.new", {"root": self.root}).code, "denied")
        drop_grants()
        s = self.start(S("a"))
        self.assertEqual(get(s, "/a.txt")[0], 200)
        self.reg.stop()
        write_grants({"sessions": {"a": {"deny": [f"http.server.new({self.root})"]}}})
        self.reg.start()
        self.assertEqual(get(s, "/a.txt")[0], 403)   # at once, before the next periodic check
        rec = until(lambda: (lambda r: r if r["state"] == "failed" else None)(
            self.call("http.server.get", {"server": s["server"]}, U)))
        self.assertIn("no longer allowed", rec["error"]["message"])
        until(lambda: port_free(s["port"]))

    def test_only_the_owner_and_you_see_it(self):
        s = self.start(S("a"))
        self.assertEqual(self.err("http.server.get", {"server": s["server"]}, S("b")).code, "not_found")
        self.assertEqual(self.err("http.server.stop", {"server": s["server"]}, S("b")).code, "not_found")
        self.assertEqual(self.call("http.server.list", {}, S("b")), [])
        self.assertEqual(len(self.call("http.server.list", {}, S("a"))), 1)
        self.assertEqual(self.call("http.server.get", {"server": s["server"]}, U)["who"], "session a")
        self.assertEqual(self.call("http.server.stop", {"server": s["server"]}, U)["state"], "stopped")


class TestTreesAndOwnFolders(HttpCase):
    """A server's root is a folder and everything below it (review: with a deny on ROOT/sub/**, GET /sub/b.css was
    served), and grovy's own folders are never a root for anyone but you, nor anything holding them."""

    def test_a_deny_below_the_root_refuses_it_and_revoking_stops_it(self):
        write_grants({"deny": [f"*({self.root}/sub/**)"]})
        self.assertEqual(self.err("files.get", {"path": self.root + "/sub/b.css"}, S("a")).code, "denied")
        e = self.err("http.server.new", {"root": self.root}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertIn("inside it", e.message)
        drop_grants()
        s = self.start(S("a"))
        self.assertEqual(get(s, "/sub/b.css")[0], 200)
        write_grants({"deny": [f"*({self.root}/sub/**)"]})
        self.assertEqual(get(s, "/sub/b.css")[0], 403)   # at once, before the next periodic check
        rec = until(lambda: (lambda r: r if r["state"] == "failed" else None)(
            self.call("http.server.get", {"server": s["server"]}, U)))
        self.assertIn("no longer allowed", rec["error"]["message"])
        until(lambda: port_free(s["port"]))
        mine = self.start(U)   # you: never refused
        self.assertEqual(get(mine, "/a.txt")[0], 200)

    def test_grovys_own_folders_are_never_a_root(self):
        cfg = os.path.realpath(core.config_dir())
        os.makedirs(cfg, exist_ok=True)
        for root in (cfg, os.path.realpath(core.state_dir()), os.path.dirname(cfg)):
            for caller in (L, S("a")):
                e = self.err("http.server.new", {"root": root}, caller)
                self.assertEqual(e.code, "denied", (root, caller.principal))
                self.assertIn("grovy's", e.message)


class TestLimits(HttpCase):
    def test_a_slow_head_is_cut_and_connections_are_capped(self):
        with mock.patch.object(self.mod, "HEAD_TIME", 0.5), mock.patch.object(self.mod, "CONN_MAX", 2):
            s = self.start()
            slow1 = socket.create_connection(("127.0.0.1", s["port"]))
            slow1.sendall(b"GET /a.txt HTTP/1.0\r\n")   # ...and never the rest
            slow2 = socket.create_connection(("127.0.0.1", s["port"]))
            self.addCleanup(slow1.close)
            self.addCleanup(slow2.close)
            until(lambda: self.call("http.server.get", {"server": s["server"]})["connections"] == 2)
            self.assertEqual(get(s, "/a.txt")[0], 503)   # a third: refused at once
            t0 = time.monotonic()
            slow1.settimeout(5)
            self.assertEqual(slow1.recv(100), b"")   # cut at HEAD_TIME
            self.assertLess(time.monotonic() - t0, 3)
            until(lambda: self.call("http.server.get", {"server": s["server"]})["connections"] == 0)
            self.assertEqual(get(s, "/a.txt")[2], b"alpha")

    def test_a_long_request_line_is_refused(self):
        s = self.start()
        self.assertEqual(get(s, "/" + "a" * 9000)[0], 414)

    def test_stop_cuts_a_download_in_progress(self):
        with open(os.path.join(self.root, "big"), "wb") as f:
            f.write(os.urandom(32 << 20))
        s = self.start()
        c = socket.create_connection(("127.0.0.1", s["port"]))
        self.addCleanup(c.close)
        c.sendall(f"GET {cap(s)}/big HTTP/1.0\r\n\r\n".encode())
        c.recv(1000)   # started; we read no more (the server blocks writing)
        self.assertEqual(self.call("http.server.stop", {"server": s["server"]})["state"], "stopped")
        self.assertTrue(port_free(s["port"]))
        c.settimeout(10)
        got = 0
        while True:
            try:
                b = c.recv(1 << 20)
            except OSError:
                break
            if not b:
                break
            got += len(b)
        self.assertLess(got, 32 << 20)


class TestReviewFixes(HttpCase):
    """Regressions from the adversarial review of phase 6."""

    def test_every_request_needs_the_servers_secret(self):
        s = self.start()
        other = self.start()
        secret = cap(s)[1:]
        self.assertEqual(get(s, "/a.txt", bare=True)[0], 404)                  # no secret: never the file
        self.assertEqual(get(s, "/" + "0" * 32 + "/a.txt", bare=True)[0], 404)  # a wrong one of the same length
        self.assertEqual(get(s, cap(other) + "/a.txt", bare=True)[0], 404)      # another server's
        self.assertEqual(get(s, "/" + secret[:-1] + "/a.txt", bare=True)[0], 404)
        self.assertEqual(get(s, "/", bare=True)[0], 404)
        st, h, _ = get(s, "/" + secret, bare=True)
        self.assertEqual((st, h["location"]), (301, "/" + secret + "/"))
        self.assertEqual(get(s, "/a.txt")[2], b"alpha")
        until(lambda: len(self.log(s)) == 7)
        self.assertEqual([x["path"] for x in self.log(s)][:5], ["(without the server's secret)"] * 5)
        self.assertNotIn(secret, json.dumps(self.log(s)))   # the log never repeats it
        self.assertNotEqual(cap(s), cap(other))

    def test_a_host_that_isnt_this_machine_is_refused(self):
        s = self.start()
        port = s["port"]
        for h in ("evil.example", f"evil.example:{port}", "127.0.0.1.nip.io", f"127.0.0.1:{port + 1}", "[::1]x"):
            self.assertEqual(get(s, "/a.txt", header=h)[0], 400, h)
        for h in (f"127.0.0.1:{port}", "127.0.0.1", f"localhost:{port}", "LOCALHOST", f"[::1]:{port}", "10.1.2.3"):
            self.assertEqual(get(s, "/a.txt", header=h)[0], 200, h)

    def test_listings_at_once_are_whole(self):
        for i in range(1500):   # long names: several getdents calls per listing (where a shared offset shows)
            open(os.path.join(self.root, f"{i:04d}" + "x" * 150), "w").close()
        s = self.start(listing=True)
        with mock.patch.object(self.mod, "CONN_MAX", 64):
            out, errs = [], []

            def one():
                try:
                    out.append(get(s, "/")[2].count(b"<li>"))
                except Exception as e:   # noqa: BLE001
                    errs.append(e)
            for _ in range(3):
                ts = [threading.Thread(target=one) for _ in range(16)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(60)
        self.assertEqual(errs, [])
        self.assertEqual(out, [1504] * 48)   # 1500 files, a.txt, page.html, sub/, the odd name: every time

    def test_owners_other_than_you_are_capped_and_you_never_are(self):
        with mock.patch.object(self.mod, "OWNER_MAX", 2), mock.patch.object(self.mod, "SERVERS_MAX", 3):
            self.start(S("a"))
            self.start(S("a"))
            e = self.err("http.server.new", {"root": self.root}, S("a"))
            self.assertEqual(e.code, "unavailable")
            self.start(S("b"))
            self.assertEqual(self.err("http.server.new", {"root": self.root}, L).code, "unavailable")   # all taken
            for _ in range(3):
                self.start(U)   # yours: never counted, never refused
            for x in self.call("http.server.list", {"where": '_.who == "session a"'}, U):
                self.call("http.server.stop", {"server": x["server"]}, U)
            self.start(S("a"))   # slots given back on stop

    def test_a_slow_reader_that_keeps_reading_is_served_whole(self):
        size = 1 << 20
        with open(os.path.join(self.root, "big"), "wb") as f:
            f.write(os.urandom(size))
        real_bind = self.mod.Server.server_bind

        def small_buffers(srv):   # (connections inherit it: the kernel can't absorb what the client hasn't read)
            srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
            return real_bind(srv)
        with mock.patch.object(self.mod, "IO_TIME", 0.6), mock.patch.object(self.mod.Server, "server_bind",
                                                                           small_buffers):
            s = self.start()
            c = socket.socket()
            c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            c.connect(("127.0.0.1", s["port"]))
            self.addCleanup(c.close)
            c.settimeout(10)
            c.sendall(f"GET {cap(s)}/big HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
            got, done = b"", False
            while not done:   # ~32 KB every 0.2 s: slower than 256 KB per 0.6 s, faster than 16 KB per 0.6 s
                want = len(got) + 32 * 1024
                while len(got) < want:
                    b = c.recv(32 * 1024)
                    if not b:
                        done = True
                        break
                    got += b
                time.sleep(0.2)
        self.assertEqual(len(got.partition(b"\r\n\r\n")[2]), size)

    def test_a_failing_progress_save_never_leaks_a_connection_slot(self):
        from grovylib import jobs
        s = self.start()
        with mock.patch.object(self.mod, "CONN_MAX", 3), \
                mock.patch.object(jobs.Ctx, "progress", side_effect=OSError("disk full")):
            for _ in range(8):
                self.assertEqual(get(s, "/a.txt")[0], 200)

    def test_a_listing_skips_unfetchable_names_and_stats_only_what_it_shows(self):
        for n in ("cr\rname", "lf\nname", "back\\slash", "tab\tname"):
            open(os.path.join(self.root, "sub", n), "w").close()
        for i in range(20):
            open(os.path.join(self.root, "sub", f"z{i:02d}"), "w").close()
        s = self.start(listing=True)
        body = get(s, "/sub/")[2]
        for frag in (b"cr", b"lf", b"back", b"tab"):
            self.assertNotIn(frag, body)
        real, seen = os.stat, []

        def counting(p, *a, **k):
            if isinstance(p, str) and p.startswith("z"):
                seen.append(p)
            return real(p, *a, **k)
        with mock.patch.object(self.mod, "LIST_MAX", 3), mock.patch.object(os, "stat", counting):
            body = get(s, "/sub/")[2]
        self.assertEqual(body.count(b"<li><a"), 3)
        self.assertIn(b"more names not shown", body)
        self.assertLessEqual(len(seen), 3)


class TestJobPublishOrder(HttpCase):
    def test_an_older_view_never_lands_in_the_cell_after_a_newer_one(self):
        from grovylib import jobs as jobs_mod
        api = self.host.apis["http"]
        go = threading.Event()
        self.addCleanup(go.set)
        own = tempfile.mkdtemp(dir=TMP)   # (its own jobs.json: never the http plugin's)
        with mock.patch.object(api, "data_dir", lambda: own):
            js = jobs_mod.Jobs(api, "ordtest", lambda ctx: go.wait(20))
        call = mock.Mock(spec=plugins.PluginCall)
        call.caller, call.name, call.resources = L, "http.server.new", [("grovy:path", self.root)]
        got = js.new(call, {})
        j = js.jobs[got["ordtest"]]
        cell = js.live[j["id"]]["cell"]
        real = cell.set
        slow = threading.Event()

        def set_(value):
            if (value.get("x") == 1):
                slow.set()
                time.sleep(0.4)   # an older view, delayed between being taken and being set
            return real(value)
        cell.set = set_
        j["progress"] = {"x": 1}
        t = threading.Thread(target=js._tell, args=(j, True))
        t.start()
        self.assertTrue(slow.wait(5))
        j["progress"] = {"x": 2}
        js._tell(j, final=True)
        t.join(5)
        self.assertEqual(self.store.objects.get(got["state"]["$watch"])["value"]["x"], 2)
        go.set()   # (the job ends, its last save done, before the test's folders go)
        until(lambda: j["state"] == "done" and not [x for x in threading.enumerate()
                                                    if x.name == "grovy-ordtest-" + j["id"]])


class TestWatchAndRules(HttpCase):
    def test_a_watch_hears_each_state(self):
        s = self.call("http.server.new", {"root": self.root})
        self.servers.append(s["server"])
        sub = self.store.objects.subscribe(L, handle=s["state"]["$watch"])
        self.addCleanup(sub.close)
        seen = []

        def state():
            m = sub.next(5)
            if m and isinstance(m.get("value"), dict):
                st = m["value"]["state"]
                if not seen or seen[-1] != st:
                    seen.append(st)
            return seen and seen[-1]
        until(lambda: state() == "serving")
        get(s, "/a.txt")
        self.call("http.server.stop", {"server": s["server"]})
        until(lambda: state() == "stopped")
        self.assertEqual(seen[-2:], ["serving", "stopped"])
        self.assertIn(seen[0], ("starting", "serving"))

    def test_a_rule_observes_it_stopping(self):
        rs = rules.Rules(self.store)
        self.store.rules = rs
        rs.start()
        self.addCleanup(rs.stop)
        s = self.start(S("a"))
        r = self.call("rule.new", {"watch": dict(s["watch"], map="_.state"),
                                   "fn": 's => s == "stopped" ? [{cmd: "notification.new", '
                                         'args: {text: "server stopped"}}] : []'}, S("a"))
        until(lambda: self.call("rule.get", {"rule": r["id"]}, U)["evaluations"] >= 1)

        def mine():
            return [x for x in self.call("notification.list", {}, U)["records"] if "server stopped" in x["text"]]
        self.assertEqual(mine(), [])
        self.call("http.server.stop", {"server": s["server"]}, S("a"))
        until(mine)


class TestRestart(HttpCase):
    def test_serving_becomes_interrupted_and_the_port_is_released(self):
        s = self.start()
        self.assertEqual(get(s, "/a.txt")[0], 200)
        # grovyd stops here: the plugin goes (as with the process), and starts again on the same folder
        self.host.unload("http")
        until(lambda: port_free(s["port"]))
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st.reconcile()
        load_builtins(st, self.dir)
        self.store = st
        rec = self.call("http.server.get", {"server": s["server"]})
        self.assertEqual(rec["state"], "interrupted")
        self.assertIn("interrupted", rec["error"]["message"])
        self.assertEqual(self.call("promise.get", {"promise": s["result"]["$promise"]})["state"], "rejected")
        self.assertEqual(self.err("http.server.stop", {"server": s["server"]}).code, "conflict")
        # never restarted on its own; the same port can be served again
        self.assertTrue(port_free(s["port"]))
        s2 = self.start(port=s["port"])
        self.assertEqual(get(s2, "/a.txt")[2], b"alpha")


class TestOverTheSocket(unittest.TestCase):
    """A session starts a server and goes away: it keeps serving, on grovyd's own thread."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1}})
        self.reg.start()
        self.addCleanup(self.reg.stop)
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a, **k: None)
        self.store.panes = __import__("grovylib.identity", fromlist=["x"]).Panes(self.sdir, lambda: {})
        load_builtins(self.store, self.sdir)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
            self.store.socks = grovyd.SessionSocks(self.main, core.session_sock_dir())
        self.main.store, self.main.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.store.reconcile()
        self.addCleanup(self.stop)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(os.path.join(self.d, "f.txt"), "w") as f:
            f.write("still here")

    def stop(self):
        self.store.socks.close_all()
        self.main.shutdown()
        self.main.server_close()

    def test_the_caller_disconnecting_leaves_it_serving(self):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(10)
            s.connect(self.store.socks.path("a"))
            s.sendall(json.dumps({"type": "cmd", "name": "http.server.new", "args": {"root": self.d}}).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                data += s.recv(65536)
            srv = json.loads(data)["result"]
            s.close()
        A = registry.Caller("session", "a")
        self.addCleanup(lambda: self.store.registry.call(self.store, "http.server.stop", {"server": srv["server"]}, A))
        time.sleep(0.5)
        self.assertEqual(get(srv, "/f.txt")[2], b"still here")
        rec = self.store.registry.call(self.store, "http.server.get", {"server": srv["server"]}, A)
        self.assertEqual(rec["state"], "serving")


@slow
class TestServerOnAPeer(unittest.TestCase):
    """`--machine pc`: the server runs on pc, its folder there; its handles come back proxied by the hub."""

    def setUp(self):
        import test_peers
        drop_grants()
        self.addCleanup(drop_grants)
        self.case = test_peers.TestPeerCommands("test_machine_lists_that_machines_own")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.addCleanup(self.case.tearDown)
        load_builtins(self.case.peer, self.case.peer.dir)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(self.d + "/f.txt", "w") as f:
            f.write("remote bytes")

    def test_serves_there_and_is_watchable_and_stoppable_from_the_hub(self):
        c = self.case
        self.assertIsNone(c.hub.registry.get("http.server.new"))   # the hub has no such command: pc's runs it
        s = c.call("http.server.new", {"root": self.d}, machine="pc")

        def stop():
            try:
                c.call("http.server.stop", {"server": s["server"]}, machine="pc")
            except registry.CmdError:
                pass
        self.addCleanup(stop)
        until(lambda: c.call("http.server.get", {"server": s["server"]}, machine="pc")["state"] == "serving")
        self.assertEqual(get(s, "/f.txt")[2], b"remote bytes")
        sub = c.hub.objects.subscribe(U, handle=s["state"]["$watch"])
        self.addCleanup(sub.close)
        until(lambda: (sub.next(5) or {}).get("value", {}).get("served") == 1)
        log = until(lambda: base64.b64decode(c.call("stream.get", {"stream": s["requests"]["$stream"]})["data"]))
        self.assertIn(b'"/f.txt"', log)
        self.assertEqual(c.call("http.server.stop", {"server": s["server"]}, machine="pc")["state"], "stopped")
        self.assertTrue(port_free(s["port"]))


if __name__ == "__main__":
    unittest.main()
