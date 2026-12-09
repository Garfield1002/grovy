"""The files plugin (plugins/files.py) and the twig REPL (grovylib/repl.py), through the public interface: the
registry, the socket, a hub and its peer, and `grovy twig -` against a socket."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401
import errno  # noqa: E402
import stat  # noqa: E402

from grovylib import cmdclient, core, grants, registry, repl  # noqa: E402

U = registry.Caller.user()
L = registry.Caller("local", cwd="/")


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


def load_builtins(st):
    with mock.patch("sys.stderr", io.StringIO()):
        st.plugins = plugins.Plugins(st, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
    return st.plugins


class FilesCase(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = load_builtins(self.store)
        self.mod = sys.modules["grovy_plugin_files"]
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(os.path.join(self.d, "a.txt"), "w") as f:
            f.write("hello")
        with open(os.path.join(self.d, "big.bin"), "wb") as f:
            f.write(b"x" * 5000)
        os.symlink("a.txt", os.path.join(self.d, "ln"))
        os.mkdir(os.path.join(self.d, "sub"))

    def call(self, name, args, caller=L):
        return self.store.registry.call(self.store, name, args, caller)

    def err(self, name, args, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception


class TestFilesList(FilesCase):
    def test_typed_entries_sorted_by_name(self):
        got = self.call("files.list", {"path": self.d})
        self.assertEqual([(e["name"], e["type"]) for e in got],
                         [("a.txt", "file"), ("big.bin", "file"), ("ln", "link"), ("sub", "dir")])
        a = got[0]
        self.assertEqual((a["path"], a["size"], a["target"]), (os.path.join(self.d, "a.txt"), 5, None))
        self.assertRegex(a["mode"], r"^0[0-7]{3}$")
        self.assertIsInstance(a["mtime"], (int, float))
        self.assertEqual(got[2]["target"], "a.txt")   # a link is a link, with its target as written

    def test_where_and_sort_by_run_as_the_caller(self):
        got = self.call("files.list", {"path": self.d, "where": "_.type == \"file\"", "sort_by": "-_.size"})
        self.assertEqual([e["name"] for e in got], ["big.bin", "a.txt"])
        e = self.err("files.list", {"path": self.d, "where": "_.sise > 1"})   # checked against the entry's schema
        self.assertEqual(e.code, "invalid")
        self.assertIn("size", e.message)

    def test_paths_are_canonical_and_relative_to_the_caller(self):
        got = self.call("files.list", {"path": "sub/.."}, registry.Caller("local", cwd=self.d))
        self.assertEqual(len(got), 4)
        self.assertEqual(self.err("files.list", {"path": "rel"}, registry.Caller("local")).code, "invalid")

    def test_errors_say_what_is_known(self):
        self.assertEqual(self.err("files.list", {"path": self.d + "/nope"}).code, "not_found")
        self.assertEqual(self.err("files.list", {"path": self.d + "/a.txt"}).code, "invalid")
        if os.geteuid() != 0:
            locked = os.path.join(self.d, "locked")
            os.mkdir(locked, 0o000)
            self.addCleanup(os.chmod, locked, 0o700)
            e = self.err("files.list", {"path": locked})
            self.assertEqual((e.code, e.data), ("failed", {"errno": "EACCES"}))

    def test_denied_by_grants_on_the_canonical_path(self):
        write_grants({"deny": [f"files.list({self.d}/**)", f"files.get({self.d}/**)"]})
        self.assertEqual(self.err("files.list", {"path": self.d + "/sub"}).code, "denied")
        # another spelling of the same folder is the same resource: canonical before grants see it
        self.assertEqual(self.err("files.list", {"path": self.d + "/sub/../sub"}).code, "denied")
        self.assertEqual(self.err("files.get", {"path": self.d + "/a.txt"}).code, "denied")
        self.assertEqual(len(self.call("files.list", {"path": self.d}, U)), 4)   # never you

    def test_a_watch_hears_of_a_new_file_and_a_changed_one(self):
        with mock.patch.object(self.mod, "POLL", 0.05):
            sub = self.store.objects.subscribe(L, "files.list", {"path": self.d})
            self.addCleanup(sub.close)
            self.assertEqual(len(sub.next(5)["result"]), 4)
            with open(os.path.join(self.d, "new"), "w") as f:
                f.write("1")
            m = sub.next(5)
            self.assertIsNotNone(m)
            self.assertIn("new", [e["name"] for e in m["result"]])
            with open(os.path.join(self.d, "new"), "a") as f:   # the folder's own mtime doesn't move: its entries'
                f.write("more")
            m = sub.next(5)
            self.assertEqual(next(e["size"] for e in m["result"] if e["name"] == "new"), 5)

    def test_quiet_folders_drop_out_of_the_poller(self):
        with mock.patch.object(self.mod, "POLL", 0.05), mock.patch.object(self.mod, "GRACE", 0.3):
            other = os.path.realpath(tempfile.mkdtemp(dir=TMP))
            self.call("files.list", {"path": other})
            self.assertIn(other, self.mod._tracked)
            self.assertTrue(PluginWait(lambda: other not in self.mod._tracked))


class TestOddNames(FilesCase):
    def test_a_name_that_isnt_utf8_is_shown_escaped_and_given_exactly(self):
        """Review: one file whose name isn't UTF-8 made files.list fail for the whole folder ("returned something
        that isn't JSON"): the phone's browser, the REPL and copies between machines with it. Now it is shown with
        its odd bytes as \\xNN (as transfer's log does), its exact bytes in raw_path (base64)."""
        odd = os.path.join(os.fsencode(self.d), b"caf\xe9.txt")
        with open(odd, "w") as f:
            f.write("x")
        os.symlink(b"t\xff", os.path.join(os.fsencode(self.d), b"oddlink"))
        got = {e["name"]: e for e in self.call("files.list", {"path": self.d})}
        e = got["caf\\xe9.txt"]
        self.assertEqual(e["path"], self.d + "/caf\\xe9.txt")
        self.assertEqual(base64.b64decode(e["raw_path"]), odd)
        self.assertNotIn("raw_path", got["a.txt"])   # (only when needed)
        self.assertEqual((got["oddlink"]["target"], base64.b64decode(got["oddlink"]["raw_target"])),
                         ("t\\xff", b"t\xff"))
        json.dumps(got, ensure_ascii=False).encode()   # (what the socket and HTTP send)
        os.mkdir(os.path.join(os.fsencode(self.d), b"d\xfe"))
        with open(os.path.join(os.fsencode(self.d), b"d\xfe", b"in"), "w"):
            pass
        found = self.call("files.find", {"path": self.d})
        json.dumps(found, ensure_ascii=False).encode()
        self.assertIn(self.d + "/d\\xfe/in", [e["path"] for e in found["items"]])
        cur = "b64:" + base64.b64encode(os.path.join(os.fsencode(self.d), b"d\xfe")).decode()
        page = self.call("files.find", {"path": self.d, "limit": 1, "after": cur})["items"]
        self.assertEqual(page[0]["path"], self.d + "/d\\xfe/in")   # (a cursor through such a folder)

    def test_paging_ends_when_a_name_shows_like_another(self):
        """Review: `q\\xff` (a byte) and the literal name `q\\\\xff` show the same: the cursor (the shown path)
        named the wrong one and files.find paged forever. The cursor is the real path now (its bytes in base64
        when it isn't UTF-8), entries in the order of their bytes."""
        d = os.fsencode(self.d)
        open(os.path.join(d, b"q\xff"), "w").close()
        open(os.path.join(d, b"q\\xff"), "w").close()
        whole = [e["path"] for e in self.call("files.find", {"path": self.d})["items"]]
        got, after = [], None
        for _ in range(len(whole) + 2):
            page = self.call("files.find", {"path": self.d, "limit": 1, **({"after": after} if after else {})})
            got += [e["path"] for e in page["items"]]
            after = page["next"]
            if after is None:
                break
        self.assertIsNone(after)
        self.assertEqual(got, whole)
        self.assertEqual(sum(1 for x in got if x.endswith("/q\\xff")), 2)   # both, each once


class TestFind(FilesCase):
    """files.find: a tree, depth first in name order, a page at a time; and files.list's pages (UX review: no
    recursive listing, and a folder over 10,000 entries refused even piped to head)."""

    def setUp(self):
        super().setUp()
        for d in ("sub/x", "sub/y/z", "zz"):
            os.makedirs(os.path.join(self.d, d), exist_ok=True)
        for f in ("sub/x/1.py", "sub/x/2.txt", "sub/y/z/3.py", "zz/4.py"):
            with open(os.path.join(self.d, f), "w") as fh:
                fh.write("x")
        os.symlink(self.d + "/sub", os.path.join(self.d, "zz", "loop"))   # a link to a folder: never followed

    def rels(self, items):
        return [os.path.relpath(e["path"], self.d) for e in items]

    def all_pages(self, args, caller=L):
        out, after, n = [], None, 0
        while True:
            got = self.call("files.find", dict(args, **({"after": after} if after else {})), caller)
            out += got["items"]
            n += 1
            if got["next"] is None:
                return out, n, got
            after = got["next"]

    def test_depth_first_in_name_order_never_following_a_link(self):
        got = self.call("files.find", {"path": self.d})
        self.assertIsNone(got["next"])
        self.assertEqual(self.rels(got["items"]), [
            "a.txt", "big.bin", "ln", "sub", "sub/x", "sub/x/1.py", "sub/x/2.txt", "sub/y", "sub/y/z",
            "sub/y/z/3.py", "zz", "zz/4.py", "zz/loop"])
        self.assertEqual(got["items"][-1]["type"], "link")

    def test_pages_cover_it_all_once_whatever_the_page_size(self):
        whole = self.rels(self.call("files.find", {"path": self.d})["items"])
        for limit in (1, 2, 3, 5):
            items, n, _ = self.all_pages({"path": self.d, "limit": limit})
            self.assertEqual(self.rels(items), whole, limit)
        items, _, _ = self.all_pages({"path": self.d, "limit": 1, "where": "_.name.ends_with(\".py\")"})
        self.assertEqual(self.rels(items), ["sub/x/1.py", "sub/y/z/3.py", "zz/4.py"])

    def test_max_depth_sort_by_and_bad_arguments(self):
        got = self.call("files.find", {"path": self.d, "max_depth": 1})["items"]
        self.assertEqual(self.rels(got), ["a.txt", "big.bin", "ln", "sub", "zz"])
        got = self.call("files.find", {"path": self.d, "where": "_.type == \"file\"", "sort_by": "-_.size"})["items"]
        self.assertEqual(self.rels(got)[0], "big.bin")
        e = self.err("files.find", {"path": self.d, "limit": 2, "sort_by": "_.size"})
        self.assertEqual(e.code, "invalid")   # more than a page: sorting it would be a guess
        self.assertEqual(self.err("files.find", {"path": self.d, "after": "/elsewhere/x"}).code, "invalid")
        self.assertEqual(self.err("files.find", {"path": self.d + "/a.txt"}).code, "invalid")

    def test_a_page_ends_on_its_scan_budget(self):
        with mock.patch.object(self.mod, "FIND_SCAN", 2):
            items, n, _ = self.all_pages({"path": self.d, "where": "_.name == \"4.py\""})
        self.assertEqual(self.rels(items), ["zz/4.py"])
        self.assertGreater(n, 3)

    def test_what_the_grants_refuse_inside_is_skipped_and_said(self):
        write_grants({"deny": [f"files.find({self.d}/sub/y/**)", f"files.find({self.d}/sub/y)"]})
        got = self.call("files.find", {"path": self.d}, L)
        rels = self.rels(got["items"])
        self.assertIn("sub/x/1.py", rels)
        self.assertFalse([r for r in rels if r.startswith("sub/y")])
        self.assertEqual([x["path"] for x in got["skipped"]], [self.d + "/sub/y"])
        self.assertIn("refuse", got["skipped"][0]["why"])
        self.assertIn("sub/y/z/3.py", self.rels(self.call("files.find", {"path": self.d}, U)["items"]))   # never you
        write_grants({"deny": [f"files.find({self.d}/zz/4.py)"]})
        rels = self.rels(self.call("files.find", {"path": self.d}, L)["items"])
        self.assertNotIn("zz/4.py", rels)
        self.assertIn("zz/loop", rels)

    def test_grovys_own_folders_are_skipped_for_anyone_but_you(self):
        own = os.path.realpath(core.state_dir())
        os.makedirs(own, exist_ok=True)
        top = os.path.dirname(own)
        got = self.call("files.find", {"path": top, "max_depth": 2}, L)
        self.assertFalse([e for e in got["items"] if e["path"].startswith(own + "/")])
        self.assertTrue(any(x["path"] == own for x in got["skipped"]), got["skipped"])

    def test_a_page_costs_what_it_reaches_not_the_whole_folder(self):
        """Review: each page lstat'ed, authorized (with a rule inside) and filtered every entry of the folder it
        resumed in: a 100k-entry folder with one deny took 21.8 s for 10 entries, and --where ran out of fuel. Now
        only the entries a page reaches are looked at, each counted against the scan budget."""
        big = os.path.join(self.d, "big")
        os.mkdir(big)
        for i in range(3000):
            os.close(os.open(os.path.join(big, f"f{i:05d}"), os.O_CREAT | os.O_WRONLY))
        write_grants({"deny": [f"files.find({big}/f02999)"]})
        from grovylib import fns
        decided, judged = [0], [0]
        real_decide, real_apply = self.store.registry.decide, fns.apply_list

        def decide(*a, **k):
            decided[0] += 1
            return real_decide(*a, **k)

        def apply_list(items, *a, **k):
            judged[0] += len(items)
            return real_apply(items, *a, **k)
        with mock.patch.object(self.store.registry, "decide", decide), mock.patch.object(fns, "apply_list", apply_list):
            got = self.call("files.find", {"path": big, "limit": 10, "where": "_.size >= 0"})
            self.assertEqual(len(got["items"]), 10)
            decided[0] = judged[0] = 0
            got = self.call("files.find", {"path": big, "limit": 10, "where": "_.size >= 0", "after": got["next"]})
        self.assertEqual(got["items"][0]["name"], "f00010")
        self.assertLess(decided[0], 100)   # (at most FIND_AHEAD past what it reaches)
        self.assertLess(judged[0], 100)
        with mock.patch.object(self.mod, "FIND_SCAN", 100):   # a where nothing passes: pages end on the budget
            got = self.call("files.find", {"path": big, "where": "_.size > 0"})
        self.assertEqual(got["items"], [])
        self.assertRegex(got["next"], "/big/f000[0-9][0-9]$")   # (a grants decision costs FIND_ASK lstats)

    def test_files_list_pages_by_name(self):
        names = [e["name"] for e in self.call("files.list", {"path": self.d})]
        got, after = [], None
        while True:
            page = self.call("files.list", {"path": self.d, "limit": 2, **({"after": after} if after else {})})
            if not page:
                break
            got += [e["name"] for e in page]
            after = page[-1]["name"]
        self.assertEqual(got, names)
        self.assertEqual(self.err("files.list", {"path": self.d, "after": "a", "sort_by": "_.size"}).code, "invalid")
        with mock.patch.object(self.mod, "ENTRIES_MAX", 3):
            e = self.err("files.list", {"path": self.d})
            self.assertEqual(e.data["next"], {"limit": 3, "after": names[2]})
            self.assertIn("--after", e.message)


def PluginWait(cond, t=5):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class TestFilesGet(FilesCase):
    def test_content_is_the_callers_stream(self):
        g = self.call("files.get", {"path": self.d + "/a.txt"})
        self.assertEqual((g["type"], g["size"]), ("file", 5))
        sid = g["content"]["$stream"]
        r = self.call("stream.get", {"stream": sid})
        self.assertEqual(base64.b64decode(r["data"]), b"hello")
        self.assertEqual(self.call("files.get", {"path": self.d + "/sub"})["content"], None)
        # the handle's origin is the caller's stream.new on that path: revoke it and every copy stops working
        write_grants({"deny": [f"stream.new({self.d}/**)"]})
        self.assertEqual(self.err("stream.get", {"stream": sid}, U).code, "denied")
        self.assertEqual(self.err("files.get", {"path": self.d + "/a.txt"}).code, "denied")

    def test_a_changed_file_is_a_conflict_never_other_bytes(self):
        g = self.call("files.get", {"path": self.d + "/a.txt"})
        with open(os.path.join(self.d, "a.txt"), "w") as f:
            f.write("HELLO!")
        self.assertEqual(self.err("stream.get", {"stream": g["content"]["$stream"]}).code, "conflict")

    def test_a_link_is_followed_and_missing_is_not_found(self):
        g = self.call("files.get", {"path": self.d + "/ln"})
        self.assertEqual((g["name"], g["type"]), ("a.txt", "file"))   # grovy:path is canonical: the target
        self.assertEqual(self.err("files.get", {"path": self.d + "/zz"}).code, "not_found")


class TestReviewFixes(FilesCase):
    """Adversarial review of shell-p1: each fails on the code before the fix."""

    def test_a_watch_never_follows_a_symlink_swapped_in_later(self):
        secret = os.path.join(self.d, "secret")
        os.mkdir(secret)
        open(os.path.join(secret, "id_rsa"), "w").close()
        pub = os.path.join(self.d, "pub")
        os.mkdir(pub)
        write_grants({"deny": [f"files.list({secret})", f"files.list({secret}/**)"]})
        with mock.patch.object(self.mod, "POLL", 0.05):
            sub = self.store.objects.subscribe(L, "files.list", {"path": pub})
            self.addCleanup(sub.close)
            self.assertEqual(sub.next(5)["result"], [])
            os.rmdir(pub)
            os.symlink(secret, pub)
            self.store.objects.invalidate("files:" + pub)
            m = sub.next(5)
            self.assertNotIn("result", m)
            self.assertEqual(m["error"]["code"], "conflict")
            self.assertNotIn("id_rsa", json.dumps(m))

    def test_core_recompute_checks_what_the_arguments_name_now(self):
        """Any caller-independent read with a path argument (objects._recompute), not only files.list."""
        seen = []
        self.store.registry.define("test.where.get", lambda c: seen.append(c.args["path"]) or c.args["path"],
                                   {"type": "object", "properties": {"path": {"$ref": "grovy:path"}}},
                                   read=True, caller_independent=True, depends=["tw"])
        real = os.path.join(self.d, "flip")   # a real folder when watched (its canonical path is itself)
        os.mkdir(real)
        sub = self.store.objects.subscribe(L, "test.where.get", {"path": real})
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(5)["result"], real)
        os.rmdir(real)
        os.symlink(os.path.join(self.d, "sub"), real)   # swapped for a link: the same argument names another folder
        self.store.objects.invalidate("tw")
        m = sub.next(5)
        self.assertEqual(m["error"]["code"], "conflict")
        self.assertNotIn("result", m)
        os.unlink(real)
        os.mkdir(real)   # back to what it named: the watch reads it again
        self.store.objects.invalidate("tw")
        self.assertEqual(sub.next(5)["result"], real)

    def test_a_listing_refuses_a_path_that_isnt_what_it_opened(self):
        api = self.host.apis["files"]
        os.mkdir(os.path.join(self.d, "sub", "inner"))
        os.symlink(os.path.join(self.d, "sub"), os.path.join(self.d, "lsub"))
        # what a canonical path turns into when a folder in it is swapped for a link after it was resolved
        for p in (os.path.join(self.d, "lsub"), os.path.join(self.d, "lsub", "inner")):
            with self.assertRaises(registry.CmdError) as c:
                self.mod.listing(api, p)
            self.assertEqual(c.exception.code, "conflict", p)
        self.assertEqual(len(self.mod.listing(api, os.path.join(self.d, "sub"))), 1)

    def test_a_watched_folder_is_never_evicted(self):
        with mock.patch.object(self.mod, "POLL", 0.05), mock.patch.object(self.mod, "UNWATCHED_MAX", 2):
            sub = self.store.objects.subscribe(L, "files.list", {"path": self.d})
            self.addCleanup(sub.close)
            sub.next(5)
            for _ in range(5):
                self.call("files.list", {"path": os.path.realpath(tempfile.mkdtemp(dir=TMP))})
            time.sleep(0.3)
            open(os.path.join(self.d, "new"), "w").close()
            m = sub.next(5)
            self.assertIsNotNone(m)
            self.assertIn("new", [e["name"] for e in m["result"]])

    def test_a_watched_folder_that_comes_back_is_noticed(self):
        import shutil
        with mock.patch.object(self.mod, "POLL", 0.05), mock.patch.object(self.mod, "GRACE", 0.2):
            sub = self.store.objects.subscribe(L, "files.list", {"path": self.d})
            self.addCleanup(sub.close)
            sub.next(5)
            shutil.rmtree(self.d)
            self.assertEqual(sub.next(5)["error"]["code"], "not_found")
            time.sleep(0.8)   # well past the grace: still followed, since it is watched
            os.mkdir(self.d)
            open(os.path.join(self.d, "back"), "w").close()
            m = sub.next(5)
            self.assertEqual([e["name"] for e in m["result"]], ["back"])

    def test_unwatched_and_huge_folders_cost_no_lstats(self):
        big = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        for i in range(30):
            open(os.path.join(big, str(i)), "w").close()
        calls = []
        real = os.lstat

        def counting(p, *a, **k):
            calls.append(p)
            return real(p, *a, **k)
        with mock.patch.object(self.mod, "FULL_MAX", 10), mock.patch.object(self.mod.os, "lstat", counting):
            self.mod.fingerprint(big)
        self.assertEqual(calls, [])   # over FULL_MAX: counted from the names, nothing lstat'ed
        with mock.patch.object(self.mod, "POLL", 0.05), mock.patch.object(self.mod, "GRACE", 0.1):
            self.call("files.list", {"path": big})   # a one-off listing: nobody watches
            self.assertTrue(PluginWait(lambda: big not in self.mod._tracked))
            self.assertTrue(PluginWait(lambda: self.mod._poller["thread"] is None))   # and the thread ends

    def test_the_poller_stops_when_the_plugin_is_unloaded(self):
        with mock.patch.object(self.mod, "POLL", 0.05):
            sub = self.store.objects.subscribe(L, "files.list", {"path": self.d})
            self.addCleanup(sub.close)
            sub.next(5)
            t = self.mod._poller["thread"]
            self.assertTrue(t.is_alive())
            with mock.patch("sys.stderr", io.StringIO()):
                self.host.unload("files")
            t.join(3)
            self.assertFalse(t.is_alive())


