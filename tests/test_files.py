"""The files plugin (plugins/files.py) and the twig REPL (grovylib/repl.py), through the public interface: the
registry, the socket, a hub and its peer, and `grovy twig -` against a socket."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401
from grovylib import grants, registry, repl  # noqa: E402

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
