"""Split out of the old test_grovy.py: the HTTP/SSE server, TLS, tmux integration. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = mock.patch.object(sessions, "registry", lambda: {})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        cls.store.reconcile()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, ""
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.reg.stop()

    def req(self, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_index_headers(self):
        code, body, h = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn("sha256-", h["Content-Security-Policy"])
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertNotIn("Access-Control-Allow-Origin", h)

    def test_gzip_when_the_browser_takes_it(self):
        import gzip
        code, plain, h = self.req("/")   # urllib asks for identity
        self.assertIsNone(h["Content-Encoding"])
        self.assertEqual(h["Vary"], "Accept-Encoding")
        code, packed, h = self.req("/", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual((code, h["Content-Encoding"], h["Vary"]), (200, "gzip", "Accept-Encoding"))
        self.assertEqual(int(h["Content-Length"]), len(packed))
        self.assertLess(len(packed), len(plain) / 2)
        self.assertEqual(gzip.decompress(packed), plain)
        for refused in ("gzip;q=0", "gzip; q=0.0, *", "br", ""):
            self.assertEqual(self.req("/", headers={"Accept-Encoding": refused})[1], plain, refused)

    def test_gzip_json_but_not_small_answers_or_pictures(self):
        import gzip
        gz = {"Accept-Encoding": "gzip"}
        with mock.patch.object(self.store, "list_sessions", lambda: [{"name": "é" * 3000}]):
            code, body, h = self.req("/api/sessions", headers=gz)
        self.assertEqual(h["Content-Encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(body))["sessions"], [{"name": "é" * 3000}])
        code, body, h = self.req("/api/nothing-here", headers=gz)
        self.assertEqual((code, h["Content-Encoding"], h["Vary"]), (404, None, None))
        self.assertIn("error", json.loads(body))
        png = next(n for n, c in grovyd.ASSETS.items() if c == "image/png")
        self.assertIsNone(self.req("/assets/" + png, headers=gz)[2]["Content-Encoding"])
        self.httpd.token = "s3cret"
        try:   # the token is never compressed
            code, body, h = self.req("/api/login-link", {}, headers={**gz, "Cookie": "grovy_token=s3cret"})
            self.assertEqual((json.loads(body)["token"], h["Content-Encoding"]), ("s3cret", None))
        finally:
            self.httpd.token = ""

    def test_gzipped_index_is_kept_until_the_page_changes(self):
        import gzip
        old = self.httpd.page
        self.addCleanup(setattr, self.httpd, "page", old)
        self.httpd.page_gz = (None, b"")
        with mock.patch.object(grovyd.gzip, "compress", wraps=gzip.compress) as made:
            for _ in range(3):
                self.assertEqual(self.req("/", headers={"Accept-Encoding": "gzip"})[2]["Content-Encoding"], "gzip")
        self.assertEqual(made.call_count, 1)
        new = b"<p>new</p>" * 500
        self.httpd.page = (new, old[1])
        self.assertEqual(gzip.decompress(self.httpd.gzipped(new)), new)

    def test_takes_gzip(self):
        for header, want in (("gzip", True), ("GZIP;q=0.5", True), ("br, *", True), ("*;q=0", False), ("gzip;q=0, *", False),
                             ("*;q=0, gzip", True), ("gzip;q=x", False), ("identity", False), (None, False)):
            self.assertEqual(grovyd.takes_gzip(header), want, header)

    def test_new_session_kind_is_sdk_unless_told(self):
        """POST /api/sessions: no `kind` is an SDK session, "tui" a terminal one, anything else a 400."""
        kinds = []
        lc = mock.Mock()
        lc.trusted_projects.return_value = ["/ok"]
        lc.start.side_effect = lambda n, p, e, kind=None: kinds.append(kind)
        with mock.patch.object(self.store, "lifecycle", lc):
            for body, want in (({}, 200), ({"kind": "sdk"}, 200), ({"kind": "tui"}, 200), ({"kind": None}, 200),
                               ({"kind": "x"}, 400), ({"kind": ["sdk"]}, 400), ({"kind": ""}, 400)):
                code, raw, _ = self.req("/api/sessions", {"name": "k" + str(len(kinds)) + "x", "path": "/ok", **body}, {"X-Grovy": "1"})
                self.assertEqual(code, want, (body, raw))
        self.assertEqual(kinds, ["sdk", "sdk", "tui", "sdk"])

    def test_an_untrusted_folder_is_answered_with_a_code_the_page_can_ask_about(self):
        why = sessions.Untrusted("not trusted")
        why.folder = "/ok"
        with mock.patch.object(self.store, "create", return_value=(428, why)) as create:
            code, raw, _ = self.req("/api/sessions", {"name": "x", "path": "/ok", "profile": "work", "trust": "/ok"}, {"X-Grovy": "1"})
        self.assertEqual((code, json.loads(raw)), (428, {"error": "not trusted", "code": "untrusted", "folder": "/ok"}))
        self.assertEqual(create.call_args.kwargs["trust"], "/ok")
        with mock.patch.object(self.store, "resume", return_value=(428, why)) as resume:
            code, raw, _ = self.req("/api/sessions/a/resume", {"trust": "/ok"}, {"X-Grovy": "1"})
        self.assertEqual((code, json.loads(raw)["folder"], resume.call_args.kwargs), (428, "/ok", {"trust": "/ok"}))

    def test_session_have_gets_only_what_changed(self):
        """?have=TAG: changed items, all ids in order, and a new tag; whole without a known tag, untouched without have."""
        st = self.store
        st.ingest("a", ev("UserPromptSubmit", prompt="one"))
        st.live_update("a", "card", {"type": "stats", "items": []})
        get = lambda q="": json.loads(self.req("/api/sessions/a" + q)[1])
        plain = get()
        self.assertEqual({"tag", "delta"} & set(plain), set())
        full = get("?have=")
        self.assertNotIn("delta", full)
        self.assertEqual((full["events"], full["prompts"]), (plain["events"], plain["prompts"]))
        same = get("?have=" + full["tag"])
        self.assertEqual((same["events"], same["prompts"], same["tag"]), ([], [], full["tag"]))
        self.assertEqual(same["delta"]["events"], [e["id"] for e in full["events"]])
        self.assertEqual(same["session"]["name"], "a")
        st.live_update("a", "card", {"type": "stats", "items": [{"label": "x", "value": "1"}]})   # same id, in place
        d = get("?have=" + full["tag"])
        self.assertEqual([(e["type"], e["data"]["rev"]) for e in d["events"]], [("Live", 2)])
        self.assertEqual(d["delta"]["events"], same["delta"]["events"])
        self.assertNotEqual(d["tag"], full["tag"])
        for unknown in ("nope", "%00", full["tag"] + "x"):
            whole = get("?have=" + unknown)
            self.assertNotIn("delta", whole)
            self.assertEqual(whole["events"], get()["events"])

    def test_login_cookie_is_lax_not_strict(self):
        """Regression: scanning the setup QR (or opening the link from any other app) is an externally-initiated
        navigation, and a SameSite=Strict cookie is withheld on it. The browser followed the /?token= redirect to
        "/" without the cookie and showed "login needed". The login cookie must be Lax so it rides that navigation."""
        import http.client
        with mock.patch.object(self.httpd, "token", "s" * 32):
            c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
            try:
                c.request("GET", "/?token=" + "s" * 32)   # raw: don't follow the redirect, inspect its Set-Cookie
                r = c.getresponse()
                r.read()
            finally:
                c.close()
            self.assertEqual(r.status, 303)
            cookie = r.getheader("Set-Cookie") or ""
            self.assertIn("SameSite=Lax", cookie)
            self.assertNotIn("Strict", cookie)
            self.assertIn("HttpOnly", cookie)

    def test_server_time_for_clock_offset(self):
        """Regression: the phone's clock ran behind the server's, so the typing timer showed "-1:-1"."""
        for path in ("/api/sessions", "/api/sessions/a"):
            code, body, _ = self.req(path)
            self.assertEqual(code, 200)
            self.assertAlmostEqual(json.loads(body)["now"], time.time(), delta=5)

    def test_page_is_sandboxed(self):
        _, p = self.store.publish_page("a", "r", "T", "<!doctype html><script>1</script>")
        code, body, h = self.req("/p/" + p["id"])
        self.assertEqual(code, 200)
        csp = h["Content-Security-Policy"]
        self.assertTrue(csp.startswith("sandbox allow-scripts"))
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("img-src data: blob:;", csp)
        self.assertEqual(h["X-Frame-Options"], "SAMEORIGIN")
        self.assertTrue(body.startswith(b"<!doctype html>" + pages.PAGE_BRIDGE))
        self.assertIn("frame-src 'self'", self.req("/")[2]["Content-Security-Policy"])
        self.assertEqual([x["id"] for x in json.loads(self.req("/api/pages")[1])["pages"]], [p["id"]])
        self.assertEqual(self.req("/p/" + "0" * 32)[0], 404)
        self.assertEqual(self.req("/p/../state.json")[0], 404)
        self.assertEqual(self.req(f"/api/pages/{p['id']}/delete", {})[0], 200)
        self.assertEqual(self.req("/p/" + p["id"])[0], 404)

    def test_shared_page_link(self):
        _, p = self.store.publish_page("a", "shr", "T", "<!doctype html><p>hi")
        code, res = self.store.share_page(p["id"], True)
        tok = res["share"]
        self.assertRegex(tok, r"^[0-9a-f]{32}$")
        self.assertNotEqual(tok, p["id"])
        with mock.patch.object(self.httpd, "token", "secret"):
            self.assertEqual(self.req("/p/" + p["id"])[0], 401)             # the normal route still needs the token
            code, body, h = self.req("/s/" + tok)                           # the share link doesn't
            self.assertEqual(code, 200)
            self.assertEqual(body, b"<!doctype html><p>hi")                 # no grovy bridge on public copies
            self.assertTrue(h["Content-Security-Policy"].startswith("sandbox allow-scripts"))
            self.assertEqual(h["Referrer-Policy"], "no-referrer")
            self.assertEqual(self.req("/s/" + "0" * 32)[0], 404)
            self.assertEqual(self.req("/api/pages")[0], 401)                # grants nothing else
            self.store.publish_page("a", "shr", "T", "v2")                  # republish keeps the link
            self.assertEqual(self.req("/s/" + tok)[1], b"v2")
            self.store.share_page(p["id"], False)
            self.assertEqual(self.req("/s/" + tok)[0], 404)                 # revoked
            self.assertNotEqual(self.store.share_page(p["id"], True)[1]["share"], tok)   # new link
        self.assertEqual(self.req(f"/api/pages/{p['id']}/share", {"shared": "yes"})[0], 400)
        self.assertEqual(self.req(f"/api/pages/{p['id']}/share", {"shared": False})[0], 200)

    def upload(self, name, data, filename="x.txt", ctype="application/octet-stream"):
        return self.req(f"/api/sessions/{name}/attachments", raw=data,
                        headers={"Content-Type": ctype, "X-Filename": urllib.parse.quote(filename)})

    def test_attachment_upload(self):
        top = os.path.join(tempfile.mkdtemp(dir=TMP), "grovy-u", "attachments")
        with mock.patch.object(core, "attachments_dir", lambda: top):
            code, body, _ = self.upload("a", b"\x89PNG data", "../My photo (1).png")
            self.assertEqual(code, 200, body)
            res = json.loads(body)
            self.assertEqual(os.path.dirname(res["path"]), os.path.join(top, "a"))
            self.assertTrue(os.path.basename(res["path"]).endswith("-My_photo_1_.png"))
            self.assertEqual(res["size"], 9)
            with open(res["path"], "rb") as f:
                self.assertEqual(f.read(), b"\x89PNG data")
            self.assertEqual(os.stat(res["path"]).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(os.path.dirname(top)).st_mode & 0o777, 0o700)
            self.assertEqual(self.upload("a", b"x", ctype="application/json")[0], 415)
            self.assertEqual(self.upload("nope", b"x")[0], 404)
            self.assertEqual(self.upload("a", b"")[0], 400)
            with mock.patch.object(uploads, "MAX_UPLOAD", 4):
                self.assertEqual(self.upload("a", b"12345")[0], 413)
            with mock.patch.object(self.httpd, "token", "secret"):
                self.assertEqual(self.upload("a", b"x")[0], 401)
        self.assertEqual(sorted(os.listdir(os.path.join(top, "a"))), [os.path.basename(res["path"])])

    def test_restart_from_the_page(self):
        """The palette's "Restart grovy": refused while the code on disk doesn't load (a broken checkout would take
        grovy down), else answered first and then the daemon re-executes itself with its own arguments."""
        with mock.patch.object(grovyd, "code_loads", return_value="SyntaxError: bad"), \
             mock.patch.object(grovyd, "restart_in_place") as again:
            code, body, _ = self.req("/api/restart", {})
            self.assertEqual(code, 409, body)
            self.assertIn("SyntaxError: bad", json.loads(body)["error"])
            again.assert_not_called()
        with mock.patch.object(grovyd, "code_loads", return_value=None), \
             mock.patch.object(grovyd, "restart_in_place") as again:
            self.assertEqual(self.req("/api/restart", {})[0], 200)
            again.assert_called_once_with(self.httpd)
        with mock.patch.object(self.httpd, "token", "secret"):
            self.assertEqual(self.req("/api/restart", {})[0], 401)

    def test_restart_execs_itself_under_the_store_lock(self):
        held, done = [], threading.Event()
        def execv(path, argv):
            held.append((path, argv, self.store.lock._is_owned() if hasattr(self.store.lock, "_is_owned") else None,
                         self.httpd.stopping))
            done.set()
            raise OSError("no exec in a test")
        grovyd.restart_in_place(self.httpd, delay=0, execv=execv)
        self.assertTrue(done.wait(5))
        path, argv, owned, stopping = held[0]
        self.assertEqual(path, sys.executable)
        self.assertEqual(argv, getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv)
        self.assertIn(owned, (True, None))
        self.assertTrue(stopping)
        for _ in range(50):   # a failed exec leaves the old daemon serving
            if not self.httpd.stopping:
                break
            time.sleep(.02)
        self.assertFalse(self.httpd.stopping)

    def test_code_loads(self):
        self.assertIsNone(grovyd.code_loads())   # this checkout
        bad = mock.Mock(returncode=1, stderr="Traceback ...\nSyntaxError: invalid syntax\n", stdout="")
        with mock.patch.object(grovyd.subprocess, "run", return_value=bad):
            self.assertEqual(grovyd.code_loads(), "SyntaxError: invalid syntax")

    def test_report_screenshot(self):
        """Report's picture of the page is saved before its issue session exists, where every session may read it
        (the attachments folder, in ".report", which no session can be named), and only a PNG is taken."""
        top = os.path.join(tempfile.mkdtemp(dir=TMP), "grovy-r", "attachments")
        png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 20000   # more than one read chunk
        shot = lambda data, ctype="application/octet-stream": self.req(   # noqa: E731
            "/api/report/screenshot", raw=data, headers={"Content-Type": ctype})
        with mock.patch.object(core, "attachments_dir", lambda: top):
            code, body, _ = shot(png)
            self.assertEqual(code, 200, body)
            path = json.loads(body)["path"]
            self.assertEqual(os.path.dirname(path), os.path.join(top, ".report"))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), png)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(shot(b"<svg>not a png</svg>")[0], 400)
            self.assertEqual(shot(b"")[0], 400)
            self.assertEqual(shot(png, "application/json")[0], 415)
            with mock.patch.object(self.httpd, "token", "secret"):
                self.assertEqual(shot(png)[0], 401)
        self.assertEqual(os.listdir(os.path.join(top, ".report")), [os.path.basename(path)])

    def test_issue_attachment_upload(self):
        """A New issue's attachment uploads before any session exists (the composer's upload needs one; this one
        doesn't): it lands in a staging bucket of its own, its absolute path is readable (the issue session's Claude
        opens it like any attachment), and it serves back as a thumbnail for the chip on the sheet."""
        top = os.path.join(tempfile.mkdtemp(dir=TMP), "grovy-i", "attachments")
        with mock.patch.object(core, "attachments_dir", lambda: top):
            code, body, _ = self.req("/api/issues/attachments", raw=b"\x89PNG data",
                                     headers={"Content-Type": "application/octet-stream", "X-Filename": urllib.parse.quote("My photo.png")})
            self.assertEqual(code, 200, body)
            res = json.loads(body)
            bucket = os.path.basename(os.path.dirname(res["path"]))
            self.assertTrue(bucket.startswith("issue-") and core.valid_name(bucket), bucket)   # a valid, staged bucket name
            self.assertEqual(os.path.dirname(res["path"]), os.path.join(top, bucket))
            self.assertTrue(os.path.basename(res["path"]).endswith("-My_photo.png"))
            with open(res["path"], "rb") as f:
                self.assertEqual(f.read(), b"\x89PNG data")
            self.assertEqual(os.stat(res["path"]).st_mode & 0o777, 0o600)
            code, served, _ = self.req("/api/attachments/%s/%s" % (bucket, os.path.basename(res["path"])))
            self.assertEqual((code, served), (200, b"\x89PNG data"))   # the chip thumbnail
            self.assertEqual(self.req("/api/issues/attachments", raw=b"x", headers={"Content-Type": "application/json"})[0], 415)
            self.assertEqual(self.req("/api/issues/attachments", raw=b"", headers={"Content-Type": "application/octet-stream"})[0], 400)
            with mock.patch.object(uploads, "MAX_UPLOAD", 4):
                self.assertEqual(self.req("/api/issues/attachments", raw=b"12345",
                                          headers={"Content-Type": "application/octet-stream", "X-Filename": "x"})[0], 413)

    def test_report_screenshot_is_served_to_the_phone(self):
        """The phone shows Report's screenshot inline in the issue it files, so ".report" is served like any
        thumbnail even though it isn't a session name — but only as an attachment, never from the images folder."""
        top = os.path.join(tempfile.mkdtemp(dir=TMP), "grovy-rs", "attachments")
        png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 20000
        with mock.patch.object(core, "attachments_dir", lambda: top):
            path = json.loads(self.req("/api/report/screenshot", raw=png,
                                       headers={"Content-Type": "application/octet-stream"})[1])["path"]
            name = os.path.basename(path)
            code, body, h = self.req("/api/attachments/.report/" + name)
            self.assertEqual((code, body, h["Content-Type"]), (200, png, "image/png"))
            self.assertEqual(self.req("/api/images/.report/" + name)[0], 404)   # screenshots aren't image widgets

    def test_attachment_thumbnails(self):
        top = os.path.join(tempfile.mkdtemp(dir=TMP), "grovy-t", "attachments")
        with mock.patch.object(core, "attachments_dir", lambda: top):
            img = json.loads(self.upload("a", b"\x89PNG", "p.png")[1])["path"]
            txt = json.loads(self.upload("a", b"secret", "notes.txt")[1])["path"]
            code, body, h = self.req("/api/attachments/a/" + os.path.basename(img))
            self.assertEqual((code, body, h["Content-Type"]), (200, b"\x89PNG", "image/png"))
            self.assertEqual(h["Content-Security-Policy"], "default-src 'none'")
            self.assertEqual(self.req("/api/attachments/a/" + os.path.basename(txt))[0], 404)   # images only
            self.assertEqual(self.req("/api/attachments/a/..%2F..%2Fstate.png")[0], 404)
            outside = os.path.join(TMP, "secret.png")
            open(outside, "wb").write(b"no")
            os.symlink(outside, os.path.join(top, "a", "20260101-000000-abcd-link.png"))
            self.assertEqual(self.req("/api/attachments/a/20260101-000000-abcd-link.png")[0], 404)   # no symlinks
            with mock.patch.object(self.httpd, "token", "secret"):
                self.assertEqual(self.req("/api/attachments/a/" + os.path.basename(img))[0], 401)

    def test_image_widget_files(self):
        src = os.path.join(TMP, "plot.png")
        with open(src, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nrest")
        sd = self.store.dir
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": sd, "GROVY_SESSION": "a"}):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(grovy.main(["image", src, "--caption", "Loss"]), 0)
        block = out.getvalue()
        self.assertTrue(block.startswith("```widget\n") and block.endswith("\n```\n"))
        spec = json.loads(block.split("\n")[1])
        self.assertEqual(spec["type"], "image")
        self.assertEqual(spec["caption"], "Loss")
        self.assertRegex(spec["src"], r"^a/\d{8}-\d{6}-[0-9a-f]{4}-plot\.png$")
        code, body, h = self.req("/api/images/" + spec["src"])
        self.assertEqual((code, body, h["Content-Type"]), (200, b"\x89PNG\r\n\x1a\nrest", "image/png"))
        self.assertEqual(self.req("/api/images/a/..%2Fstate.json")[0], 404)
        with mock.patch.object(self.httpd, "token", "secret"):
            self.assertEqual(self.req("/api/images/" + spec["src"])[0], 401)

    def test_shared_file_download(self):
        host = plugins.Plugins(self.store, "/nonexistent").load()
        self.addCleanup(setattr, self.store, "plugins", None)
        self.store.plugins = host
        d = tempfile.mkdtemp(dir=TMP)
        p = os.path.join(d, "data.bin")
        with open(p, "wb") as f:
            f.write(b"\x00\x01\x02hello")
        url = plugins.Api(host, "share").download(p, name="my report.bin")
        code, body, h = self.req(url)
        self.assertEqual((code, body), (200, b"\x00\x01\x02hello"))
        # served as a download, never rendered on grovy's origin
        self.assertEqual(h["Content-Type"], "application/octet-stream")
        self.assertEqual(h["Content-Disposition"], 'attachment; filename="my_report.bin"')
        self.assertEqual(h["Content-Length"], "8")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(h["Content-Security-Policy"], "default-src 'none'")
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertEqual(self.req("/xfile/" + "0" * 32)[0], 404)   # unknown token
        self.assertEqual(self.req("/xfile/not-hex")[0], 404)
        with mock.patch.object(self.httpd, "token", "secret"):
            self.assertEqual(self.req(url)[0], 401)                 # behind grovy's login
        os.unlink(p)
        self.assertEqual(self.req(url)[0], 404)                     # the file is gone, not a half-sent 200

    def test_image_command_refuses_non_images(self):
        fake = os.path.join(TMP, "notes.png")
        with open(fake, "wb") as f:
            f.write(b"just text")
        txt = os.path.join(TMP, "notes.txt")
        open(txt, "w").close()
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.store.dir, "GROVY_SESSION": "a"}), \
                redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(grovy.main(["image", fake]), 2)      # the extension lies
            self.assertEqual(grovy.main(["image", txt]), 2)       # not an image type
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.store.dir}), mock.patch("sys.stderr", io.StringIO()):
            os.environ.pop("GROVY_SESSION", None); os.environ.pop("CCS_SESSION", None)
            self.assertEqual(grovy.main(["image", fake]), 2)      # no session

    def test_attachments_never_written_through_a_planted_dir(self):
        """Anyone can create names in /tmp: a symlink or someone else's open directory there must be refused."""
        base = tempfile.mkdtemp(dir=TMP)
        elsewhere = tempfile.mkdtemp(dir=TMP)
        os.symlink(elsewhere, os.path.join(base, "grovy-s"))
        os.makedirs(os.path.join(base, "grovy-o"), mode=0o777)
        os.chmod(os.path.join(base, "grovy-o"), 0o777)
        for d in ("grovy-s", "grovy-o"):
            top = os.path.join(base, d, "attachments")
            with mock.patch.object(core, "attachments_dir", lambda: top):
                code, body, _ = self.upload("a", b"secret")
                self.assertEqual(code, 500, body)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_old_attachments_pruned(self):
        top = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(top, "s1")); os.makedirs(os.path.join(top, "s2"))
        old, new = os.path.join(top, "s1", "old"), os.path.join(top, "s2", "new")
        for p in (old, new):
            open(p, "w").close()
        os.utime(old, (time.time() - uploads.ATTACH_TTL - 60,) * 2)
        uploads.prune_attachments(top)
        self.assertEqual(sorted(os.listdir(top)), ["s2"])   # the emptied folder goes too
        self.assertTrue(os.path.exists(new))

    def test_idle_connections_cannot_lock_out_the_phone(self):
        class Small(grovyd.HttpServer):
            MAX_CONNECTIONS = 4
        srv = Small(("127.0.0.1", 0), grovyd.Http)
        srv.store, srv.token = self.store, ""
        srv.page = grovyd.load_index()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(6)]   # no token, no request
            time.sleep(0.8)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sessions", timeout=5) as r:
                self.assertEqual(r.status, 200)
            [x.close() for x in idle]
        finally:
            srv.stopping = True
            srv.shutdown()

    def test_unknown_host_gets_a_readable_page(self):
        code, body, h = self.req("/", headers={"Host": "box.<b>tail</b>.ts.net:7333"})
        self.assertEqual(code, 403)
        self.assertIn("text/html", h["Content-Type"])
        self.assertIn(b"GROVY_HOSTS=box.&lt;b&gt;tail&lt;/b&gt;.ts.net", body)
        self.assertNotIn(b"<b>tail", body)

    def test_host_port_must_be_a_number(self):
        """The Host is echoed into links (the HTTPS page): "127.0.0.1:x@evil.example" passed as an IP literal."""
        for bad in ("127.0.0.1:x@evil.example", "127.0.0.1:80@evil.example", "[::1]x@evil.example", "localhost:",
                    "[::1%@evil.example#]", "[fe80::1%25eth0]:7333"):
            self.assertEqual(self.req("/api/sessions", headers={"Host": bad})[0], 403, bad)
        for good in ("127.0.0.1:7333", "[::1]:7333", "localhost", "127.0.0.1", "[::1]"):
            self.assertEqual(self.req("/api/sessions", headers={"Host": good})[0], 200, good)

    def test_public_assets_are_an_allowlist(self):
        with mock.patch.object(self.httpd, "token", "secret"):
            code, body, h = self.req("/assets/icon-192.png")                 # no token needed: nothing private
            self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
            self.assertTrue(body.startswith(b"\x89PNG"))
            self.assertEqual(h["Cache-Control"], "max-age=86400")
            code, _, h = self.req("/assets/backdrop.svg")
            self.assertEqual(code, 200)
            self.assertIn("default-src 'none'", h["Content-Security-Policy"])  # an SVG opened directly can't run script
            for bad in ("/assets/README.md", "/assets/../grovy.py", "/assets/%2e%2e/token", "/assets/"):
                self.assertIn(self.req(bad)[0], (401, 404), bad)
            self.assertEqual(json.loads(self.req("/manifest.webmanifest")[1])["name"], "grovy")
            self.assertEqual(self.req("/api/sessions")[0], 401)
        self.assertIn("manifest-src 'self'", self.req("/")[2]["Content-Security-Policy"])

    def test_slowloris_deadline_and_connection_cap(self):
        class Small(grovyd.HttpServer):
            MAX_CONNECTIONS = 3
        with mock.patch.object(grovyd.Http, "HEADER_DEADLINE", 0.5):
            srv = Small(("127.0.0.1", 0), grovyd.Http)
            srv.store, srv.token = self.store, ""
            srv.page = grovyd.load_index()
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]
            try:
                s = socket.create_connection(("127.0.0.1", port))
                s.sendall(b"GET / HTTP/1.1\r\n")       # never finishes its headers
                s.settimeout(3)
                t0 = time.time()
                self.assertEqual(s.recv(1), b"")         # cut by the deadline, not left open
                self.assertLess(time.time() - t0, 2.5)
                s.close()
                time.sleep(0.2)
                held = [socket.create_connection(("127.0.0.1", port)) for _ in range(3)]
                extra = socket.create_connection(("127.0.0.1", port))
                extra.settimeout(2)
                self.assertEqual(extra.recv(1), b"")     # over the cap: refused at once
                for c in held + [extra]:
                    c.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_client_error_report_is_authenticated_and_rate_limited(self):
        self.httpd.token = "s3cret"
        try:
            self.assertEqual(self.req("/api/client-error", {"message": "x"})[0], 401)
        finally:
            self.httpd.token = ""
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(self.req("/api/client-error", {"message": "boom", "stack": "a\nb"})[0], 200)
            self.assertEqual(self.req("/api/client-error", {"message": "again"})[0], 200)
        self.assertIn("CLIENT ERROR", err.getvalue())
        self.assertIn("boom", err.getvalue())
        self.assertNotIn("again", err.getvalue())                 # rate-limited

    def test_responses_close_the_connection(self):
        code, _, h = self.req("/api/sessions")
        self.assertEqual(h["Connection"], "close")

    def test_old_event_streams_from_same_client_are_closed(self):
        streams = [urllib.request.urlopen(self.base + "/api/events", timeout=5) for _ in range(grovyd.SSE_PER_CLIENT + 2)]
        for r in streams:
            r.readline()
        time.sleep(0.3)
        mine = [s for s in self.store.subscribers if s.client == "127.0.0.1"]
        self.assertEqual(len(mine), grovyd.SSE_PER_CLIENT)
        self.assertEqual(streams[0].read(), b'data: {"hello":1}\n\n')   # read() returns: the server ended it
        for r in streams:
            r.close()

    def test_retried_action_runs_once(self):
        before = len(self.store.prompts)
        hdr = {"X-Request-Id": "a1b2c3d4e5f6a7b8c9d0"}
        r1 = self.req("/api/sessions/a/prompts", {"text": "once"}, hdr)
        r2 = self.req("/api/sessions/a/prompts", {"text": "once"}, hdr)       # network retry
        self.assertEqual((r1[0], r2[0]), (200, 200))
        self.assertEqual(json.loads(r1[1])["id"], json.loads(r2[1])["id"])   # same outcome returned
        self.assertEqual(len(self.store.prompts), before + 1)                 # acted once
        self.assertEqual(self.req("/api/sessions/a/prompts", {"text": "x"}, {"X-Request-Id": "bad id!"})[0], 200)

    def test_concurrent_duplicate_waits_for_the_first(self):
        gate, calls = threading.Event(), []
        real = self.store.enqueue
        def slow(*a):
            calls.append(1)
            gate.wait(2)
            return real(*a)
        with mock.patch.object(self.store, "enqueue", slow):
            hdr = {"X-Request-Id": "f" * 20}
            out = []
            ts = [threading.Thread(target=lambda: out.append(self.req("/api/sessions/a/prompts", {"text": "dup"}, hdr)))
                  for _ in range(2)]
            [t.start() for t in ts]
            time.sleep(0.3)
            gate.set()
            [t.join(5) for t in ts]
        self.assertEqual(len(calls), 1)
        self.assertEqual([c for c, _, _ in out], [200, 200])

    def test_dns_rebinding_host_rejected(self):
        self.assertEqual(self.req("/api/sessions", headers={"Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.req("/api/sessions/a/prompts", {"text": "x"},
                                  {"Host": "evil.example", "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.req("/api/sessions", headers={"Host": "localhost:1"})[0], 200)
        self.assertEqual(self.req("/api/sessions", headers={"Host": "[::1]:1"})[0], 200)

    def test_api(self):
        self.assertEqual(self.req("/api/sessions")[0], 200)
        self.assertEqual(self.req("/api/sessions/a")[0], 200)
        self.assertEqual(self.req("/api/sessions/zz")[0], 404)
        self.assertEqual(self.req("/api/sessions/..%2F..%2Fetc")[0], 404)
        self.assertEqual(self.req("/etc/passwd")[0], 404)

    def test_post_validation(self):
        p = "/api/sessions/a/prompts"
        self.assertEqual(self.req(p, raw=b"{bad")[0], 400)
        self.assertEqual(self.req(p, raw=b"[1]")[0], 400)
        self.assertEqual(self.req(p, {"text": "x"}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.req(p, {"text": "x"}, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.req("/api/permissions/notanid/decision", {"decision": "allow"})[0], 404)
        self.assertEqual(self.req(p, raw=b"x" * (grovyd.MAX_BODY + 1))[0], 413)
        self.assertEqual(self.req(p, {"text": "ok"})[0], 200)

    def test_plan_choose_and_reject_feedback_routes(self):
        """/choose reaches Store.choose_plan (400 for a bad choice, 404 for an unknown id); a deny's `message` reaches
        Store.decide."""
        calls = []
        with mock.patch.object(self.store, "choose_plan", lambda pid, c: (calls.append(("choose", pid, c)), (200, "ok"))[1]), \
             mock.patch.object(self.store, "decide", lambda pid, d, a=None, m=None: (calls.append(("decide", pid, d, m)), (200, "ok"))[1]):
            pid = "a" * 32
            self.assertEqual(self.req(f"/api/permissions/{pid}/choose", {"choice": "auto"})[0], 200)
            self.assertEqual(self.req(f"/api/permissions/{pid}/decision", {"decision": "deny", "message": "use a queue"})[0], 200)
        self.assertEqual(calls, [("choose", pid, "auto"), ("decide", pid, "deny", "use a queue")])
        self.assertEqual(self.req("/api/permissions/notanid/choose", {"choice": "auto"})[0], 404)
        self.assertEqual(self.req("/api/permissions/" + "b" * 32 + "/choose", {"choice": "nope"})[0], 400)

    def test_login_page_and_enrollment(self):
        self.httpd.token = "s3cret"
        try:
            code, body, _ = self.req("/")
            self.assertEqual(code, 401)
            self.assertIn(b"grovy url", body)
            self.httpd.enforce = False          # CCS_AUTH=off: open, but ?token= still sets the cookie
            self.assertEqual(self.req("/api/sessions")[0], 200)
            conn = __import__("http.client").client.HTTPConnection("127.0.0.1", self.httpd.server_address[1])
            conn.request("GET", "/?token=s3cret")
            r = conn.getresponse()
            self.assertEqual(r.status, 303)
            self.assertIn("grovy_token=s3cret", r.getheader("Set-Cookie"))
            self.assertIn("HttpOnly", r.getheader("Set-Cookie"))
            # SameSite=Lax, not Strict: a standalone PWA launched from the Android home screen is a top-level
            # navigation the browser treats as cross-site, and Strict withholds the cookie there, bouncing every
            # cold launch to the login page.
            self.assertIn("SameSite=Lax", r.getheader("Set-Cookie"))
            self.assertNotIn("Strict", r.getheader("Set-Cookie"))
            conn.close()
        finally:
            self.httpd.token, self.httpd.enforce = "", True

    def test_token(self):
        self.httpd.token = "s3cret"
        try:
            self.assertEqual(self.req("/api/sessions")[0], 401)
            self.assertEqual(self.req("/api/sessions", headers={"Authorization": "Bearer s3cret"})[0], 200)
            self.assertEqual(self.req("/api/sessions", headers={"Cookie": "grovy_token=s3cret"})[0], 200)
            self.assertEqual(self.req("/api/sessions", headers={"Cookie": "grovy_token=wrong"})[0], 401)
            # phones logged in before the rename still carry the old cookie name
            self.assertEqual(self.req("/api/sessions", headers={"Cookie": "ccs_token=s3cret"})[0], 200)
        finally:
            self.httpd.token = ""

    def test_login_link_only_for_a_logged_in_page(self):
        self.httpd.token = "s3cret"
        try:
            self.assertEqual(self.req("/api/login-link", {})[0], 401)
            ok = {"Cookie": "grovy_token=s3cret"}
            code, body, _ = self.req("/api/login-link", {}, headers=ok)
            self.assertEqual((code, json.loads(body)["token"]), (200, "s3cret"))
            self.assertEqual(self.req("/api/login-link", {}, headers={**ok, "Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self.req("/api/login-link", headers=ok)[0], 404)   # GET: not an endpoint
            self.assertEqual(self.req("/api/login-link", raw=b"{}", headers={**ok, "Content-Type": "text/plain"})[0], 415)
        finally:
            self.httpd.token = ""

    def test_sse(self):
        r = urllib.request.urlopen(self.base + "/api/events", timeout=5)
        self.assertEqual(r.readline(), b"retry: 3000\n")
        r.readline(); r.readline()
        self.store.publish("a")
        self.assertIn(b'"session": "a"', r.readline())
        r.close()


class TestHeadlessGraft(unittest.TestCase):
    """A graft serves no phone page: only the Bearer token opens the API; the browser-only routes are refused."""
    TOKEN = "g" * 32

    @classmethod
    def setUpClass(cls):
        cls.reg = mock.patch.object(sessions, "registry", lambda: {})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        cls.store.reconcile()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, cls.TOKEN
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.reg.stop()

    def setUp(self):
        for name, v in (("HEADLESS", True), ("GRAFT", True)):
            p = mock.patch.object(grovyd, name, v)
            p.start()
            self.addCleanup(p.stop)

    def req(self, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    BEARER = {"Authorization": "Bearer " + TOKEN, "X-Grovy": "1"}

    def test_the_page_assets_and_login_are_refused_even_with_the_token(self):
        for path in ("/", "/?token=" + self.TOKEN, "/assets/icon-64.png", "/manifest.webmanifest", "/sw.js"):
            for h in ({}, self.BEARER):
                code, body = self.req(path, headers=h)
                self.assertEqual(code, 403, path)
                self.assertIn(b"managed from its trunk", body)
                self.assertIn(b"GROVY_GRAFT_UI=1", body)
        for path in ("/api/login-link", "/api/theme", "/api/extensions"):
            code, body = self.req(path, {"x": 1}, self.BEARER)
            self.assertEqual(code, 403, path)
            self.assertIn("managed from its trunk", json.loads(body)["error"])

    def test_no_cookie_login_but_the_bearer_token_opens_the_api(self):
        self.assertEqual(self.req("/api/sessions")[0], 401)
        self.assertEqual(self.req("/api/sessions", headers={"Cookie": "grovy_token=" + self.TOKEN})[0], 401)
        self.assertEqual(self.req("/api/sessions", headers={"Authorization": "Bearer nope"})[0], 401)
        code, body = self.req("/api/sessions", headers=self.BEARER)
        self.assertEqual(code, 200)
        self.assertIn("a", [x["name"] for x in json.loads(body)["sessions"]])
        self.assertEqual(self.req("/api/pages", headers=self.BEARER)[0], 200)
        self.assertEqual(self.req("/api/events", headers={"Authorization": "Bearer nope"})[0], 401)

    def test_info_says_graft(self):
        code, body = self.req("/api/info", headers=self.BEARER)
        self.assertEqual((code, json.loads(body)["role"]), (200, "graft"))

    def test_the_page_comes_back_with_graft_ui(self):
        with mock.patch.object(grovyd, "HEADLESS", False):   # GROVY_GRAFT_UI=1
            self.assertEqual(self.req("/", headers=self.BEARER)[0], 200)
            self.assertEqual(self.req("/sw.js")[0], 200)
            self.assertEqual(self.req("/api/sessions", headers={"Cookie": "grovy_token=" + self.TOKEN})[0], 200)
            self.assertEqual(json.loads(self.req("/api/info", headers=self.BEARER)[1])["role"], "graft")

    def test_the_mode_is_read_from_the_environment_once(self):
        def load(**env):
            with mock.patch.dict(os.environ, env):
                return subprocess.run([sys.executable, "-c", "import grovyd; print(grovyd.GRAFT, grovyd.HEADLESS)"],
                                      capture_output=True, text=True, cwd=ROOT, timeout=30,
                                      env={**os.environ, **env}).stdout.split()
        self.assertEqual(load(GROVY_GRAFT="1", GROVY_GRAFT_UI="", GROVY_TRUNK_ONLY="0"), ["True", "True"])
        self.assertEqual(load(GROVY_GRAFT="1", GROVY_GRAFT_UI="1", GROVY_TRUNK_ONLY="0"), ["True", "False"])
        self.assertEqual(load(GROVY_GRAFT="0", GROVY_TRUNK_ONLY="0"), ["False", "False"])
        self.assertEqual(load(GROVY_GRAFT="1", GROVY_TRUNK_ONLY="1"), ["False", "False"])   # a gateway is never a graft


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
@slow
@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class TestHttps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sd = tempfile.mkdtemp(dir=TMP)
        cls.env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": cls.sd})
        cls.env.start()
        cls.reg = mock.patch.object(sessions, "registry", lambda: {})
        cls.reg.start()
        tls.init(["127.0.0.1", "localhost"])
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {}, paste=lambda *a: None)
        cls.store.reconcile()
        cls.srv = cls.server()
        cls.port = cls.srv.server_address[1]
        cls.client = ssl.create_default_context(cadata=tls.cert_der())

    @classmethod
    def server(cls, klass=None):
        srv = (klass or grovyd.HttpServer)(("127.0.0.1", 0), grovyd.Http)
        srv.store, srv.token, srv.page = cls.store, "tok", grovyd.load_index()
        srv.tls_paths = tls.cert_paths()
        srv.reload_tls()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    @classmethod
    def tearDownClass(cls):
        cls.srv.stopping = True
        cls.srv.shutdown()
        cls.reg.stop()
        cls.env.stop()

    def get(self, url, ctx=None, data=None):
        r = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx or self.client),
                                             type("NoRedirect", (urllib.request.HTTPRedirectHandler,),
                                                  {"redirect_request": lambda *a: None}))
        try:
            with opener.open(r, timeout=5) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_https_login_sets_a_secure_cookie(self):
        base = f"https://127.0.0.1:{self.port}"
        self.assertEqual(self.get(base + "/api/sessions")[0], 401)
        code, _, h = self.get(base + "/?token=tok")
        self.assertEqual(code, 303)
        set_cookies = h.get_all("Set-Cookie")
        self.assertTrue(set_cookies[0].startswith("__Secure-grovy_token=tok;"))
        self.assertIn("; Secure", set_cookies[0])
        self.assertTrue(set_cookies[1].startswith("grovy_token=;") and "Max-Age=0" in set_cookies[1])   # the http one goes
        self.assertEqual(self.get(f"https://localhost:{self.port}/?token=tok")[0], 303)   # the name is in the certificate too

        def index(cookie):
            r = urllib.request.Request(base + "/", headers={"Cookie": cookie})
            with urllib.request.urlopen(r, context=self.client, timeout=5) as resp:
                return resp.status, resp.headers.get_all("Set-Cookie") or []
        code, got = index("grovy_token=tok")             # enrolled over HTTP: swapped for the Secure cookie
        self.assertEqual(code, 200)
        self.assertTrue(got[0].startswith("__Secure-grovy_token=tok;"))
        self.assertEqual(index("__Secure-grovy_token=tok"), (200, []))   # already swapped: nothing more
        self.assertEqual(self.get(base + "/grovy.crt")[0], 401)   # never served: it could be swapped on the way

    def test_login_page_takes_a_pasted_link(self):
        """The home-screen app on iPhone keeps cookies of its own and has no address bar: the login link must be
        pasteable into the page itself."""
        base = f"https://127.0.0.1:{self.port}"
        code, body, h = self.get(base + "/")
        self.assertEqual(code, 401)
        self.assertIn(b"<form method=get action='/'", body)
        self.assertIn("form-action 'self'", h["Content-Security-Policy"])
        self.assertNotIn(b"didn't work", body)
        link = urllib.parse.quote(f" https://box.lan:7333/?token=tok ")   # as pasted: the whole link, spaces and all
        code, _, h = self.get(base + "/?token=" + link)
        self.assertEqual(code, 303)
        self.assertTrue(h["Set-Cookie"].startswith("__Secure-grovy_token=tok;"))
        self.assertEqual(self.get(base + "/?token=%20tok%20")[0], 303)        # or just the token
        code, body, _ = self.get(base + "/?token=" + urllib.parse.quote("https://box.lan/?token=nope"))
        self.assertEqual(code, 401)
        self.assertIn(b"didn't work", body)
        self.assertNotIn(b"nope", body)

    def test_token_never_in_the_log(self):
        with mock.patch.dict(os.environ, {"GROVY_DEBUG": "1"}), mock.patch("sys.stderr", io.StringIO()) as err:
            self.get(f"https://127.0.0.1:{self.port}/?token=tok&x=1")
            time.sleep(0.2)
        self.assertIn("GET /?token=…&x=1", err.getvalue())
        self.assertNotIn("token=tok", err.getvalue())

    def test_plain_http_to_the_https_port_points_to_https(self):
        base = f"http://127.0.0.1:{self.port}"
        code, body, h = self.get(base + "/?token=tok")
        self.assertEqual(code, 200)
        self.assertNotIn("Set-Cookie", h)                    # never logs in over plain HTTP
        self.assertIn(f'href="https://127.0.0.1:{self.port}/?token=tok"'.encode(), body)
        self.assertNotIn(tls.fingerprint(tls.cert_der()).encode(), body)   # meaningless on a page that came over HTTP
        self.assertIn(b"<code>grovy.crt</code>", body)       # says which file to install...
        self.assertNotIn(b"href=\"/grovy", body)             # ...and never offers it for download
        self.assertNotIn(b"BEGIN", body)
        code, body, _ = self.get(base + "/?token=wrong")
        self.assertNotIn(b"wrong", body)                     # the token is echoed only when it is the right one
        self.assertIn(f'href="https://127.0.0.1:{self.port}/"'.encode(), body)
        self.assertEqual(self.get(base + "/api/sessions")[0], 200)   # the same page: nothing private
        self.assertNotIn(b'"sessions"', self.get(base + "/api/sessions")[1])
        self.assertNotIn(b"BEGIN", self.get(base + "/grovy.crt")[1])
        self.assertNotIn(tls.cert_der(), self.get(base + "/grovy.crt")[1])
        self.assertEqual(self.get(base + "/api/x", data=b"{}")[0], 400)
        s = socket.create_connection(("127.0.0.1", self.port))
        s.sendall(b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        s.settimeout(5)
        got = b""
        while chunk := s.recv(4096):
            got += chunk
        self.assertIn(b" 403 ", got)                          # DNS-rebinding guard applies here too
        s.close()

    def test_failed_handshakes_leave_the_server_working(self):
        untrusting = ssl.create_default_context()
        with self.assertRaises(urllib.error.URLError):
            self.get(f"https://127.0.0.1:{self.port}/", ctx=untrusting)
        s = socket.create_connection(("127.0.0.1", self.port))
        s.sendall(b"\x16\x03\x01\x00\x05garbage")
        s.settimeout(5)
        try:
            while s.recv(4096):   # a TLS alert, then the server closes (with our unread bytes: a reset)
                pass
        except ConnectionResetError:
            pass
        s.close()
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(self.get(f"https://127.0.0.1:{self.port}/?token=tok")[0], 303)
        self.assertNotIn("Traceback", err.getvalue())

    def test_stalled_handshakes_are_cut_and_cannot_lock_out_the_phone(self):
        class Small(grovyd.HttpServer):
            MAX_CONNECTIONS = 4
        with mock.patch.object(grovyd.Http, "HEADER_DEADLINE", 0.5):
            srv = self.server(Small)
            port = srv.server_address[1]
            try:
                s = socket.create_connection(("127.0.0.1", port))
                s.sendall(b"\x16\x03\x01")                # the start of a handshake, then nothing
                s.settimeout(3)
                t0 = time.time()
                self.assertEqual(s.recv(1), b"")         # cut by the deadline
                self.assertLess(time.time() - t0, 2.5)
                s.close()
                idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(6)]
                for i in idle[::2]:
                    i.sendall(b"\x16")
                time.sleep(0.8)
                self.assertEqual(self.get(f"https://127.0.0.1:{port}/?token=tok")[0], 303)
                [x.close() for x in idle]
            finally:
                srv.stopping = True
                srv.shutdown()
                srv.server_close()

    def test_aborted_tls_connections_print_no_tracebacks(self):
        """Regression: a TLS connection the deadline cut, one a browser preconnected and closed unused, and one reset
        right after its ClientHello each printed a traceback (plain HTTP prints none); the reset also skipped finish()."""
        class Quick(grovyd.HttpServer):
            pass
        with mock.patch.object(grovyd.Http, "HEADER_DEADLINE", 1.0), mock.patch("sys.stderr", io.StringIO()) as err:
            srv = self.server(Quick)
            port = srv.server_address[1]
            try:
                c = self.client.wrap_socket(socket.create_connection(("127.0.0.1", port)), server_hostname="127.0.0.1")
                c.close()                                    # preconnect: handshake, then nothing
                idle = self.client.wrap_socket(socket.create_connection(("127.0.0.1", port)),
                                               server_hostname="127.0.0.1")
                t0 = time.time()
                idle.settimeout(5)
                try:
                    self.assertEqual(idle.recv(1), b"")      # one deadline for handshake and headers together
                except (ConnectionError, ssl.SSLError):
                    pass
                self.assertLess(time.time() - t0, 1.6)      # not a second full deadline after the handshake
                idle.close()
                for _ in range(3):
                    r = socket.create_connection(("127.0.0.1", port))
                    r.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")
                    r.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    r.close()                                # RST
                time.sleep(1.2)
                self.assertEqual(self.get(f"https://127.0.0.1:{port}/?token=tok")[0], 303)
            finally:
                srv.stopping = True
                srv.shutdown()
                srv.server_close()
        self.assertNotIn("Traceback", err.getvalue())

    def test_expires_soon(self):
        cert = tls.cert_paths()[0]
        self.assertFalse(tls.expires_soon(cert))
        self.assertTrue(tls.expires_soon(cert, days=tls.CERT_DAYS + 1))
        self.assertIsNone(tls.expires_soon("/nonexistent.pem"))   # openssl's error isn't "expires soon"

    def test_a_key_with_a_passphrase_fails_instead_of_prompting(self):
        """Regression: OpenSSL asked for the passphrase on the daemon's terminal and blocked (the reload too)."""
        d = tempfile.mkdtemp(dir=TMP)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-subj", "/CN=x", "-keyout", "k", "-out", "c",
                        "-passout", "pass:secret", "-days", "1"], cwd=d, capture_output=True, check=True)
        with self.assertRaisesRegex(ValueError, "passphrase"):
            tls.context(os.path.join(d, "c"), os.path.join(d, "k"))

    def test_new_certificate_is_picked_up_and_a_broken_one_ignored(self):
        srv = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        try:
            srv.tls_paths = tls.cert_paths()
            self.assertTrue(srv.reload_tls())
            first = srv.ssl_ctx
            self.assertTrue(srv.reload_tls())
            self.assertIs(srv.ssl_ctx, first)            # unchanged files: nothing reloaded
            path = srv.tls_paths[0]
            with open(path) as f:
                good = f.read()
            try:
                with open(path, "w") as f:
                    f.write("not a certificate")
                with mock.patch("sys.stderr", io.StringIO()) as err:
                    self.assertTrue(srv.reload_tls())
                self.assertIs(srv.ssl_ctx, first)        # kept the working one
                self.assertIn("keeping the previous one", err.getvalue())
            finally:
                with open(path, "w") as f:
                    f.write(good)
            os.utime(path, ns=(time.time_ns() + 10**9,) * 2)
            self.assertTrue(srv.reload_tls())
            self.assertIsNot(srv.ssl_ctx, first)
        finally:
            srv.server_close()

    def test_cert_paths(self):
        self.assertEqual(tls.cert_paths(), (os.path.join(self.sd, "tls", "server.pem"), None))
        with mock.patch.dict(os.environ, {"GROVY_TLS": "off"}):
            self.assertIsNone(tls.cert_paths())
        with mock.patch.dict(os.environ, {"GROVY_TLS_CERT": "/x.pem"}):
            self.assertRaises(ValueError, tls.cert_paths)
        with mock.patch.dict(os.environ, {"GROVY_TLS_CERT": "/x.pem", "GROVY_TLS_KEY": "/x.key"}):
            self.assertEqual(tls.cert_paths(), ("/x.pem", "/x.key"))
        self.assertEqual(install.lan_bases("https://10.1.2.3:7333/"), ["https://10.1.2.3:7333"])
        self.assertEqual(install.lan_bases("http://10.1.2.3:7333/"), ["http://10.1.2.3:7333"])

    def test_certificate_names(self):
        for bad in ("dev", "bad name!", "fd00::1%eth0", "0.0.0.0", ""):
            self.assertRaises(ValueError, tls.parse_names, [bad])
        ips, names = tls.parse_names(["Box.Example.org.", "10.9.8.7", "localhost"])
        self.assertEqual((ips, names), ({ipaddress.ip_address("10.9.8.7")}, {"box.example.org", "localhost"}))
        self.assertEqual(os.stat(tls.own_cert()).st_mode & 0o777, 0o600)

    def test_the_installed_certificate_vouches_only_for_this_server(self):
        """Devices install a CA (phones only trust those; Firefox refuses a server certificate that is a CA): its key
        must be gone, the only key left must not sign anything that verifies, and its constraints must name only
        these names."""
        sd = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": sd}):
            tls.init(["box.example.org", "10.9.8.7"])
            own, root = tls.own_cert(), tls.public_cert()
        self.assertEqual(sorted(os.listdir(os.path.join(sd, "tls"))), ["grovy.crt", "server.pem"])   # no root key
        self.assertTrue(tls.matches(own, root))
        with open(own) as f:
            self.assertEqual(f.read().count("PRIVATE KEY"), 2)   # BEGIN/END of the server's key, nothing else
        text = subprocess.run(["openssl", "x509", "-in", own, "-noout", "-text"], capture_output=True, text=True).stdout
        self.assertIn("CA:FALSE", text)                          # what Firefox requires of a server certificate
        rt = subprocess.run(["openssl", "x509", "-in", root, "-noout", "-text"], capture_output=True, text=True).stdout
        self.assertIn("CA:TRUE, pathlen:0", rt)
        self.assertIn("DNS:box.example.org", rt.split("Name Constraints")[1])
        self.assertEqual(subprocess.run(["openssl", "verify", "-CAfile", root, "-purpose", "sslserver", own],
                                        capture_output=True).returncode, 0)
        d = tempfile.mkdtemp(dir=TMP)                            # the server's key can't stand in for the root's
        with open(os.path.join(d, "x.cnf"), "w") as f:
            f.write("[e]\nsubjectAltName = DNS:box.example.org\nextendedKeyUsage = serverAuth\n")
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=x", "-keyout", "k",
                        "-out", "r"], cwd=d, capture_output=True, check=True)
        subprocess.run(["openssl", "x509", "-req", "-in", "r", "-CA", own, "-CAkey", own, "-extfile", "x.cnf",
                        "-extensions", "e", "-out", "c"], cwd=d, capture_output=True, check=True)
        with open(os.path.join(d, "chain"), "w") as f, open(own) as o:
            f.write(o.read())
        r = subprocess.run(["openssl", "verify", "-CAfile", root, "-untrusted", os.path.join(d, "chain"), "c"],
                           cwd=d, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, r.stdout)

    def test_a_killed_run_leaves_no_key_behind(self):
        """A run killed midway skips Python's cleanup, leaving its temporary folder with the root key in it."""
        sd = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": sd}):
            os.makedirs(os.path.join(sd, "tls", "tmpdead"))
            with open(os.path.join(sd, "tls", "tmpdead", "root.key"), "w") as f:
                f.write("x")
            tls.init(["box.example.org"])
            first = tls.cert_der()
            self.assertEqual(sorted(os.listdir(os.path.join(sd, "tls"))), ["grovy.crt", "server.pem"])
            tls.init(["box.example.org"])                    # a second run: the first pair is gone
            self.assertNotEqual(tls.cert_der(), first)
            with open(os.path.join(sd, "old.crt"), "wb") as f:
                f.write(ssl.DER_cert_to_PEM_cert(first).encode())
            self.assertFalse(tls.matches(tls.own_cert(), os.path.join(sd, "old.crt")))   # what doctor reports
            self.assertTrue(tls.matches(tls.own_cert(), tls.public_cert()))

    def test_url_uses_the_certificate_names(self):
        """With grovy's own certificate, links by IP address fail (it is only valid for its names)."""
        self.assertEqual(tls.cert_names(tls.own_cert()), ["127.0.0.1", "localhost"])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "sock_request", lambda *a, **k: {"url": "https://0.0.0.0:7333/",
                                                                        "tls": tls.own_cert()}), \
                mock.patch.object(core, "load_token", lambda: "tok"), redirect_stdout(out), mock.patch("sys.stderr", err):
            install.cmd_url(None)
        self.assertEqual(out.getvalue().split(), ["https://127.0.0.1:7333/?token=tok", "https://localhost:7333/?token=tok"])
        self.assertIn(tls.public_cert(), err.getvalue())   # the file a new device installs
        self.assertIn(tls.fingerprint(tls.cert_der()), err.getvalue())

    def test_public_certificate_file(self):
        with open(tls.public_cert()) as f:
            pem = f.read()
        self.assertNotIn("PRIVATE", pem)
        self.assertEqual(ssl.PEM_cert_to_DER_cert(pem), tls.cert_der())
        self.assertEqual(os.stat(tls.public_cert()).st_mode & 0o777, 0o644)

    def test_install_hint_only_for_grovys_own_certificate(self):
        base = f"http://127.0.0.1:{self.port}"
        self.assertIn(b"grovy.crt", self.get(base + "/")[1])
        with mock.patch.object(self.srv, "tls_paths", ("/elsewhere/fullchain.pem", "/elsewhere/key.pem")):
            self.assertNotIn(b"grovy.crt", self.get(base + "/")[1])



@slow
class TestTmuxIntegration(unittest.TestCase):
    """Real tmux, fake claude, private tmux server (-L) so the user's server is untouched."""

    @classmethod
    def setUpClass(cls):
        cls.fake = os.path.join(TMP, "fakeclaude")
        with open(cls.fake, "w") as f:
            f.write("#!/bin/bash\necho READY\nwhile IFS= read -r l; do printf 'GOT[%s]\\n' \"$l\"; done\n")
        os.chmod(cls.fake, 0o755)
        cls.sock = "grovy-test-%d" % os.getpid()
        real = tmuxctl.tmux
        cls.patches = [mock.patch.object(tmuxctl, "tmux", lambda *a, **k: real("-L", cls.sock, *a, **k)),
                       mock.patch.dict(os.environ, {"GROVY_CLAUDE": cls.fake})]
        [p.start() for p in cls.patches]
        cls.proj = os.path.join(TMP, "dir with spaces")
        os.makedirs(cls.proj, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["tmux", "-L", cls.sock, "kill-server"], capture_output=True)
        [p.stop() for p in cls.patches]

    def wait_for(self, name, needle, t=5):
        end = time.time() + t
        while time.time() < end:
            out = tmuxctl.capture(name)
            if needle in out:
                return out
            time.sleep(0.05)
        self.fail(f"{needle!r} not seen in:\n{tmuxctl.capture(name)}")

    def test_typing_stops_without_enter_when_aborted(self):
        sessions.start_session("ab1", self.proj)
        self.wait_for("ab1", "READY")
        calls = []
        def abort():
            calls.append(1)
            return "Claude opened a permission request" if len(calls) >= 2 else None
        with self.assertRaises(tmuxctl.PasteAborted):
            tmuxctl.paste_prompt("ab1", "x" * (tmuxctl.TYPE_CHUNK * 4), abort=abort)
        time.sleep(0.5)
        self.assertNotIn("GOT[", tmuxctl.capture("ab1"))   # Enter never pressed
        self.assertEqual(len(calls), 2)                    # stopped right after the chunk where it changed
        sessions.kill_session("ab1")

    def test_session_can_import_grovy(self):
        sessions.start_session("py1", self.proj)
        self.assertEqual(sessions.registry()["py1"]["config"], claude.session_fingerprint("py1"))
        out = tmuxctl.tmux("show-environment", "-t", "=grovy-py1", "PYTHONPATH", check=False).stdout
        self.assertIn(core.HERE, out.strip().split("=", 1)[1].split(os.pathsep))
        sessions.kill_session("py1")

    def test_widgets_opt_out_reaches_the_session(self):
        with mock.patch.dict(os.environ, {"GROVY_WIDGETS": "0"}):
            sessions.start_session("ow1", self.proj)
        out = tmuxctl.tmux("show-environment", "-t", "=grovy-ow1", "GROVY_WIDGETS", check=False).stdout
        self.assertEqual(out.strip(), "GROVY_WIDGETS=0")
        sessions.kill_session("ow1")

    def test_config_dir_reaches_the_session(self):
        """The hooks read instructions.md from the same grovy home as the daemon that started the session, whether
        it was given as GROVY_HOME or by its older name GROVY_CONFIG_DIR."""
        for i, var in enumerate(("GROVY_HOME", "GROVY_CONFIG_DIR")):
            cfg = tempfile.mkdtemp(dir=TMP)
            with mock.patch.dict(os.environ, {var: cfg}):
                sessions.start_session(f"cd{i}", self.proj)
            out = tmuxctl.tmux("show-environment", "-t", f"=grovy-cd{i}", "GROVY_HOME", check=False).stdout
            self.assertEqual(out.strip(), "GROVY_HOME=" + cfg)
            sessions.kill_session(f"cd{i}")

    def test_instant_exit_reports_claude_error_not_tmux(self):
        """Regression: a claude (or GROVY_CLAUDE wrapper) that dies at once takes its tmux session
        with it before start_session can tag it. The user must see 'claude exited immediately',
        not a cryptic 'tmux set-option failed: no such session'."""
        dead = os.path.join(TMP, "deadclaude")
        with open(dead, "w") as f:
            f.write("#!/bin/bash\nexit 7\n")
        os.chmod(dead, 0o755)
        real = tmuxctl.tmux

        def race(*a, **k):   # force the real bug's timing: don't tag until the session is reaped
            if a and a[0] == "set-option":
                end = time.time() + 5
                while time.time() < end and \
                        real("has-session", "-t", "=grovy-dead1", check=False).returncode == 0:
                    time.sleep(0.02)
            return real(*a, **k)

        try:
            with mock.patch.dict(os.environ, {"GROVY_CLAUDE": dead}), \
                    mock.patch.object(tmuxctl, "tmux", race):
                sessions.start_session("dead1", self.proj)   # must NOT raise "set-option failed"
                with self.assertRaises(RuntimeError) as cm:
                    sessions.check_started("dead1", self.proj, [], wait=0.1)
            self.assertIn("exited immediately", str(cm.exception))
        finally:
            with sessions.registry_locked() as reg:
                reg.pop("dead1", None)

    def test_lifecycle_and_literal_delivery(self):
        sessions.start_session("it1", self.proj)
        sessions.start_session("it2", self.proj)
        with self.assertRaises(ValueError):
            sessions.start_session("it1", self.proj)
        with self.assertRaises(ValueError):
            sessions.start_session("bad name", self.proj)
        self.assertTrue({"it1", "it2"} <= set(tmuxctl.tmux_managed()))
        # an unrelated session that merely looks like ours is never considered managed
        tmuxctl.tmux("new-session", "-d", "-s", "grovy-impostor", "sleep 60")
        self.assertNotIn("impostor", tmuxctl.tmux_managed())
        with self.assertRaises(ValueError):
            sessions.kill_session("impostor")
        self.wait_for("it1", "READY")
        nasty = "a 'b' \"c\" $(echo pwned) `id` ; \\ ünï 🚀 %s"
        tmuxctl.paste_prompt("it1", nasty)
        self.wait_for("it1", f"GOT[{nasty}]")
        tmuxctl.paste_prompt("it1", "l1\nl2")
        self.wait_for("it1", "GOT[l2]")
        # typed-path edge cases: tmux ';' separators, option-looking text, chunk boundaries, tabs
        semi = "x" * 63 + ";"            # a chunk that ends exactly in ';'
        tmuxctl.paste_prompt("it1", semi + " ; \\; -t foo")
        self.wait_for("it1", "GOT[" + semi + " ; \\; -t foo]")
        tmuxctl.paste_prompt("it1", "-n --help")
        self.wait_for("it1", "GOT[-n --help]")
        long = "".join(chr(0x41 + i % 26) for i in range(300))
        tmuxctl.paste_prompt("it1", long + "\tend")
        self.wait_for("it1", "GOT[" + long + "    end]")
        tmuxctl.paste_prompt("it1", "/literal slash stays literal")  # paste path
        self.wait_for("it1", "GOT[/literal slash stays literal]")
        tmuxctl.paste_prompt("it1", "!echo a\x1b[201~INJECTED\x1b[200~")      # can't break out of the paste
        self.wait_for("it1", "GOT[!echo a[201~INJECTED[200~]")
        self.assertNotIn("GOT", tmuxctl.capture("it2"))  # isolation
        reg = sessions.registry()
        self.assertEqual(reg["it1"]["cwd"], os.path.realpath(self.proj))
        sessions.kill_session("it1")
        self.assertNotIn("it1", tmuxctl.tmux_managed())
        self.assertIn("it2", tmuxctl.tmux_managed())
        with self.assertRaises(RuntimeError):
            tmuxctl.paste_prompt("it1", "into the void")
        sessions.kill_session("it2")
        self.assertEqual(tmuxctl.tmux("has-session", "-t", "=grovy-impostor", check=False).returncode, 0)

    def test_other_state_dirs_sessions_are_invisible(self):
        """Regression: a test daemon's session ("shadow t3") showed up in the live daemon's list."""
        sessions.start_session("mine", self.proj)
        other = os.path.join(TMP, "other-state")
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": other}):
            sessions.start_session("theirs", self.proj)
            self.assertEqual(set(tmuxctl.tmux_managed()), {"theirs"})
            sessions.kill_session("theirs")
        self.assertNotIn("theirs", tmuxctl.tmux_managed())
        self.assertIn("mine", tmuxctl.tmux_managed())
        sessions.kill_session("mine")

    def test_live_rename(self):
        sessions.start_session("rn1", self.proj)
        self.wait_for("rn1", "READY")
        self.assertTrue(sessions.rename_session("rn1", "rn2"))
        self.assertEqual(set(tmuxctl.tmux_managed()) & {"rn1", "rn2"}, {"rn2"})
        reg = sessions.registry()
        self.assertEqual(reg["rn2"]["aliases"], ["rn1"])
        self.assertNotIn("rn1", reg)
        for f in ("rn1.json", "rn2.json"):   # the running Claude's file and the one for its next start
            cmd = json.load(open(os.path.join(core.state_dir(), "hooks", f)))["hooks"]["Stop"][0]["hooks"][0]["command"]
            self.assertTrue(cmd.endswith("'hook' 'rn2'"), cmd)
        tmuxctl.paste_prompt("rn2", "still typeable")              # pane ownership check passes after rename
        self.wait_for("rn2", "GOT[still typeable]")
        with self.assertRaises(ValueError):
            sessions.start_session("rn1", self.proj)                # old name is reserved as an alias
        sessions.kill_session("rn2")

    def test_hook_env_reaches_session(self):
        sessions.start_session("it3", self.proj)
        out = tmuxctl.tmux("show-environment", "-t", "=grovy-it3", "GROVY_SESSION").stdout
        self.assertEqual(out.strip(), "GROVY_SESSION=it3")
        sessions.kill_session("it3")



class TestServiceUnitSync(unittest.TestCase):
    """CLAUDE.md invariant: install.SERVICE_UNIT (what `grovy setup` writes) and examples/grovy.service (the hand-
    edited copy users install) must not drift on their load-bearing directives. They legitimately differ (the example
    carries commented-out optional env lines), so assert the shared essentials are in both, not that they are equal."""

    ESSENTIALS = ("Description=grovy", "KillMode=process", "Restart=on-failure", "RestartSec=2",
                  "WantedBy=default.target", "KillMode would kill tmux")

    def test_essentials_present_in_both(self):
        generated = install.service_unit("127.0.0.1", 7333, path="/usr/bin:/bin")
        with open(os.path.join(ROOT, "examples", "grovy.service")) as f:
            example = f.read()
        for want in self.ESSENTIALS:
            self.assertIn(want, generated, f"missing from install.SERVICE_UNIT: {want!r}")
            self.assertIn(want, example, f"missing from examples/grovy.service: {want!r}")
        # Both must set the daemon's PATH (so claude and the sessions' Bash tool inherit it).
        self.assertIn("PATH=", generated)
        self.assertIn("Environment=PATH=", example)



class TestNotifier(unittest.TestCase):
    """notify.Notifier: GROVY_NOTIFY_CMD splitting, the stdin message + deep link, the per-(name,kind) throttle, and
    the env it passes. Every other test swaps in a fake notifier, so the real one is only exercised here."""

    def setUp(self):
        self.runs = []

        def fake_run(cmd, **kw):
            self.runs.append((cmd, kw))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        class Inline:   # run the notify thread's target synchronously so asserts see its effect at once
            def __init__(self, target, args=(), daemon=None):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        self.p = [mock.patch.object(notify.subprocess, "run", fake_run),
                  mock.patch.object(notify.threading, "Thread", Inline)]
        for p in self.p:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.p])

    def test_command_is_shlex_split(self):
        self.assertEqual(notify.Notifier("my-notify --flag 'two words'").cmd, ["my-notify", "--flag", "two words"])

    def test_message_deep_link_and_env(self):
        notify.Notifier("notify", url="https://host:7333/").send("alpha", "idle", "all done")
        self.assertEqual(len(self.runs), 1)
        cmd, kw = self.runs[0]
        self.assertEqual(cmd, ["notify"])
        self.assertEqual(kw["input"], "[alpha] all done\nhttps://host:7333/#/s/alpha")
        for k, v in (("GROVY_NOTIFY_KIND", "idle"), ("GROVY_NOTIFY_SESSION", "alpha"),
                     ("CCS_NOTIFY_KIND", "idle"), ("CCS_NOTIFY_SESSION", "alpha")):
            self.assertEqual(kw["env"][k], v)

    def test_no_url_means_no_deep_link(self):
        notify.Notifier("notify").send("a", "idle", "hi")
        self.assertEqual(self.runs[0][1]["input"], "[a] hi")

    def test_throttle_suppresses_within_the_gap(self):
        n = notify.Notifier("notify", min_gap=60)
        n.send("a", "idle", "first")
        n.send("a", "idle", "second")                 # same (name, kind) within the gap: dropped
        n.send("a", "done", "other kind")             # different kind: allowed
        n.send("b", "idle", "other session")          # different name: allowed
        self.assertEqual([kw["input"] for _, kw in self.runs], ["[a] first", "[a] other kind", "[b] other session"])

    def test_zero_gap_lets_every_send_through(self):
        n = notify.Notifier("notify", min_gap=0)
        n.send("a", "idle", "one")
        n.send("a", "idle", "two")
        self.assertEqual(len(self.runs), 2)


if __name__ == "__main__":
    unittest.main()