class SockCase(FilesCase):
    """A real socket server on the Store, as `grovy` reaches grovyd."""

    def setUp(self):
        super().setUp()
        from grovylib import identity
        self.store.panes = identity.Panes(self.store.dir, lambda: {})   # this process: "local"
        env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.store.dir})
        env.start()
        self.addCleanup(env.stop)
        self.srv = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.srv.store, self.srv.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def repl(self, text, as_json=False):
        out, err = io.StringIO(), io.StringIO()
        code = repl.from_stdin(io.StringIO(text), as_json=as_json, out=out, err=err)
        return code, out.getvalue(), err.getvalue()


class TestRepl(SockCase):
    def test_commands_history_and_twig(self):
        code, out, err = self.repl(f"files list {self.d} --where '_.size > 1000'\n"
                                   "$1.map(_.name)\n"
                                   "len($1) + 1\n"
                                   "_ * 10\n", as_json=True)
        self.assertEqual((code, err), (0, ""))
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual([e["name"] for e in lines[0]], ["big.bin", "sub"])
        self.assertEqual(lines[1:], [["big.bin", "sub"], 3, 30])

    def test_pipes_lets_and_names_inside_arguments(self):
        code, out, err = self.repl(f"let lim = 1000\n"
                                   f"files list {self.d} --where '_.size > lim' | _.map(_.name) | len\n"
                                   f"files list {self.d} | _.filter(_.type == \"link\") | _.0.target\n"
                                   f"files list {self.d} | _.filter(_.type == \"link\")\n"
                                   f"files get $3.0.path\n", as_json=True)
        self.assertEqual((code, err), (0, ""), out)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[:3], [1000, 2, "a.txt"])
        self.assertEqual(lines[4]["name"], "a.txt")   # $3 is the links' list: its first entry's path (a link: followed)

    def test_tables_and_errors_for_people(self):
        code, out, err = self.repl(f"files list {self.d}\n$7\nnosuch thing\n1/0\n")
        self.assertIn("NAME", out.splitlines()[0])
        self.assertIn("big.bin", out)
        self.assertIn("error not_found: no $7", err)
        self.assertIn("no command nosuch.thing", err)
        self.assertIn("error failed: twig: div_zero", err)
        self.assertEqual(code, 1)   # the last failing line's exit code

    def test_follow_prints_a_files_content(self):
        code, out, err = self.repl(f"files get {self.d}/a.txt\nfollow $1\n")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.endswith("hello"), out)

    def test_run_shows_confirms_destructive_and_stops_at_a_failure(self):
        calls = ('[{cmd: "files.list", args: {path: "%s"}}, '
                 '{cmd: "stream.remove", args: {writer: "%s"}}]' % (self.d, "0" * 32))
        code, out, err = self.repl(calls + "\nrun $1\n")
        self.assertIn("2. stream.remove", out)
        self.assertIn("(destructive)", out)
        self.assertIn("not confirmed: nothing ran", err)
        code, out, err = self.repl(calls + "\nrun --yes $1\n")
        self.assertIn("1 of 2 ran", err)
        self.assertIn("big.bin", out)   # what did run is shown (and kept as $2)
        self.assertEqual(code, 3)
        # a confirmed run, through the Repl's own prompt
        r = repl.Repl(out=io.StringIO(), err=io.StringIO(), confirm=lambda q: True)
        r.line(calls)
        r.line("run $1")
        self.assertIn("1 of 2 ran", r.err.getvalue())
        # yours alone: refused before anything is called
        r.line('run {cmd: "ask.list", args: {}}')
        self.assertIn("yours alone", r.err.getvalue())

    def test_watch_maps_on_the_server(self):
        def later():
            time.sleep(0.5)
            with open(os.path.join(self.d, "c"), "w") as f:
                f.write("x")
        with mock.patch.object(self.mod, "POLL", 0.05):
            threading.Thread(target=later, daemon=True).start()
            code, out, err = self.repl(f"let k = \"file\"\nwatch --count 2 files list {self.d} "
                                       "| _.filter(_.type == k) | len\n", as_json=True)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[1:], ["2", "3"])

    def test_an_ask_says_it_waits_on_the_phone(self):
        write_grants({"ask": ["files.list"]})

        def answer():
            for _ in range(200):
                with self.store.lock:
                    pend = [a for a in self.store.grant_asks.values() if a["status"] == "pending"]
                if pend:
                    self.store.ask_answer(pend[0]["id"], "allow")
                    return
                time.sleep(0.02)
        threading.Thread(target=answer, daemon=True).start()
        code, out, err = self.repl(f"files list {self.d} | len\n")
        self.assertIn("waiting on your phone: files.list", out)
        self.assertEqual(out.strip().splitlines()[-1], "4")


