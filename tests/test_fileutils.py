"""The files plugin's shell utilities (plugins/files.py): files.line.find (grep), files.hash.get/new (sha256sum),
files.diff.get, files.get parts (head/tail/offset), files.set (chmod/touch), links (ln -s), files.usage.get/new (du),
and the REPL's short names, through the public command interface. Every path is under the tests' TMP."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401
import base64  # noqa: E402
import hashlib  # noqa: E402
import stat  # noqa: E402

from grovylib import registry  # noqa: E402
from test_files import FilesCase, SockCase, L, U, write_grants  # noqa: E402


def write(path, data, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(data)


class UtilCase(FilesCase):
    def read(self, handle, caller=L):
        got = self.call("stream.get", {"stream": handle["$stream"]}, caller)
        return base64.b64decode(got["data"])

    def settle(self, job, caller=L):
        p = self.call("promise.get", {"promise": job["result"]["$promise"], "wait": 20}, caller)
        self.assertEqual(p["state"], "resolved", p)
        return p["value"]["value"]


class TestLineFind(UtilCase):
    def setUp(self):
        super().setUp()
        write(self.d + "/t/a.py", "one\nTODO two\nthree TODO\n")
        write(self.d + "/t/b.txt", "nothing\ntodo lower\n")
        write(self.d + "/t/sub/c.py", "x = 1  # TODO\n")
        write(self.d + "/t/bin.dat", b"TODO\0\0binary", "wb")
        self.t = self.d + "/t"

    def all(self, args, caller=L):
        out, after, pages = [], None, 0
        while True:
            got = self.call("files.line.find", dict(args, **({"after": after} if after else {})), caller)
            out += got["items"]
            pages += 1
            if got["next"] is None:
                return out, pages, got
            after = got["next"]

    def test_lines_in_walk_order_with_column_and_a_callable(self):
        got = self.call("files.line.find", {"query": "TODO", "path": self.t})
        self.assertEqual([(os.path.relpath(i["path"], self.t), i["line"], i["column"]) for i in got["items"]],
                         [("a.py", 2, 1), ("a.py", 3, 7), ("sub/c.py", 1, 10)])
        i = got["items"][0]
        self.assertEqual((i["kind"], i["text"]), ("line", "TODO two"))
        self.assertEqual(i["open"], {"cmd": "files.get", "args": {"path": self.t + "/a.py"}})
        self.assertEqual((got["next"], got["binary"]), (None, 1))   # the binary file: counted, never searched

    def test_ignore_case_regex_where_and_a_single_file(self):
        got = self.call("files.line.find", {"query": "todo", "path": self.t, "ignore_case": True,
                                            "where": '_.name.glob("*.txt")'})
        self.assertEqual([i["text"] for i in got["items"]], ["todo lower"])
        got = self.call("files.line.find", {"query": r"^t\w+ TODO$", "path": self.t, "regex": True})
        self.assertEqual([i["text"] for i in got["items"]], ["three TODO"])
        got = self.call("files.line.find", {"query": "TODO", "path": self.t + "/a.py"})
        self.assertEqual([i["line"] for i in got["items"]], [2, 3])
        self.assertEqual(self.err("files.line.find", {"query": "(", "path": self.t, "regex": True}).code, "invalid")

    def test_pages_split_inside_a_file_and_cover_it_all_once(self):
        write(self.t + "/many.txt", "".join(f"hit {n}\n" for n in range(25)))
        for limit, regex in ((1, False), (4, True), (7, False)):
            items, pages, _ = self.all({"query": "hit", "path": self.t, "limit": limit, "regex": regex})
            self.assertEqual([i["line"] for i in items], list(range(1, 26)))
            self.assertGreaterEqual(pages, 25 // limit)
        items, _, _ = self.all({"query": "TODO", "path": self.t + "/a.py", "limit": 1})
        self.assertEqual([i["line"] for i in items], [2, 3])

    def test_a_forged_cursor_never_leaves_the_tree_nor_follows_a_link(self):
        os.symlink("/etc", self.t + "/etc")
        for bad in ("0:/etc/passwd", f"0:{self.t}/etc/passwd", "0:" + self.t + "/../x"):
            self.assertIn(self.err("files.line.find", {"query": "root", "path": self.t, "after": bad}).code,
                          ("invalid", "conflict", "not_found", "failed"), bad)

    def test_a_cursor_with_dot_dot_is_refused_never_a_way_past_the_grants(self):
        # A file that exists outside the searched folder, under a deny rule: a forged `after` reaching it through
        # ".." (or "." or "//") is invalid, for files.line.find and files.find alike, never its lines.
        write(self.d + "/secret/key", "SECRET=hunter2\n")
        write_grants({"allow": ["*"], "deny": [f"files.line.find({self.d}/secret/**)",
                                               f"files.line.find({self.d}/secret)",
                                               f"files.find({self.d}/secret/**)"]})
        self.assertEqual(self.err("files.line.find", {"query": "SECRET", "path": self.d + "/secret"}).code, "denied")
        for bad in (f"0:{self.t}/../secret/key", f"0:{self.t}/./../secret/key", f"0:{self.t}//../secret/key",
                    f"0:{self.t}/sub/../../secret/key",
                    "0:b64:" + base64.b64encode(f"{self.t}/../secret/key".encode()).decode()):
            e = self.err("files.line.find", {"query": "SECRET", "path": self.t, "after": bad})
            self.assertEqual(e.code, "invalid", bad)
        for bad in (f"{self.t}/../secret/key", f"{self.t}/./a.py", f"{self.t}//a.py"):
            self.assertEqual(self.err("files.find", {"path": self.t, "after": bad}).code, "invalid", bad)
        self.assertEqual(self.call("files.find", {"path": self.t, "after": f"{self.t}/a.py"})["next"], None)

    def test_a_resumed_file_keeps_max_depth_and_where(self):
        write(self.t + "/sub/c.txt", "TODO\n")
        self.assertEqual(self.err("files.line.find", {"query": "TODO", "path": self.t, "max_depth": 1,
                                                      "after": f"0:{self.t}/sub/c.py"}).code, "invalid")
        got = self.call("files.line.find", {"query": "TODO", "path": self.t, "where": '_.name.glob("*.txt")',
                                            "after": f"0:{self.t}/sub/c.py"})
        self.assertEqual([os.path.relpath(i["path"], self.t) for i in got["items"]], ["sub/c.txt"])

    def test_a_cursor_through_a_folder_the_grants_refuse_is_denied(self):
        write_grants({"allow": ["*"], "deny": [f"files.line.find({self.t}/sub)"]})   # the folder, not what's in it
        got = self.call("files.line.find", {"query": "TODO", "path": self.t})
        self.assertNotIn("c.py", " ".join(i["path"] for i in got["items"]))
        self.assertEqual(self.err("files.line.find", {"query": "TODO", "path": self.t, "after":
                                                      f"0:{self.t}/sub/c.py"}).code, "denied")

    def test_big_files_and_long_lines_are_said(self):
        write(self.t + "/big.txt", "TODO\n" * 1000)
        got = self.call("files.line.find", {"query": "TODO", "path": self.t, "max_size": 100})
        self.assertIn("big.txt", " ".join(s["path"] for s in got["skipped"]))
        write(self.t + "/long.txt", "x" * 70000 + "TODO\n")
        self.mod.LINE_MAX, old = 100, self.mod.LINE_MAX
        try:
            got = self.call("files.line.find", {"query": "TODO", "path": self.t + "/long.txt", "regex": True})
        finally:
            self.mod.LINE_MAX = old
        self.assertEqual(got["long_lines"], 1)

    def test_a_regex_that_backtracks_is_killed_and_the_file_skipped(self):
        write(self.t + "/evil.txt", "a" * 40 + "!\n")
        with mock.patch.object(self.mod, "FILE_TIME", 1.0):
            t = time.monotonic()
            got = self.call("files.line.find", {"query": "^(a+)+$", "path": self.t, "regex": True})
            self.assertLess(time.monotonic() - t, 15)
        self.assertTrue(any("took over" in s["why"] for s in got["skipped"]), got["skipped"])

    def test_a_literal_search_holds_a_block_never_the_file(self):
        # A 24 MB file (most of it one long line, some non-ASCII): a literal is searched a block at a time, so the
        # daemon's memory is about a block's, not three times the file's (list + join + its text).
        import tracemalloc
        p = self.d + "/huge.txt"
        with open(p, "w") as f:
            f.write("é" * (6 << 20) + "NEEDLE at the end of a long line\n")
            for n in range(200000):
                f.write(f"line {n} {'NEEDLE' if n == 199990 else 'hay'} ééé\n")
        tracemalloc.start()
        try:
            got = self.call("files.line.find", {"query": "needle", "path": p, "ignore_case": True,
                                                "max_size": 64 << 20})
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual([(i["line"], i["column"]) for i in got["items"]], [(1, (6 << 20) + 1), (200000 - 8, 13)])
        self.assertTrue(got["items"][0]["text"].startswith("…éé"), got["items"][0]["text"][:10])
        self.assertLess(peak, 16 << 20, f"peak {peak >> 20} MB for a {os.path.getsize(p) >> 20} MB file")

    def test_a_regex_under_a_short_deadline_still_moves_on(self):
        # A call whose time is shorter than FILE_TIME (a CLI --timeout, a provider's budget): the page that began on
        # the slow file skips it, said, rather than giving back the same `next` forever.
        write(self.t + "/evil.txt", "a" * 40 + "!\n")
        write(self.t + "/z.txt", "aaa\n")
        nxt, seen, skipped = None, [], []
        with mock.patch.object(self.mod, "FIND_SLACK", 7.5):
            for _ in range(4):
                c = registry.Caller("local", cwd="/")
                c.deadline = time.monotonic() + 8   # (0.5 s for the page)
                a = {"query": "^(a+)+$", "path": self.t, "regex": True}
                got = self.store.registry.call(self.store, "files.line.find", dict(a, **({"after": nxt} if nxt else {})), c)
                seen += [os.path.basename(i["path"]) for i in got["items"]]
                skipped += [s for s in got["skipped"] if "took over" in s["why"]]
                self.assertNotEqual(got["next"], nxt)
                nxt = got["next"]
                if nxt is None:
                    break
        self.assertIsNone(nxt)
        self.assertEqual(seen, ["z.txt"])
        self.assertEqual([os.path.basename(s["path"]) for s in skipped], ["evil.txt"])

    def test_grants_refused_inside_are_skipped(self):
        write_grants({"allow": ["*"], "deny": [f"files.line.find({self.t}/sub/**)"]})
        got = self.call("files.line.find", {"query": "TODO", "path": self.t})
        self.assertNotIn("c.py", " ".join(i["path"] for i in got["items"]))
        self.assertEqual(self.err("files.line.find", {"query": "TODO", "path": self.t, "after":
                                                      f"0:{self.t}/sub/c.py"}).code, "denied")


class TestHash(UtilCase):
    def test_digests_and_expect(self):
        p = self.d + "/a.txt"
        for algo in ("sha256", "sha1", "sha512", "md5", "blake2b"):
            got = self.call("files.hash.get", {"path": p, "algorithm": algo})
            self.assertEqual(got["digest"], hashlib.new(algo, b"hello").hexdigest())
        self.assertEqual(self.call("files.hash.get", {"path": p})["algorithm"], "sha256")
        good = hashlib.sha256(b"hello").hexdigest()
        self.assertTrue(self.call("files.hash.get", {"path": p, "expect": good.upper()})["match"])
        self.assertFalse(self.call("files.hash.get", {"path": p, "expect": "0" * 64})["match"])
        self.assertEqual(self.err("files.hash.get", {"path": p, "expect": "abc"}).code, "invalid")
        self.assertEqual(self.err("files.hash.get", {"path": self.d}).code, "invalid")

    def test_too_big_for_a_call_says_how_as_a_job(self):
        with mock.patch.object(self.mod, "HASH_SYNC", 10):
            e = self.err("files.hash.get", {"path": self.d + "/big.bin"})
        self.assertEqual((e.code, e.data["steps"][0]["cmd"]), ("unavailable", "files.hash.new"))
        job = self.call(e.data["steps"][0]["cmd"], e.data["steps"][0]["args"])
        v = self.settle(job)
        self.assertEqual(v["digest"], hashlib.sha256(b"x" * 5000).hexdigest())
        rec = self.call("files.job.get", {"job": job["job"]})
        self.assertEqual((rec["state"], rec["kind"], rec["bytes"]), ("done", "hash", 5000))
        self.assertEqual(len(self.call("files.job.list", {})), 1)


class TestDiff(UtilCase):
    def test_unified_diff_same_and_binary(self):
        write(self.d + "/x", "a\nb\nc\n")
        write(self.d + "/y", "a\nB\nc")
        got = self.call("files.diff.get", {"path": self.d + "/x", "to": self.d + "/y"})
        self.assertFalse(got["same"])
        self.assertEqual((got["added"], got["removed"]), (2, 2))
        self.assertIn("@@ -1,3 +1,3 @@\n a\n-b\n-c\n+B\n+c\n\\ No newline at end of file\n", got["diff"])
        self.assertIn("\\ No newline at end of file", got["diff"])
        self.assertTrue(self.call("files.diff.get", {"path": self.d + "/x", "to": self.d + "/x"})["same"])
        write(self.d + "/z", b"\0\1", "wb")
        got = self.call("files.diff.get", {"path": self.d + "/x", "to": self.d + "/z"})
        self.assertEqual((got["binary"], got["diff"], got["same"]), (True, None, False))

    def test_lines_beginning_with_plus_plus_or_minus_minus_are_counted(self):
        write(self.d + "/x", "keep\n-- gone\n--- gone too\n")
        write(self.d + "/y", "keep\n++ added line\n+++ another\n")
        got = self.call("files.diff.get", {"path": self.d + "/x", "to": self.d + "/y"})
        self.assertIn("\n+++ added line\n", got["diff"])
        self.assertEqual((got["added"], got["removed"]), (2, 2))

    def test_too_slow_is_unavailable_never_a_stuck_call(self):
        write(self.d + "/x", "a\n")
        write(self.d + "/y", "b\n")
        with mock.patch.object(self.mod, "_child", lambda *a: None):
            self.assertEqual(self.err("files.diff.get", {"path": self.d + "/x", "to": self.d + "/y"}).code,
                             "unavailable")


class TestParts(UtilCase):
    def setUp(self):
        super().setUp()
        write(self.d + "/n.txt", "".join(f"line {i}\n" for i in range(1, 11)))

    def part(self, **a):
        got = self.call("files.get", dict(a, path=self.d + "/n.txt"))
        return self.read(got["content"]).decode(), got["range"]

    def test_head_tail_and_bytes(self):
        self.assertEqual(self.part(head=2)[0], "line 1\nline 2\n")
        self.assertEqual(self.part(tail=2)[0], "line 9\nline 10\n")
        self.assertEqual(self.part(tail=100)[0].count("\n"), 10)
        self.assertEqual(self.part(head=0)[0], "")
        text, rng = self.part(offset=5, length=3)
        self.assertEqual((text, rng), ("1\nl", {"offset": 5, "length": 3}))
        self.assertEqual(self.part(offset=10 ** 6)[0], "")
        write(self.d + "/nonl", "a\nb")
        got = self.call("files.get", {"path": self.d + "/nonl", "tail": 1})
        self.assertEqual(self.read(got["content"]), b"b")
        self.assertEqual(self.err("files.get", {"path": self.d + "/n.txt", "head": 1, "tail": 1}).code, "invalid")
        self.assertEqual(self.err("files.get", {"path": self.d, "head": 1}).code, "invalid")
        self.assertNotIn("range", self.call("files.get", {"path": self.d + "/n.txt"}))

    def test_tail_never_serves_its_range_of_another_file(self):
        # The file replaced (an editor's save, logrotate) between counting tail's lines and serving them: a
        # conflict, never the bytes at that range of the new file.
        p = self.d + "/n.txt"
        real = self.mod.span

        def racy(*a, **k):
            r = real(*a, **k)
            write(p + ".new", "".join(f"NEW-{i:04d} xxxxxxxxxxxxxxxxxxxx\n" for i in range(100)))
            os.replace(p + ".new", p)
            return r
        for part in ({"tail": 2}, {"head": 3}):
            with mock.patch.object(self.mod, "span", racy):
                self.assertEqual(self.err("files.get", dict(part, path=p)).code, "conflict", part)
        self.assertEqual(self.err("stream.new", {"identity": {"dev": 1, "ino": 1, "size": 1, "mtime_ns": 1,
                                                              "ctime_ns": 1}}).code, "invalid")

    def test_a_part_is_still_its_files_original_bytes(self):
        got = self.call("files.get", {"path": self.d + "/n.txt", "head": 1})
        with open(self.d + "/n.txt", "a") as f:
            f.write("more\n")
        self.assertEqual(self.err("stream.get", {"stream": got["content"]["$stream"]}).code, "conflict")


class TestSetAndLinks(UtilCase):
    def test_chmod_octal_and_symbolic(self):
        p = self.d + "/a.txt"
        self.assertEqual(self.call("files.set", {"path": p, "mode": "600"})["mode"], "0600")
        self.assertEqual(self.call("files.set", {"path": p, "mode": "u+x,g+r"})["mode"], "0740")
        self.assertEqual(self.call("files.set", {"path": p, "mode": "a=r"})["mode"], "0444")
        self.assertEqual(self.call("files.set", {"path": p, "mode": "u+w,go-r"})["mode"], "0600")
        self.assertEqual(self.err("files.set", {"path": p, "mode": "rwx"}).code, "invalid")
        self.assertEqual(self.err("files.set", {"path": self.d + "/ln", "mode": "600"}).code, "invalid")
        self.assertEqual(self.err("files.set", {"path": p}).code, "invalid")

    def test_parse_mode_like_chmod(self):
        pm = lambda s, cur=0o644, d=False: self.mod.parse_mode(self.store.plugins, s, cur, d)  # noqa: E731
        with mock.patch.object(self.mod, "_umask", lambda: 0o022):
            self.assertEqual(pm("+x"), 0o755)
            self.assertEqual(pm("+w"), 0o644)   # the umask's bits are left alone with no who
            self.assertEqual(pm("a+w"), 0o666)
            self.assertEqual(pm("u+s,g=rx"), 0o4654)
            self.assertEqual(pm("+X", 0o644, True), 0o755)
            self.assertEqual(pm("+X", 0o644, False), 0o644)
            self.assertEqual(pm("o+t"), 0o1644)
            # What GNU chmod gives (umask 022), each once wrong: = without who sets no umask bit nor keeps one; X
            # looks at the mode the clause before left; a folder keeps set-id bits a mode doesn't name.
            for spec, cur, d, want in (("=r", 0o666, False, 0o444), ("=", 0o666, False, 0), ("=w", 0o666, False, 0o200),
                                       ("=rX", 0o666, True, 0o555), ("a-x+X", 0o755, False, 0o644),
                                       ("a-x+X", 0o755, True, 0o755), ("=r", 0o4755, True, 0o4444),
                                       ("a=", 0o2775, True, 0o2000), ("u=rwx,go=", 0o4755, True, 0o4700),
                                       ("0755", 0o2775, True, 0o2755), ("00755", 0o2775, True, 0o755),
                                       ("755", 0o2775, False, 0o755), ("g-s", 0o2775, True, 0o775),
                                       ("g=u", 0o1777, True, 0o1777), ("u=g,o-g", 0o6711, False, 0o2110),
                                       ("=u", 0o6711, True, 0o6755)):
                self.assertEqual(oct(pm(spec, cur, d)), oct(want), (spec, oct(cur), d))
            self.assertEqual(self.err("files.set", {"path": self.d + "/a.txt", "mode": "17777"}).code, "invalid")
            p, q = self.d + "/a.txt", self.d + "/sub"
            os.chmod(p, 0o666)
            self.assertEqual(self.call("files.set", {"path": p, "mode": "=r"})["mode"], "0444")
            os.chmod(p, 0o755)
            self.assertEqual(self.call("files.set", {"path": p, "mode": "a-x+X"})["mode"], "0644")
            os.chmod(q, 0o2775)
            self.assertEqual(self.call("files.set", {"path": q, "mode": "0755"})["mode"], "2755")
            os.chmod(q, 0o755)

    def test_touch_times_a_link_itself_never_its_target(self):
        got = self.call("files.set", {"path": self.d + "/a.txt", "mtime": 1000000000})
        self.assertEqual(got["mtime"], 1000000000)
        t = time.time()
        self.assertGreaterEqual(self.call("files.set", {"path": self.d + "/a.txt", "mtime": "now"})["mtime"], t - 2)
        before = os.stat(self.d + "/a.txt").st_mtime
        self.call("files.set", {"path": self.d + "/ln", "mtime": 5})
        self.assertEqual((os.lstat(self.d + "/ln").st_mtime, os.stat(self.d + "/a.txt").st_mtime), (5, before))

    def test_a_link_made_kept_or_replaced(self):
        got = self.call("files.new", {"path": self.d + "/l2", "link": "a.txt"})
        self.assertEqual((got["type"], got["target"]), ("link", "a.txt"))
        e = self.err("files.new", {"path": self.d + "/l2", "link": "big.bin"})
        self.assertEqual(e.code, "conflict")
        got = self.call("files.new", {"path": self.d + "/l2", "link": "big.bin", "if_absent": False})
        self.assertEqual(os.readlink(self.d + "/l2"), "big.bin")
        self.assertEqual(self.err("files.new", {"path": self.d + "/sub", "link": "x", "if_absent": False}).code,
                         "conflict")
        self.assertEqual(self.err("files.new", {"path": self.d + "/l3", "link": "x", "dir": True}).code, "invalid")
        self.assertEqual([n for n in os.listdir(self.d) if n.startswith(".grovy-")], [])


class TestUsage(UtilCase):
    def setUp(self):
        super().setUp()
        write(self.d + "/sub/x/1", "a" * 100)
        write(self.d + "/sub/2", "b" * 50)
        os.link(self.d + "/sub/2", self.d + "/sub/x/hard")

    def test_totals_and_children(self):
        got = self.call("files.usage.get", {"path": self.d})
        self.assertEqual(got["bytes"], 5 + 5000 + 100 + 50 + len("a.txt"))   # a hard link once; a link's own size
        self.assertEqual((got["files"], got["dirs"], got["links"]), (5, 2, 1))
        kids = {c["name"]: c for c in got["children"]}
        self.assertEqual(kids["sub"]["bytes"], 150)
        self.assertEqual(kids["sub"]["entries"], 5)
        self.assertEqual(self.call("files.usage.get", {"path": self.d + "/a.txt"})["bytes"], 5)

    def test_too_big_for_a_call_runs_as_a_job(self):
        with mock.patch.object(self.mod, "FIND_SCAN", 2), mock.patch.object(self.mod, "FIND_SLACK", 1e9):
            e = self.err("files.usage.get", {"path": self.d})
        self.assertEqual(e.data["steps"][0]["cmd"], "files.usage.new")
        with mock.patch.object(self.mod, "FIND_SCAN", 2):
            v = self.settle(self.call("files.usage.new", {"path": self.d}))
        self.assertEqual(v["bytes"], self.call("files.usage.get", {"path": self.d})["bytes"])

    def test_jobs_stop_when_their_grant_is_revoked(self):
        # A hash or usage job outlives its call: revoking the grant it ran on stops it (denied), as transfers do.
        write_grants({"allow": ["*"]})
        write(self.d + "/sub/x/more", "c" * (3 << 20))
        real_hash, real_usage = self.mod.hash_file, self.mod.usage

        def hash_then_revoke(*a, **k):
            write_grants({"allow": ["*"], "deny": [f"files.hash.new({self.d}/**)"]})
            return real_hash(*a, **k)

        def usage_then_revoke(*a, **k):
            write_grants({"allow": ["*"], "deny": [f"files.usage.new({self.d}/sub/x/**)"]})
            return real_usage(*a, **k)
        with mock.patch.object(self.mod, "GRANT_EVERY", 0, create=True), mock.patch.object(self.mod, "BLOCK", 1 << 16), \
                mock.patch.object(self.mod, "FIND_SCAN", 2):
            for cmd, args, patch in (("files.hash.new", {"path": self.d + "/sub/x/more"}, ("hash_file", hash_then_revoke)),
                                     ("files.usage.new", {"path": self.d}, ("usage", usage_then_revoke))):
                write_grants({"allow": ["*"]})
                with mock.patch.object(self.mod, *patch):
                    job = self.call(cmd, args)
                    end = time.monotonic() + 20   # (read as you: its promise is now denied to its owner)
                    while (r := self.call("files.job.get", {"job": job["job"]}, U))["state"] in ("queued", "running"):
                        self.assertLess(time.monotonic(), end)
                        time.sleep(0.05)
                self.assertEqual(r["state"], "failed", (cmd, r))
                self.assertEqual(r["error"]["code"], "denied", (cmd, r))
        write_grants({"allow": ["*"]})
        self.assertEqual(self.settle(self.call("files.hash.new", {"path": self.d + "/sub/x/more"}))["size"], 3 << 20)

    def test_a_job_refuses_a_tree_the_grants_say_something_inside_of(self):
        write_grants({"allow": ["*"], "deny": [f"files.usage.new({self.d}/sub/**)"]})
        self.assertEqual(self.err("files.usage.new", {"path": self.d}).code, "denied")
        self.call("files.usage.new", {"path": self.d}, U)   # never you


class TestReplNames(SockCase):
    def test_grep_hash_du_short_names(self):
        write(self.d + "/t/a.py", "TODO here\n")
        code, out, err = self.repl(f"grep TODO {self.d}/t\nsha256sum {self.d}/a.txt\ndu {self.d}\n", as_json=True)
        self.assertEqual((code, err), (0, ""), out)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[0]["items"][0]["text"], "TODO here")
        self.assertEqual(lines[1]["digest"], hashlib.sha256(b"hello").hexdigest())
        self.assertIn("children", lines[2])

    def test_cat_and_tail_print_the_bytes_ln_makes_a_link(self):
        code, out, err = self.repl(f"cat {self.d}/a.txt\n")
        self.assertEqual((code, err, out), (0, "", "hello"))
        write(self.d + "/n", "1\n2\n3\n")
        code, out, err = self.repl(f"ln -s n {self.d}/l9\ntail {self.d}/l9\n")
        self.assertEqual((code, err), (0, ""), out)
        self.assertTrue(out.endswith("1\n2\n3\n"), out)
        self.assertEqual(os.readlink(self.d + "/l9"), "n")


if __name__ == "__main__":
    unittest.main()


class TestLineFindInSearch(UtilCase):
    def test_file_contents_are_a_search_provider(self):
        write(self.d + "/s/notes.md", "first\nthe Quokka plan\n")
        got = self.call("search.find", {"query": "quokka plan", "path": self.d + "/s", "kinds": ["text"]})
        src = next(p for p in got["providers"] if p["source"] == "files.line.find")
        self.assertEqual(src["state"], "ok", got["providers"])
        hit = next(h for h in got["hits"] if h["kind"] == "text")
        self.assertEqual(hit["data"]["path"], os.path.realpath(self.d + "/s/notes.md"))
        self.assertEqual(hit["data"]["line"], 2)
        self.assertEqual(hit["actions"][0]["cmd"], "files.get")
        # no folder to search (the phone, no path): asked nothing, never a home-wide grep
        got = self.call("search.find", {"query": "quokka", "kinds": ["text"]}, U)
        self.assertFalse([h for h in got["hits"] if h["kind"] == "text"])