class TestReplReviewFixes(SockCase):
    def test_error_values_are_printed_safely_and_never_crash(self):
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        for v in ({"$err": "boom"}, {"$unknown": "r"}, {"$err": {"code": "c\x1b[31m", "message": "\x1b]0;x\x07m"}},
                  [{"$err": "nested"}], {"a": {"$unknown": 3}}):
            text = "\n".join(repl.render(v)) + repl.compact(v)
            self.assertNotIn("\x1b", text)
        r.error("c\x1b[2J", "\x1b]0;owned\x07")
        self.assertNotIn("\x1b", err.getvalue().replace("\x1b[31m", "").replace("\x1b[0m", ""))
        with mock.patch.object(repl.Repl, "_line", side_effect=AttributeError("x")):
            self.assertTrue(r.line("anything"))   # a bug is an error line, never the end of the shell

    def test_ctrl_c_ends_a_script(self):
        ran = []
        lines = iter(["files list /\n", "run --yes [{cmd: \"files.list\", args: {path: \"/\"}}]\n"])

        class Interrupting:
            def __iter__(self):
                return self

            def __next__(self):
                line = next(lines)
                if ran:
                    raise KeyboardInterrupt
                ran.append(line)
                return line
        code = repl.from_stdin(Interrupting(), out=io.StringIO(), err=io.StringIO())
        self.assertEqual((code, len(ran)), (130, 1))
        with mock.patch.object(repl.Repl, "_line", side_effect=KeyboardInterrupt):
            self.assertEqual(repl.from_stdin(io.StringIO("a\nb\n"), out=io.StringIO(), err=io.StringIO()), 130)

    def test_a_default_machine_leaves_twig_alone(self):
        out, err = io.StringIO(), io.StringIO()
        code = repl.from_stdin(io.StringIO("1 + 1\nlet a = 2\n@pc 1 + 1\n"), machine="pc", out=out, err=err)
        self.assertEqual(out.getvalue().splitlines()[0], "2")
        self.assertIn("a = 2", out.getvalue())
        self.assertIn("@pc goes before a command", err.getvalue())   # only an explicit @pc says so

    def test_quoted_words_stay_text_and_values_never_become_options(self):
        code, out, err = self.repl('let v = "--where=_.size > 0"\n'
                                   f"files list {self.d} $v\n"
                                   'let n = 1000\n'
                                   f"files list {self.d} --where '$n < _.size' | len\n"
                                   f"files list '{self.d}/$x'\n")
        self.assertIn("would read as an option", err)
        self.assertIn("2", out.splitlines())   # big.bin, sub: $n inside the quoted twig is the binding
        self.assertIn("$x: No such file", err)   # quoted: the literal text, not a REPL value

    def test_a_destructive_confirm_shows_the_arguments_whole(self):
        long = "x" * 400
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err, confirm=lambda q: False)
        r.line('[{cmd: "stream.remove", args: {writer: "%s"}}]' % long)
        r.line("run $1")
        self.assertIn(long, out.getvalue())

    def test_follow_on_a_terminal_shows_control_characters(self):
        with open(os.path.join(self.d, "esc"), "w") as f:
            f.write("a\x1b]0;owned\x07b\nnext\tline")

        class Tty(io.StringIO):
            def isatty(self):
                return True
        out = Tty()
        r = repl.Repl(out=out, err=io.StringIO())
        r.line(f"files get {self.d}/esc")
        r.line("follow $1")
        self.assertTrue(out.getvalue().endswith("a?]0;owned?b\nnext\tline"), repr(out.getvalue()))


@slow
class TestFilesOnAPeer(unittest.TestCase):
    """`--machine pc`: the hub forwards files.* to the peer like any command, and proxies the content's handle."""

    def setUp(self):
        import test_peers
        self.case = test_peers.TestPeerCommands("test_machine_lists_that_machines_own")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.addCleanup(self.case.tearDown)
        load_builtins(self.case.peer)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(os.path.join(self.d, "f.txt"), "w") as f:
            f.write("remote bytes")

    def test_list_get_and_read_through_the_hub(self):
        c = self.case
        got = c.call("files.list", {"path": self.d}, machine="pc")
        self.assertEqual([e["name"] for e in got], ["f.txt"])
        g = c.call("files.get", {"path": self.d + "/f.txt"}, machine="pc")
        sid = g["content"]["$stream"]
        r = c.call("stream.get", {"stream": sid})   # a hub handle, relayed from the peer
        self.assertEqual(base64.b64decode(r["data"]), b"remote bytes")
        local = c.call("files.list", {"path": self.d}, machine="pc", caller=registry.Caller("local"))
        self.assertEqual(len(local), 1)   # a forwarded caller other than you: the peer's session defaults
        # the hub's own grants bind first
        write_grants({"deny": ["files.*(pc)"]})
        with self.assertRaises(registry.CmdError) as e:
            c.call("files.list", {"path": self.d}, machine="pc", caller=registry.Caller("local"))
        self.assertEqual(e.exception.code, "denied")


# ------------------------------------------------------------------ phase 3: files.new / files.rename / files.remove
def read(p):
    with open(p, "rb") as f:
        return f.read()


class TestFilesNew(FilesCase):
    def test_a_file_from_text_empty_or_a_folder(self):
        got = self.call("files.new", {"path": self.d + "/n.txt", "text": "héllo"})
        self.assertEqual((got["name"], got["type"], got["size"]), ("n.txt", "file", 6))
        self.assertEqual(read(self.d + "/n.txt"), "héllo".encode())
        self.assertEqual(self.call("files.new", {"path": "e"}, registry.Caller("local", cwd=self.d))["size"], 0)
        self.assertEqual(self.call("files.new", {"path": self.d + "/f", "dir": True})["type"], "dir")
        self.assertTrue(os.path.isdir(self.d + "/f"))
        self.assertEqual([n for n in os.listdir(self.d) if n.startswith(".grovy-")], [])   # no temporary left

    def test_something_there_is_a_conflict_saying_what(self):
        e = self.err("files.new", {"path": self.d + "/a.txt", "text": "x"})
        self.assertEqual(e.code, "conflict")
        self.assertEqual((e.data["exists"]["type"], e.data["exists"]["size"]), ("file", 5))
        self.assertEqual(read(self.d + "/a.txt"), b"hello")
        self.assertEqual(self.err("files.new", {"path": self.d + "/sub", "dir": True}).code, "conflict")
        self.assertEqual(self.err("files.new", {"path": self.d + "/a.txt", "dir": True}).code, "conflict")
        self.assertEqual(self.err("files.new", {"path": self.d + "/sub", "text": "x", "if_absent": False}).code,
                         "conflict")
        # if_absent=false: a file is replaced whole and keeps its permissions; a folder already there is kept
        os.chmod(self.d + "/a.txt", 0o600)
        self.call("files.new", {"path": self.d + "/a.txt", "text": "new", "if_absent": False})
        self.assertEqual((read(self.d + "/a.txt"), stat.S_IMODE(os.stat(self.d + "/a.txt").st_mode)), (b"new", 0o600))
        self.assertEqual(self.call("files.new", {"path": self.d + "/sub", "dir": True, "if_absent": False})["type"],
                         "dir")

    def test_a_missing_folder_is_not_found_and_bad_mixes_invalid(self):
        self.assertEqual(self.err("files.new", {"path": self.d + "/no/x", "text": "x"}).code, "not_found")
        self.assertEqual(self.err("files.new", {"path": self.d + "/a.txt/x"}).code, "invalid")
        self.assertEqual(self.err("files.new", {"path": self.d + "/x", "dir": True, "text": "x"}).code, "invalid")
        # refused either way: "/" holds grovy's own folders, which the dispatcher denies (protect) before files.new's
        # own "not a name" check could say invalid
        self.assertIn(self.err("files.new", {"path": "/"}).code, ("invalid", "denied"))

    def test_a_link_is_replaced_never_written_through(self):
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(outside + "/target", "w") as f:
            f.write("keep")
        os.symlink(outside + "/target", self.d + "/out")
        self.assertEqual(self.err("files.new", {"path": self.d + "/out", "text": "x"}).data["exists"]["type"], "link")
        self.call("files.new", {"path": self.d + "/out", "text": "mine", "if_absent": False})
        self.assertEqual(read(outside + "/target"), b"keep")
        self.assertFalse(os.path.islink(self.d + "/out"))
        self.assertEqual(read(self.d + "/out"), b"mine")

    def test_from_a_stream_the_caller_can_read(self):
        s = self.call("stream.new", {"text": "streamed"})
        self.assertEqual(self.call("files.new", {"path": self.d + "/s", "from": s["id"]})["size"], 8)
        self.assertEqual(read(self.d + "/s"), b"streamed")
        # an open stream: read to its end
        o = self.call("stream.new", {"open": True})

        def feed():
            for part in ("one ", "two"):
                time.sleep(0.2)
                self.call("stream.send", {"writer": o["writer"], "text": part})
            self.call("stream.finish", {"writer": o["writer"]})
        threading.Thread(target=feed, daemon=True).start()
        self.call("files.new", {"path": self.d + "/o", "from": o["id"]})
        self.assertEqual(read(self.d + "/o"), b"one two")
        # a stream that fails: nothing is made, nothing left behind
        f = self.call("stream.new", {"open": True})
        self.call("stream.send", {"writer": f["writer"], "text": "half"})
        self.call("stream.finish", {"writer": f["writer"], "error": "broke"})
        self.assertEqual(self.err("files.new", {"path": self.d + "/f", "from": f["id"]}).code, "failed")
        self.assertFalse(os.path.exists(self.d + "/f"))
        # a stream the caller may not read (its grants on stream.get): denied, nothing made
        write_grants({"deny": ["stream.get"]})
        self.assertEqual(self.err("files.new", {"path": self.d + "/d", "from": s["id"]}).code, "denied")
        self.assertFalse(os.path.exists(self.d + "/d"))
        self.assertEqual([n for n in os.listdir(self.d) if n.startswith(".grovy-")], [])

    def test_a_stream_too_big_or_never_ending_is_refused(self):
        s = self.call("stream.new", {"text": "x" * 100})
        with mock.patch.object(self.mod, "NEW_MAX", 10):
            self.assertEqual(self.err("files.new", {"path": self.d + "/b", "from": s["id"]}).code, "invalid")
        o = self.call("stream.new", {"open": True})
        real = plugins.PluginCall.__init__

        def short(pc, call, deadline):   # a call with 2.5 s to answer
            real(pc, call, time.monotonic() + 2.5)
        with mock.patch.object(plugins.PluginCall, "__init__", short):
            self.assertEqual(self.err("files.new", {"path": self.d + "/never", "from": o["id"]}).code, "unavailable")
        self.assertFalse(os.path.exists(self.d + "/never"))


class TestFilesRename(FilesCase):
    def test_rename_and_move(self):
        got = self.call("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/sub/b.txt"})
        self.assertEqual((got["path"], got["size"]), (self.d + "/sub/b.txt", 5))
        self.assertFalse(os.path.exists(self.d + "/a.txt"))
        self.call("files.rename", {"path": "sub", "to": "sub2"}, registry.Caller("local", cwd=self.d))
        self.assertEqual(read(self.d + "/sub2/b.txt"), b"hello")

    def test_something_there_is_a_conflict_unless_replacing(self):
        e = self.err("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/big.bin"})
        self.assertEqual((e.code, e.data["exists"]["size"]), ("conflict", 5000))
        self.assertEqual(read(self.d + "/a.txt"), b"hello")
        os.mkdir(self.d + "/other")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/sub", "to": self.d + "/other"}).code,
                         "conflict")
        self.call("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/big.bin", "if_absent": False})
        self.assertEqual(read(self.d + "/big.bin"), b"hello")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/big.bin", "to": self.d + "/sub",
                                                   "if_absent": False}).code, "conflict")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/sub", "to": self.d + "/sub/in"}).code,
                         "invalid")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/nope", "to": self.d + "/x"}).code, "not_found")

    def test_without_renameat2_it_still_never_replaces(self):
        with mock.patch.object(self.mod, "_renameat2", [None]):
            self.assertEqual(self.err("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/big.bin"}).code,
                             "conflict")
            os.mkdir(self.d + "/empty")
            self.assertEqual(self.err("files.rename", {"path": self.d + "/sub", "to": self.d + "/empty"}).code,
                             "conflict")
            self.call("files.rename", {"path": self.d + "/ln", "to": self.d + "/ln2"})
            self.assertEqual(os.readlink(self.d + "/ln2"), "a.txt")
            self.call("files.new", {"path": self.d + "/t", "text": "x"})
            self.assertEqual(self.err("files.new", {"path": self.d + "/t", "text": "y"}).code, "conflict")

    def test_a_link_is_moved_itself(self):
        self.call("files.rename", {"path": self.d + "/ln", "to": self.d + "/sub/ln"})
        self.assertEqual(os.readlink(self.d + "/sub/ln"), "a.txt")   # as written: now dangling, never resolved
        self.assertEqual(read(self.d + "/a.txt"), b"hello")

    def test_another_file_system_is_a_conflict_with_the_steps(self):
        e = None
        if os.path.isdir("/dev/shm") and os.stat("/dev/shm").st_dev != os.stat(self.d).st_dev:
            shm = tempfile.mkdtemp(dir="/dev/shm")
            self.addCleanup(shutil.rmtree, shm, True)
            e = self.err("files.rename", {"path": self.d + "/a.txt", "to": shm + "/a.txt"})
            self.assertEqual(e.code, "conflict")
            self.assertFalse(os.path.exists(shm + "/a.txt"))
        with mock.patch.object(self.mod, "_rename_noreplace", side_effect=OSError(errno.EXDEV, "cross")):
            e = self.err("files.rename", {"path": self.d + "/sub", "to": self.d + "/x"})   # (a bind mount)
        self.assertEqual(e.code, "conflict")
        self.assertTrue(e.data["cross_device"])
        self.assertEqual([s["cmd"] for s in e.data["steps"]], ["transfer.new", "files.remove"])
        self.assertEqual(e.data["steps"][1]["args"], {"path": self.d + "/sub", "recursive": True})


class TestFilesRemove(FilesCase):
    def test_a_file_a_link_itself_and_an_empty_folder(self):
        self.assertEqual(self.call("files.remove", {"path": self.d + "/ln"}),
                         {"path": self.d + "/ln", "type": "link", "removed": 1})
        self.assertEqual(read(self.d + "/a.txt"), b"hello")   # the link went, never its target
        os.symlink(self.d + "/sub", self.d + "/lsub")
        self.call("files.remove", {"path": self.d + "/lsub/"})   # a trailing slash still names the link
        self.assertTrue(os.path.isdir(self.d + "/sub"))
        self.call("files.remove", {"path": self.d + "/a.txt"})
        self.assertFalse(os.path.exists(self.d + "/a.txt"))
        self.call("files.remove", {"path": self.d + "/sub"})
        self.assertEqual(self.err("files.remove", {"path": self.d + "/sub"}).code, "not_found")
        self.assertTrue(self.store.registry.get("files.remove").destructive)

    def test_a_folder_needs_recursive_which_never_follows_a_link(self):
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(outside + "/keep", "w") as f:
            f.write("k")
        os.makedirs(self.d + "/sub/deep/er")
        with open(self.d + "/sub/deep/er/f", "w") as f:
            f.write("f")
        os.symlink(outside, self.d + "/sub/deep/out")
        e = self.err("files.remove", {"path": self.d + "/sub"})
        self.assertEqual(e.code, "conflict")
        self.assertTrue(os.path.exists(self.d + "/sub/deep/er/f"))
        got = self.call("files.remove", {"path": self.d + "/sub", "recursive": True})
        self.assertEqual(got, {"path": self.d + "/sub", "type": "dir", "removed": 5})
        self.assertFalse(os.path.exists(self.d + "/sub"))
        self.assertEqual(read(outside + "/keep"), b"k")

    @unittest.skipIf(os.geteuid() == 0, "root removes anything")
    def test_partial_failure_lists_what_remains(self):
        os.makedirs(self.d + "/sub/locked")
        for n in ("x", "y"):
            open(self.d + f"/sub/locked/{n}", "w").close()
        open(self.d + "/sub/free", "w").close()
        os.chmod(self.d + "/sub/locked", 0o500)   # its files can't be unlinked
        self.addCleanup(os.chmod, self.d + "/sub/locked", 0o700)
        e = self.err("files.remove", {"path": self.d + "/sub", "recursive": True})
        self.assertEqual(e.code, "failed")
        self.assertEqual(sorted(r["path"] for r in e.data["remaining"]),
                         [self.d + "/sub/locked/x", self.d + "/sub/locked/y"])
        self.assertEqual((e.data["removed"], e.data["more"]), (1, 0))
        self.assertFalse(os.path.exists(self.d + "/sub/free"))
        self.assertTrue(os.path.exists(self.d + "/sub/locked/x"))

    def test_a_mount_point_is_never_crossed(self):
        real = os.stat
        inner = self.d + "/sub/m"
        os.makedirs(inner)
        open(inner + "/f", "w").close()

        def other_dev(p, *a, **k):
            st = real(p, *a, **k)
            if p == "m":   # (lstat'ed from its parent's descriptor) as if another file system were mounted there
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1) + tuple(st)[3:])
            return st
        with mock.patch.object(self.mod.os, "stat", other_dev):
            e = self.err("files.remove", {"path": self.d + "/sub", "recursive": True})
        self.assertEqual(e.data["remaining"][0]["path"], inner)
        self.assertTrue(os.path.exists(inner + "/f"))


class TestFilesWriteAuthority(FilesCase):
    def test_grants_see_the_entry_on_path_and_to(self):
        write_grants({"deny": [f"files.remove({self.d}/sub)", f"files.rename({self.d}/sub/**)",
                               f"files.new({self.d}/sub/**)", f"files.remove({self.d}/a.txt)"]})
        self.assertEqual(self.err("files.remove", {"path": self.d + "/sub"}).code, "denied")
        self.assertEqual(self.err("files.remove", {"path": self.d + "/sub/../sub"}).code, "denied")
        self.assertEqual(self.err("files.new", {"path": self.d + "/sub/x"}).code, "denied")
        os.symlink(self.d + "/sub", self.d + "/alias")
        self.assertEqual(self.err("files.new", {"path": self.d + "/alias/x"}).code, "denied")   # its folder canonical
        self.assertEqual(self.err("files.rename", {"path": self.d + "/big.bin", "to": self.d + "/sub/b"}).code,
                         "denied")   # on `to`
        self.assertEqual(self.err("files.rename", {"path": self.d + "/sub/c", "to": self.d + "/c"}).code,
                         "denied")   # on `path`
        # the link is its own entry: a rule on its target doesn't cover it, and removing it leaves the target
        self.assertEqual(self.err("files.remove", {"path": self.d + "/a.txt"}).code, "denied")
        self.call("files.remove", {"path": self.d + "/ln"})
        self.assertTrue(os.path.exists(self.d + "/a.txt"))
        self.call("files.new", {"path": self.d + "/sub/x"}, U)   # never you
        self.assertFalse(os.path.exists(self.d + "/big.bin.x"))

    def test_a_folder_swapped_after_it_was_resolved_is_a_conflict(self):
        """The parent is opened O_NOFOLLOW and checked to be the canonical path the grants saw."""
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.mkdir(outside + "/in")
        for v in ("/victim", "/in/victim"):
            with open(outside + v, "w") as f:
                f.write("keep")
        t = self.store.registry.types["grovy:entry"]
        real = t.resolve
        flip = self.d + "/flip"

        def swap_after(value, call, path):
            got = real(value, call, path)
            if got.startswith(flip + "/") and os.path.isdir(flip) and not os.path.islink(flip):
                shutil.rmtree(flip)
                os.symlink(outside, flip)
            return got
        # the folder itself swapped (O_NOFOLLOW), or one above it (only the descriptor's own path tells)
        for under in ("", "/in"):
            for cmd, args in (("files.new", {"text": "evil"}), ("files.remove", {}), ("files.rename", {}),
                              ("files.new", {"text": "evil", "if_absent": False})):
                os.makedirs(flip + under, exist_ok=True)
                with open(flip + under + "/victim", "w") as f:
                    f.write("inside")
                a = dict(args, path=flip + under + "/victim")
                if cmd == "files.rename":
                    a["to"] = self.d + "/moved"
                with mock.patch.object(t, "resolve", swap_after):
                    self.assertEqual(self.err(cmd, a).code, "conflict", (under, cmd))
                for v in ("/victim", "/in/victim"):
                    self.assertEqual(read(outside + v), b"keep", (under, cmd))
                self.assertEqual(sorted(os.listdir(outside)), ["in", "victim"], cmd)
                self.assertEqual(sorted(os.listdir(outside + "/in")), ["victim"], cmd)
                os.unlink(flip)

    def test_a_live_listing_hears_at_once(self):
        with mock.patch.object(self.mod, "POLL", 60):   # not the poller: the write invalidates
            sub = self.store.objects.subscribe(L, "files.list", {"path": self.d})
            self.addCleanup(sub.close)
            sub.next(5)
            inner = self.store.objects.subscribe(L, "files.list", {"path": self.d + "/sub"})
            self.addCleanup(inner.close)
            inner.next(5)
            self.call("files.new", {"path": self.d + "/sub/n", "text": "1"})
            self.assertEqual([e["name"] for e in inner.next(3)["result"]], ["n"])
            self.call("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/b.txt"})
            self.assertIn("b.txt", [e["name"] for e in sub.next(3)["result"]])
            self.call("files.remove", {"path": self.d + "/sub", "recursive": True})
            self.assertEqual(inner.next(3)["error"]["code"], "not_found")
            self.assertNotIn("sub", [e["name"] for e in sub.next(3)["result"]])


class TestOwnFolders(FilesCase):
    """grovy's own folders (its settings, its state) are the user's alone: a session, a local program, a rule (yours
    too) or another machine's caller can't read or change them through any command taking a path (review finding:
    files.new wrote grants.json and a plugin, files.rename moved a file into them, files.get read the login token)."""

    def setUp(self):
        super().setUp()
        self.cfg = os.path.realpath(core.config_dir())
        os.makedirs(self.cfg + "/plugins", exist_ok=True)
        self.state = os.path.realpath(core.state_dir())
        self.secret = os.path.join(self.state, "secret-for-test")
        with open(self.secret, "w") as f:
            f.write("TOKEN")
        self.addCleanup(os.unlink, self.secret)
        for p in (self.cfg + "/plugins/evil.py", self.cfg + "/custom.js"):
            self.addCleanup(lambda p=p: os.path.exists(p) and os.unlink(p))
        self.others = [L, registry.Caller("session", "a"), registry.Caller.for_rule("r1", registry.Caller("session", "a")),
                       registry.Caller.for_rule("r2", U), registry.Caller("peer:hub/session:a")]
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)

    def test_nobody_but_you_reads_or_writes_them(self):
        os.symlink(self.state, self.d + "/alias")   # a symlink to them is them (paths are canonical)
        with open(self.d + "/g.json", "w") as f:
            f.write('{"allow": ["*"]}')
        attempts = [("files.new", {"path": grants.path(), "text": '{"allow": ["*"]}', "if_absent": False}),
                    ("files.new", {"path": self.cfg + "/plugins/evil.py", "text": "def setup(g): pass"}),
                    ("files.new", {"path": self.cfg + "/custom.js", "text": "x"}),
                    ("files.rename", {"path": self.d + "/g.json", "to": grants.path(), "if_absent": False}),
                    ("files.rename", {"path": self.secret, "to": self.d + "/stolen"}),
                    ("files.get", {"path": self.secret}),
                    ("files.get", {"path": self.d + "/alias/secret-for-test"}),
                    ("files.list", {"path": self.state}),
                    ("files.list", {"path": self.cfg + "/plugins"}),
                    ("files.remove", {"path": self.secret}),
                    ("stream.new", {"path": self.secret})]
        for caller in self.others:
            for cmd, args in attempts:
                e = self.err(cmd, args, caller)
                self.assertEqual(e.code, "denied", (caller.principal, cmd, args))
                self.assertIn("grovy's", e.message)
        self.assertFalse(os.path.exists(self.cfg + "/plugins/evil.py"))
        self.assertFalse(os.path.exists(grants.path()))
        self.assertTrue(os.path.exists(self.d + "/g.json"))
        self.assertEqual(read(self.secret), b"TOKEN")
        # grants can't open them up: they aren't the grants' to give
        write_grants({"allow": ["*", f"files.get({self.state}/**)"]})
        self.assertEqual(self.err("files.get", {"path": self.secret}, registry.Caller("session", "a")).code, "denied")
        # the folders above them are still listable, and you keep every access
        self.assertIn("grovy", [e["name"] for e in self.call("files.list", {"path": os.path.dirname(self.cfg)})])
        self.assertEqual(self.call("files.get", {"path": self.secret}, U)["type"], "file")
        self.call("files.new", {"path": self.cfg + "/custom.js", "text": "mine"}, U)
        self.assertEqual(read(self.cfg + "/custom.js"), b"mine")

    def test_the_helper(self):
        from grovylib import protect
        self.assertIsNotNone(protect.why(self.secret))
        self.assertIsNotNone(protect.why(self.cfg))
        self.assertIsNone(protect.why(os.path.dirname(self.cfg)))   # a folder above: listing it shows a name
        self.assertIsNotNone(protect.why(os.path.dirname(self.cfg), tree=True))   # ... but not all that is in it
        self.assertIsNone(protect.why(self.d, tree=True))
        roots = [p for p, _ in protect.roots()]
        self.assertIn(self.cfg, roots)
        self.assertIn(self.state, roots)
        st = os.stat(self.state)
        self.assertIn((st.st_dev, st.st_ino), protect.ids())


class TestFilesWriteRepl(SockCase):
    def test_new_rename_remove_from_the_repl(self):
        code, out, err = self.repl(f"files new {self.d}/r.txt --text hi\n"
                                   f"stream new --text streamed\n"
                                   f"files new {self.d}/s.txt --from $2.stream\n"
                                   f"files rename {self.d}/r.txt {self.d}/q.txt\n"
                                   f"files new {self.d}/q.txt\n"
                                   f"files remove {self.d}/q.txt\n", as_json=True)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[0]["size"], 2)
        self.assertEqual(read(self.d + "/s.txt"), b"streamed")   # a handle in a command's words is its id
        self.assertEqual(lines[3]["name"], "q.txt")
        self.assertEqual(lines[4]["error"]["code"], "conflict")
        self.assertEqual(lines[5]["removed"], 1)
        self.assertEqual(code, 5)   # the last failing line's: the conflict

    def test_a_destructive_command_asks_first_when_interactive(self):
        asked = []
        r = repl.Repl(out=io.StringIO(), err=io.StringIO(), interactive=True,
                      confirm=lambda q: asked.append(q) or False)
        r.line(f"files remove {self.d}/a.txt")
        self.assertIn("not confirmed", r.err.getvalue())
        self.assertIn('"path"', asked[0])
        self.assertTrue(os.path.exists(self.d + "/a.txt"))
        r.line(f"files remove --yes {self.d}/a.txt")
        self.assertFalse(os.path.exists(self.d + "/a.txt"))
        self.assertEqual(len(asked), 1)


@slow
class TestFilesWriteOnAPeer(TestFilesOnAPeer):
    test_list_get_and_read_through_the_hub = None   # (its setUp only)

    def test_new_rename_remove_through_the_hub(self):
        c = self.case
        got = c.call("files.new", {"path": self.d + "/n.txt", "text": "made there"}, machine="pc")
        self.assertEqual(got["size"], 10)
        with self.assertRaises(registry.CmdError) as e:
            c.call("files.new", {"path": self.d + "/n.txt"}, machine="pc")
        self.assertEqual((e.exception.code, e.exception.data["exists"]["type"]), ("conflict", "file"))
        c.call("files.rename", {"path": self.d + "/n.txt", "to": self.d + "/m.txt"}, machine="pc")
        self.assertEqual(read(self.d + "/m.txt"), b"made there")
        os.symlink(self.d + "/m.txt", self.d + "/ln")
        self.assertEqual(c.call("files.remove", {"path": self.d + "/ln"}, machine="pc")["type"], "link")
        self.assertTrue(os.path.exists(self.d + "/m.txt"))
        write_grants({"deny": ["files.remove(pc)"]})   # the hub's own grants bind first (the machine is a resource)
        with self.assertRaises(registry.CmdError) as e:
            c.call("files.remove", {"path": self.d + "/m.txt"}, machine="pc", caller=registry.Caller("local"))
        self.assertEqual(e.exception.code, "denied")
        self.assertTrue(os.path.exists(self.d + "/m.txt"))


class TestEntryType(FilesCase):
    def test_an_entry_is_its_folder_canonical_and_its_last_part_as_given(self):
        os.symlink(self.d + "/sub", self.d + "/alias")

        def res(v, cwd=self.d):
            got = self.store.registry.resolve(self.store, "files.remove", {"path": v}, registry.Caller("local", cwd=cwd))
            return got[0][1]
        self.assertEqual(res("ln"), self.d + "/ln")                 # the link, not a.txt
        self.assertEqual(res("alias"), self.d + "/alias")
        self.assertEqual(res("alias/x"), self.d + "/sub/x")         # a link above it is followed
        self.assertEqual(res("alias/"), self.d + "/alias")          # trailing slashes dropped
        self.assertEqual(res("sub/../ln"), self.d + "/ln")
        self.assertEqual(res("/"), "/")
        for bad in ("x\0y", "alias/.", "..", "/..", "sub/.."):   # . and .. would name a whole folder by where you stand
            with self.assertRaises(registry.CmdError) as c:
                res(bad)
            self.assertEqual(c.exception.code, "invalid", bad)


class TestFilesWriteReview(FilesCase):
    def test_a_long_recursive_remove_stops_in_time_and_says_so(self):
        os.makedirs(self.d + "/sub/a")
        for i in range(20):
            open(self.d + f"/sub/a/{i}", "w").close()
        real = plugins.PluginCall.__init__

        def past(pc, call, deadline):   # a call whose time is already up (3 s are kept to answer)
            real(pc, call, time.monotonic() + 2.9)
        with mock.patch.object(plugins.PluginCall, "__init__", past):
            e = self.err("files.remove", {"path": self.d + "/sub", "recursive": True})
        self.assertEqual(e.code, "failed")
        self.assertIn("out of time", e.data["remaining"][0]["why"])
        self.assertTrue(os.path.isdir(self.d + "/sub"))
        self.call("files.remove", {"path": self.d + "/sub", "recursive": True})   # again: it finishes
        self.assertFalse(os.path.exists(self.d + "/sub"))

    def test_an_ok_covers_the_entry_shown_never_one_put_in_its_place(self):
        write_grants({"ask": ["files.remove"]})
        answered = []

        def answer():
            for _ in range(400):
                with self.store.lock:
                    pend = [a for a in self.store.grant_asks.values() if a["status"] == "pending"]
                if pend:
                    if not answered:   # the file is replaced by another while you look at the ask, then you say yes
                        os.unlink(self.d + "/a.txt")
                        with open(self.d + "/a.txt", "w") as f:
                            f.write("another")
                        self.store.ask_answer(pend[0]["id"], "allow")
                    else:
                        self.store.ask_answer(pend[0]["id"], "deny")
                    answered.append(pend[0]["id"])
                    if len(answered) == 2:
                        return
                time.sleep(0.02)
        threading.Thread(target=answer, daemon=True).start()
        e = self.err("files.remove", {"path": self.d + "/a.txt"}, registry.Caller("local", cwd="/"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(len(answered), 2)   # asked again about the new one, which you refused
        self.assertEqual(read(self.d + "/a.txt"), b"another")


class TestReplCommandListError(SockCase):
    def test_a_failing_command_list_is_said_not_taken_for_no_command(self):
        r = repl.Repl(out=io.StringIO(), err=io.StringIO())
        real = cmdclient.call

        def busy(name, *a, **k):
            if name == "command.list":
                raise cmdclient.CommandError("unavailable", "grovyd is busy")
            return real(name, *a, **k)
        with mock.patch.object(cmdclient, "call", busy):
            r.line(f"watch --count 1 files list {self.d}")
            r.line(f"files list {self.d}")
        self.assertEqual(r.err.getvalue().count("grovyd is busy"), 2, r.err.getvalue())



class TestFilesWriteReview2(FilesCase):
    """Adversarial review of shell-p3: each fails on the code before the fix."""

    def test_a_bind_mount_inside_is_never_emptied(self):
        """A bind mount of the same file system (same device) inside the tree: only mountinfo tells."""
        out = self.d + "/outside"
        os.makedirs(out)
        with open(out + "/precious", "w") as f:
            f.write("x")
        t = self.d + "/t"
        os.makedirs(t + "/mnt")
        open(t + "/plain", "w").close()
        real = self.mod._mounts_below
        with mock.patch.object(self.mod, "_mounts_below", lambda p: (real(p) or set()) | {t + "/mnt"}), \
                mock.patch.object(self.mod.os, "stat", self._as_mount(t + "/mnt", out)):
            e = self.err("files.remove", {"path": t, "recursive": True})
        self.assertEqual(e.code, "failed")
        self.assertEqual([r["path"] for r in e.data["remaining"]], [t + "/mnt"])
        self.assertIn("mount point", e.data["remaining"][0]["why"])
        self.assertFalse(os.path.exists(t + "/plain"))
        with mock.patch.object(self.mod, "_mounts_below", lambda p: {t}):   # the path itself a mount point
            self.assertEqual(self.err("files.remove", {"path": t, "recursive": True}).code, "conflict")
        with mock.patch.object(self.mod, "_mounts_below", lambda p: None), mock.patch.object(self.mod.sys, "platform",
                                                                                            "linux"):
            self.assertEqual(self.err("files.remove", {"path": t, "recursive": True}).code, "failed")
        self.assertTrue(os.path.exists(t + "/mnt"))

    def _as_mount(self, mnt, src):
        """os.stat as if `src` were bind-mounted on `mnt`: the mount point shows the mounted folder's (dev, ino)."""
        real = os.stat

        def fake(p, *a, **k):
            if p == mnt:
                return real(src)
            return real(p, *a, **k)
        return fake

    def test_mountinfo_is_read(self):
        if not os.path.exists("/proc/self/mountinfo"):
            self.skipTest("no /proc")
        self.assertIn("/proc", self.mod._mounts_below("/"))
        self.assertEqual(self.mod._unescape_mount("/a\\040b"), "/a b")

    def test_a_link_across_file_systems_is_never_a_copy_of_its_target(self):
        os.makedirs(self.d + "/bigdir/inner")
        os.symlink(self.d + "/bigdir", self.d + "/lnk")
        with mock.patch.object(self.mod, "_rename_noreplace", side_effect=OSError(errno.EXDEV, "cross")):
            e = self.err("files.rename", {"path": self.d + "/lnk", "to": self.d + "/x"})
        self.assertEqual((e.code, e.data["steps"], e.data["link"]), ("conflict", [], self.d + "/bigdir"))
        self.assertIn("a link", e.message)

    def test_a_rule_inside_a_folder_holds_against_the_folder(self):
        keep = self.d + "/sub/keep"
        os.mkdir(keep)
        open(keep + "/precious", "w").close()
        write_grants({"deny": [f"files.remove({keep}/**)", f"files.rename({keep}/**)"],
                      "ask": [f"files.remove({self.d}/sub/asked)"]})
        self.assertEqual(self.err("files.remove", {"path": self.d + "/sub", "recursive": True}).code, "denied")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/sub", "to": self.d + "/moved"}).code, "denied")
        self.assertTrue(os.path.exists(keep + "/precious"))
        # into a folder a rule protects below
        os.mkdir(self.d + "/free")
        self.assertEqual(self.err("files.rename", {"path": self.d + "/free", "to": keep + "/free"}).code, "denied")
        # an ask on something inside: refused here (it can't ask mid-call), saying so
        write_grants({"ask": [f"files.remove({self.d}/sub/keep)"]})
        e = self.err("files.remove", {"path": self.d + "/sub", "recursive": True})
        self.assertEqual((e.code, e.data["decision"]), ("denied", "ask"))
        # a rule elsewhere doesn't get in the way, nor does an allow that covers the whole folder; never you
        write_grants({"deny": [f"files.remove({self.d}/other/**)"], "allow": [f"files.remove({self.d}/**)"],
                      "defaults": False})
        self.call("files.remove", {"path": self.d + "/free", "recursive": True})
        write_grants({"deny": [f"files.remove({keep}/**)"]})
        self.call("files.remove", {"path": self.d + "/sub", "recursive": True}, U)
        self.assertFalse(os.path.exists(self.d + "/sub"))

    def test_grants_tree_matching(self):
        from grovylib import grants as g
        c = registry.Caller("local")
        rule = lambda t: g.Rule(t)   # noqa: E731
        self.assertTrue(rule("files.remove(/d/sub/keep/**)").matches_tree("files.remove", "/d/sub", c, "deny"))
        self.assertTrue(rule("files.remove(/d/s*)").matches_tree("files.remove", "/d", c, "ask"))
        self.assertFalse(rule("files.remove(/e/**)").matches_tree("files.remove", "/d", c, "deny"))
        self.assertTrue(rule("files.remove(/d/**)").matches_tree("files.remove", "/d/x", c, "allow"))
        self.assertFalse(rule("files.remove(/d/*)").matches_tree("files.remove", "/d/x", c, "allow"))
        self.assertFalse(rule("files.remove(/d/x)").matches_tree("files.remove", "/d/x", c, "allow"))
        self.assertTrue(rule("files.remove").matches_tree("files.remove", "/d/x", c, "allow"))

    def test_a_deep_tree_holds_few_descriptors(self):
        top = self.d + "/deep"
        os.mkdir(top)
        fd = os.open(top, os.O_RDONLY)
        for _ in range(150):
            os.mkdir("d", dir_fd=fd)
            open("f", "w", opener=lambda n, fl: os.open(n, fl, dir_fd=fd)).close()
            nfd = os.open("d", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        os.close(fd)
        base = len(os.listdir("/proc/self/fd"))   # (what earlier tests left open in this process)
        most = [0]
        real = os.listdir

        def spy(x):
            most[0] = max(most[0], len(os.listdir("/proc/self/fd")) if x != "/proc/self/fd" else 0)
            return real(x)
        with mock.patch.object(self.mod, "OPEN_MAX", 8), mock.patch.object(self.mod.os, "listdir", spy):
            got = self.call("files.remove", {"path": top, "recursive": True})
        self.assertEqual(got["removed"], 301)
        self.assertFalse(os.path.exists(top))
        # at most OPEN_MAX + a few more than before the walk (counted from a baseline: in a full run other tests'
        # threads and sockets are open too, and the count moves a little while the walk runs)
        self.assertLess(most[0] - base, 8 + 20)

    def test_a_deep_tree_moved_meanwhile_stops(self):
        top = self.d + "/deep"
        os.makedirs(top + "/a/b/c/d")
        os.makedirs(self.d + "/else")
        open(self.d + "/else/keep", "w").close()
        real = os.open
        moved = []

        def move_on_reopen(p, *a, **k):
            if p == ".." and not moved:   # coming back up: the folder it is leaving was moved elsewhere meanwhile
                os.rename(top + "/a/b/c/d", self.d + "/else/d")
                moved.append(1)
            return real(p, *a, **k)
        with mock.patch.object(self.mod, "OPEN_MAX", 1), mock.patch.object(self.mod.os, "open", move_on_reopen):
            e = self.err("files.remove", {"path": top, "recursive": True})
        self.assertTrue(moved)
        self.assertIn("stopped", e.data["remaining"][-1]["why"])
        self.assertTrue(os.path.exists(self.d + "/else/keep"))   # never what the walk wasn't in
        self.assertTrue(os.path.isdir(top + "/a/b/c"))

    def test_a_folder_swapped_in_under_its_name_is_not_removed(self):
        top = self.d + "/deep"
        os.makedirs(top + "/a/b")
        real = os.stat
        seen = []

        def swap(p, *a, **k):
            if p == "b":
                seen.append(1)
                if len(seen) == 2:   # coming back to remove b, emptied: another (empty) folder has taken its name
                    os.rename(top + "/a/b", self.d + "/b-moved")
                    os.mkdir(top + "/a/b")
            return real(p, *a, **k)
        with mock.patch.object(self.mod.os, "stat", swap):
            e = self.err("files.remove", {"path": top, "recursive": True})
        self.assertIn("another folder", e.data["remaining"][0]["why"])
        self.assertTrue(os.path.isdir(top + "/a/b"))

    def test_a_replacing_write_is_private_until_renamed(self):
        sec = self.d + "/secret"
        with open(sec, "w") as f:
            f.write("old")
        os.chmod(sec, 0o600)
        o = self.call("stream.new", {"open": True})
        self.call("stream.send", {"writer": o["writer"], "text": "NEW SECRET"})
        seen = []

        def look():
            time.sleep(0.5)
            for n in os.listdir(self.d):
                if n.startswith(".grovy-"):
                    seen.append(stat.S_IMODE(os.stat(os.path.join(self.d, n)).st_mode))
            self.call("stream.finish", {"writer": o["writer"]})
        threading.Thread(target=look, daemon=True).start()
        self.call("files.new", {"path": sec, "from": o["id"], "if_absent": False})
        self.assertEqual(seen, [0o600])
        self.assertEqual(stat.S_IMODE(os.stat(sec).st_mode), 0o600)
        new = self.call("files.new", {"path": self.d + "/pub", "text": "x"})   # a new file: what the umask gives
        self.assertEqual(int(new["mode"], 8), 0o666 & ~self.mod._umask())

    def test_dot_and_dotdot_home_and_grovys_folders_are_refused(self):
        os.makedirs(self.d + "/p/q")
        c = registry.Caller("local", cwd=self.d + "/p/q")
        self.assertEqual(self.err("files.remove", {"path": "..", "recursive": True}, c).code, "invalid")
        self.assertEqual(self.err("files.rename", {"path": ".", "to": self.d + "/z"}, c).code, "invalid")
        self.assertTrue(os.path.isdir(self.d + "/p/q"))
        home = os.path.realpath(tempfile.mkdtemp(dir=TMP))   # (never the real one: a failing test would remove it)
        os.mkdir(home + "/me")
        with mock.patch.object(self.mod, "_home", lambda: home + "/me"):
            for p in (home + "/me", home, os.path.realpath(core.state_dir()), os.path.realpath(core.config_dir())):
                os.makedirs(p, exist_ok=True)
                e = self.err("files.remove", {"path": p, "recursive": True})
                self.assertEqual(e.code, "denied", p)
                self.assertTrue(os.path.isdir(p))
            self.assertEqual(self.err("files.rename", {"path": home + "/me", "to": home + "/old"}).code, "denied")
        self.assertTrue(os.path.isdir(home + "/me"))

    def test_renaming_onto_another_name_of_the_same_file_says_so(self):
        os.link(self.d + "/a.txt", self.d + "/hl")
        e = self.err("files.rename", {"path": self.d + "/a.txt", "to": self.d + "/hl", "if_absent": False})
        self.assertEqual((e.code, e.data["same_file"]), ("conflict", True))

    def test_stale_temporary_files_are_cleaned_never_others(self):
        old = self.d + "/.grovy-0123456789abcdef.tmp"
        young = self.d + "/.grovy-fedcba9876543210.tmp"
        other = self.d + "/.grovy-notours.tmp"
        for p in (old, young, other):
            open(p, "w").close()
        past = time.time() - 3600
        os.utime(old, (past, past))
        os.utime(other, (past, past))
        self.call("files.new", {"path": self.d + "/n", "text": "x"})
        self.assertEqual((os.path.exists(old), os.path.exists(young), os.path.exists(other)), (False, True, True))


class TestReplReview2(SockCase):
    def test_a_handle_is_an_id_only_where_a_stream_is_taken(self):
        code, out, err = self.repl(f"stream new --text streamed\n"
                                   f"files new {self.d}/t.txt --text=$1.stream\n"
                                   f"files new {self.d}/s.txt --from $1.stream\n", as_json=True)
        self.assertEqual(read(self.d + "/s.txt"), b"streamed")
        self.assertTrue(read(self.d + "/t.txt").startswith(b'{"$stream"'))   # text is the value as written

    def test_overwriting_and_removing_confirm_what_the_path_names(self):
        os.makedirs(self.d + "/p/q")
        asked = []
        r = repl.Repl(out=io.StringIO(), err=io.StringIO(), interactive=True,
                      confirm=lambda q: asked.append(q) or False)
        cwd = os.getcwd()
        os.chdir(self.d + "/p/q")
        self.addCleanup(os.chdir, cwd)
        r.line("files remove ../q")
        self.assertIn(self.d + "/p/q", asked[-1])   # resolved, not "../q"
        r.line(f"files new {self.d}/a.txt --text x --no-if-absent")
        self.assertEqual(len(asked), 2)   # replacing asks too
        self.assertEqual(read(self.d + "/a.txt"), b"hello")
