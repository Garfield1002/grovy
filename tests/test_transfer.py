"""The transfer plugin (plugins/transfer.py), the job helper (grovylib/jobs.py), Api.promise and promise.get, through
the public interface: the registry, the socket, watches, rules, a restarted Store, a hub and its peer."""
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
    """The built-in plugins, with their data_dir under `state_dir` (one per test: a restart reuses it)."""
    with mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"GROVY_STATE_DIR": state_dir}):
        st.plugins = plugins.Plugins(st, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
    return st.plugins


class Gate:
    """A throttle for the copy loop (transfer.pace): each chunk waits until let() is called (or forever)."""

    def __init__(self, skip=0):
        self.go, self.seen = threading.Event(), threading.Event()
        self.chunks, self.skip = 0, skip

    def __call__(self, ctx):
        self.chunks += 1
        if self.chunks <= self.skip:
            return
        self.seen.set()
        self.go.wait()


class TransferCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.reg.stop()   # sessions with their stable ids (`created`), as grovy writes them
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = load_builtins(self.store, self.dir)
        self.mod = sys.modules["grovy_plugin_transfer"]
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.src = os.path.join(self.d, "src")
        os.makedirs(os.path.join(self.src, "sub", "deep"))
        with open(os.path.join(self.src, "a.txt"), "w") as f:
            f.write("alpha")
        with open(os.path.join(self.src, "sub", "b.bin"), "wb") as f:
            f.write(os.urandom(3 * 1024 * 1024 + 17))
        with open(os.path.join(self.src, "sub", "deep", "c.txt"), "w") as f:
            f.write("gamma")
        os.symlink("a.txt", os.path.join(self.src, "ln"))
        self.dst = os.path.join(self.d, "dst")

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def start(self, caller=L, **args):
        return self.call("transfer.new", dict({"from": self.src, "to": self.dst}, **args), caller)

    def settle(self, t, caller=L):
        p = self.call("promise.get", {"promise": t["result"]["$promise"], "wait": 20}, caller)
        self.assertNotEqual(p["state"], "pending")
        return p

    def log(self, t, caller=L):
        r = self.call("stream.get", {"stream": t["log"]["$stream"]}, caller)
        return [json.loads(x) for x in base64.b64decode(r["data"]).decode().splitlines()]

    def gate(self, skip=0):
        g = Gate(skip)
        self.addCleanup(g.go.set)   # (never left waiting past the test)
        p = mock.patch.object(self.mod, "pace", g)
        p.start()
        self.addCleanup(p.stop)
        return g

    def tree(self, root):
        out = {}
        for dp, dns, fns in os.walk(root):
            for n in fns + [x for x in dns if os.path.islink(os.path.join(dp, x))]:
                p = os.path.join(dp, n)
                rel = os.path.relpath(p, root)
                if os.path.islink(p):
                    out[rel] = ("link", os.readlink(p))
                else:
                    with open(p, "rb") as f:
                        out[rel] = f.read()
        return out


class TestNew(TransferCase):
    def test_copies_a_tree_and_says_so_everywhere(self):
        t = self.start()
        self.assertEqual(set(t), {"transfer", "state", "log", "result", "cancel", "watch"})
        self.assertEqual(t["cancel"], {"cmd": "transfer.cancel", "args": {"transfer": t["transfer"]}})
        p = self.settle(t)
        self.assertEqual(p["state"], "resolved")
        self.assertEqual(self.tree(self.dst), self.tree(self.src))
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        size = 5 + 5 + 3 * 1024 * 1024 + 17
        self.assertEqual((g["state"], g["bytes"], g["total"]), ("done", size, size))
        self.assertEqual(g["files"], {"done": 4, "failed": 0, "skipped": 0, "total": 4})
        self.assertEqual(p["value"]["state"], "done")
        self.assertEqual(sorted(x["path"] for x in self.log(t)), ["a.txt", "ln", "sub/b.bin", "sub/deep/c.txt"])
        # the state handle is a watch of the record; the log a closed stream
        self.assertEqual(self.store.objects.get(t["state"]["$watch"])["value"]["state"], "done")
        self.assertEqual(self.call("stream.get", {"stream": t["log"]["$stream"]})["state"], "closed")
        # modes and mtimes come along; no temporary file is left
        st, dt = os.stat(os.path.join(self.src, "a.txt")), os.stat(os.path.join(self.dst, "a.txt"))
        self.assertEqual((st.st_mode, st.st_mtime_ns), (dt.st_mode, dt.st_mtime_ns))
        self.assertFalse([n for _, _, fs in os.walk(self.dst) for n in fs if n.endswith(".part")])

    def test_one_file(self):
        t = self.call("transfer.new", {"from": os.path.join(self.src, "a.txt"), "to": os.path.join(self.d, "one")})
        self.assertEqual(self.settle(t)["state"], "resolved")
        with open(os.path.join(self.d, "one")) as f:
            self.assertEqual(f.read(), "alpha")
        self.assertEqual(self.call("transfer.get", {"transfer": t["transfer"]})["kind"], "file")

    def test_schema_and_what_is_refused_before_starting(self):
        self.assertEqual(self.err("transfer.new", {"from": self.src}).code, "invalid")
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.dst, "on_conflict": "merge"}).code,
                         "invalid")
        self.assertEqual(self.err("transfer.new", {"from": self.d + "/nope", "to": self.dst}).code, "not_found")
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.src + "/sub/x"}).code, "invalid")
        self.assertEqual(self.err("transfer.new", {"from": self.src + "/sub", "to": self.src}).code, "invalid")
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.d + "/no/where"}).code, "not_found")
        e = self.err("transfer.new", {"from": self.src, "to": os.path.join(self.src, "..", "src", "a.txt")})
        self.assertEqual(e.code, "invalid")   # (canonical: that is inside from)
        open(self.src + "-file", "w").close()
        e = self.err("transfer.new", {"from": self.src, "to": self.src + "-file"})
        self.assertEqual((e.code, e.data), ("conflict", {"to": "file"}))
        d = self.call("command.get", {"name": "transfer.new"})
        self.assertEqual(d["args"]["properties"]["from"]["$ref"], "grovy:path")
        # relative paths are the caller's
        t = self.call("transfer.new", {"from": "src/a.txt", "to": "rel.txt"}, registry.Caller("local", cwd=self.d))
        self.settle(t)
        self.assertTrue(os.path.exists(os.path.join(self.d, "rel.txt")))

    def test_both_paths_are_checked_against_the_grants(self):
        write_grants({"deny": [f"transfer.new({self.d}/dst)"]})
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.dst}).code, "denied")
        write_grants({"deny": [f"transfer.new({self.src})"]})
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.dst}).code, "denied")
        # another spelling of the same path is the same resource (canonical first)
        write_grants({"deny": [f"transfer.new({self.d}/dst)"]})
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.src + "/../dst"}).code, "denied")
        # it makes handles: an ask can't cover it
        write_grants({"ask": ["transfer.new"]})
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.dst}).code, "denied")
        self.assertEqual(self.settle(self.start(U), U)["state"], "resolved")   # never you

    def test_its_handles_follow_the_callers_grant(self):
        t = self.start()
        self.settle(t)
        write_grants({"deny": [f"transfer.new({self.d}/dst)"]})
        self.assertEqual(self.err("promise.get", {"promise": t["result"]["$promise"]}).code, "denied")
        self.assertEqual(self.err("stream.get", {"stream": t["log"]["$stream"]}).code, "denied")
        drop_grants()
        self.assertEqual(self.call("promise.get", {"promise": t["result"]["$promise"]})["state"], "resolved")


class TestConflicts(TransferCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.dst, "sub"))
        with open(os.path.join(self.dst, "a.txt"), "w") as f:
            f.write("mine")
        with open(os.path.join(self.dst, "sub", "b.bin"), "w") as f:
            f.write("mine too")

    def test_fail_writes_nothing_and_lists_them(self):
        t = self.start()
        p = self.settle(t)
        self.assertEqual(p["state"], "rejected")
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual((g["state"], g["conflicts"]), ("failed", 2))
        self.assertEqual(sorted(g["conflicted"]), [os.path.join(self.dst, "a.txt"), os.path.join(self.dst, "sub/b.bin")])
        self.assertFalse(os.path.exists(os.path.join(self.dst, "ln")))
        with open(os.path.join(self.dst, "a.txt")) as f:
            self.assertEqual(f.read(), "mine")
        self.assertEqual({x["status"] for x in self.log(t)}, {"conflict"})
        # UX review: it said `failed`; something in the way is a conflict, as files.new / files.rename say it
        self.assertEqual((p["error"]["code"], g["error"]["code"]), ("conflict", "conflict"))

    def test_skip_leaves_them_and_copies_the_rest(self):
        t = self.start(on_conflict="skip")
        self.assertEqual(self.settle(t)["state"], "resolved")
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual((g["files"]["done"], g["files"]["skipped"], g["conflicts"]), (2, 2, 2))
        with open(os.path.join(self.dst, "a.txt")) as f:
            self.assertEqual(f.read(), "mine")
        self.assertEqual(os.readlink(os.path.join(self.dst, "ln")), "a.txt")

    def test_replace_replaces_files(self):
        t = self.start(on_conflict="replace")
        self.assertEqual(self.settle(t)["state"], "resolved")
        self.assertEqual(self.tree(self.dst), self.tree(self.src))
        replaced = [x["path"] for x in self.log(t) if x.get("replaced")]
        self.assertEqual(sorted(replaced), ["a.txt", "sub/b.bin"])

    def test_a_link_in_the_destination_is_never_followed(self):
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        shutil.rmtree(os.path.join(self.dst, "sub"))
        os.symlink(outside, os.path.join(self.dst, "sub"))   # sub/ in the destination leads elsewhere
        t = self.start(on_conflict="replace")
        self.assertEqual(self.settle(t)["state"], "rejected")
        self.assertEqual(os.listdir(outside), [])   # nothing written through the link
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual((g["state"], g["files"]["failed"]), ("failed", 2))   # sub/ and the 2 files under it
        self.assertIn("sub", [f["path"] for f in g["failures"]])


class TestRunning(TransferCase):
    def test_cancel_mid_file_removes_the_partial_and_keeps_what_is_placed(self):
        g = self.gate(skip=1)   # (a.txt's one chunk goes through: it is placed; sub/b.bin is cut short)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.start()
            self.assertTrue(g.seen.wait(10))
            rec = self.call("transfer.get", {"transfer": t["transfer"]})
            self.assertEqual(rec["state"], "running")
            parts = until(lambda: [os.path.join(dp, n) for dp, _, fs in os.walk(self.dst) for n in fs
                                   if n.endswith(".part")])
            self.assertEqual(self.call("transfer.cancel", t["cancel"]["args"])["transfer"], t["transfer"])
            g.go.set()
            p = self.settle(t)
        self.assertEqual((p["state"], p["error"]["message"]), ("rejected", "cancelled"))
        rec = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual(rec["state"], "cancelled")
        self.assertFalse(any(os.path.exists(x) for x in parts))
        self.assertTrue(os.path.exists(os.path.join(self.dst, "a.txt")))   # (placed before: it stays)
        self.assertFalse(os.path.exists(os.path.join(self.dst, "sub", "b.bin")))
        self.assertEqual(rec["bytes"], 5)   # bytes of files placed: the cancelled one's aren't counted
        self.assertEqual(self.err("transfer.cancel", {"transfer": t["transfer"]}).code, "conflict")
        self.assertEqual(self.call("stream.get", {"stream": t["log"]["$stream"]})["state"], "failed")

    def test_queued_with_total_unknown_until_counted(self):
        g = self.gate()
        ts = [self.call("transfer.new", {"from": self.src, "to": f"{self.dst}{i}"}) for i in range(3)]
        self.assertTrue(g.seen.wait(10))
        third = self.call("transfer.get", {"transfer": ts[2]["transfer"]})
        self.assertEqual(third["state"], "queued")   # two run at once
        self.assertIn("$unknown", third["total"])
        self.assertIn("$unknown", third["files"]["total"])
        self.call("transfer.cancel", {"transfer": ts[2]["transfer"]})
        self.assertEqual(self.call("transfer.get", {"transfer": ts[2]["transfer"]})["state"], "cancelled")
        g.go.set()
        self.assertEqual([self.settle(t)["state"] for t in ts], ["resolved", "resolved", "rejected"])
        self.assertFalse(os.path.exists(self.dst + "2"))

    def test_an_unreadable_file_fails_alone(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        locked = os.path.join(self.src, "sub", "deep", "c.txt")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o600)
        t = self.start()
        p = self.settle(t)
        self.assertEqual(p["state"], "rejected")
        self.assertIn("1 of 4 failed", p["error"]["message"])
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual((g["state"], g["files"]["done"], g["files"]["failed"]), ("failed", 3, 1))
        self.assertEqual(g["failures"][0]["path"], "sub/deep/c.txt")
        failed = [x for x in self.log(t) if x["status"] == "failed"]
        self.assertEqual([x["path"] for x in failed], ["sub/deep/c.txt"])
        self.assertTrue(os.path.exists(os.path.join(self.dst, "sub", "b.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.dst, "sub", "deep", "c.txt")))

    def test_a_file_changing_while_copied_fails(self):
        calls = []

        def grow(ctx):   # a.txt's one chunk, then sub/b.bin's first: it grows under the copy
            calls.append(1)
            if len(calls) == 2:
                with open(os.path.join(self.src, "sub", "b.bin"), "ab") as f:
                    f.write(b"more")
        with mock.patch.object(self.mod, "pace", grow):
            t = self.start()
            self.settle(t)
        self.settle(t)
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual(g["failures"], [{"path": "sub/b.bin", "error": "it changed while it was copied"}])
        self.assertFalse(os.path.exists(os.path.join(self.dst, "sub", "b.bin")))

    def test_only_the_owner_and_you_see_it(self):
        t = self.start(S("a"))
        self.settle(t, S("a"))
        tid = t["transfer"]
        self.assertEqual(self.call("transfer.get", {"transfer": tid}, S("a"))["who"], "session a")
        self.assertEqual(self.call("transfer.get", {"transfer": tid}, U)["state"], "done")
        for c in (S("b"), L):
            self.assertEqual(self.err("transfer.get", {"transfer": tid}, c).code, "not_found")
            self.assertEqual(self.err("transfer.cancel", {"transfer": tid}, c).code, "not_found")
            self.assertEqual(self.err("transfer.remove", {"transfer": tid}, c).code, "not_found")
            self.assertEqual(self.call("transfer.list", {}, c), [])
        self.assertEqual([x["transfer"] for x in self.call("transfer.list", {}, U)], [tid])
        # by its stable id: a new session under the old name isn't its owner
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 9}})
        self.reg.start()
        self.assertEqual(self.err("transfer.get", {"transfer": tid}, S("a")).code, "not_found")
        # without a stable id nobody can own one
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        self.reg.start()
        self.assertEqual(self.err("transfer.new", {"from": self.src, "to": self.dst + "x"}, S("a")).code,
                         "unavailable")

    def test_list_where_and_remove(self):
        t1 = self.start()
        self.settle(t1)
        os.chmod(self.src, 0o700)
        t2 = self.call("transfer.new", {"from": self.src, "to": self.dst, "on_conflict": "fail"})
        self.settle(t2)
        got = self.call("transfer.list", {"where": '_.state == "failed"'})
        self.assertEqual([x["transfer"] for x in got], [t2["transfer"]])
        self.assertEqual(self.err("transfer.list", {"where": "_.stat == 1"}).code, "invalid")
        self.call("transfer.remove", {"transfer": t2["transfer"]})
        self.assertEqual([x["transfer"] for x in self.call("transfer.list")], [t1["transfer"]])

    def test_remove_refuses_a_running_one(self):
        g = self.gate()
        t = self.start()
        self.assertTrue(g.seen.wait(10))
        self.assertEqual(self.err("transfer.remove", {"transfer": t["transfer"]}).code, "conflict")
        g.go.set()
        self.settle(t)

    def test_a_watch_hears_it_finish(self):
        g = self.gate()
        t = self.start()
        sub = self.store.objects.subscribe(L, "transfer.get", {"transfer": t["transfer"]})
        self.addCleanup(sub.close)
        self.assertIn(sub.next(5)["result"]["state"], ("queued", "running"))
        g.go.set()
        until(lambda: (sub.next(5) or {}).get("result", {}).get("state") == "done")
        h = self.store.objects.subscribe(L, handle=t["state"]["$watch"])
        self.addCleanup(h.close)
        self.assertEqual(h.next(5)["value"]["state"], "done")


class TestRestart(TransferCase):
    def settled_and_gone(self, t):
        """Its job thread is over (in this test process, the old Store's last writes are done)."""
        self.settle(t)
        until(lambda: not [x for x in threading.enumerate() if x.name == "grovy-transfer-" + t["transfer"]])

    def test_running_becomes_interrupted_and_its_partial_file_goes(self):
        g = self.gate(skip=1)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.start()
            self.assertTrue(g.seen.wait(10))
            parts = until(lambda: [os.path.join(dp, n) for dp, _, fs in os.walk(self.dst) for n in fs
                                   if n.endswith(".part")])
        # grovyd stops here (its thread is left waiting forever: as if the process were gone) and starts again
        self.host.unload("transfer")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st.reconcile()
        load_builtins(st, self.dir)
        self.store = st
        rec = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual(rec["state"], "interrupted")
        self.assertIn("interrupted", rec["error"]["message"])
        self.assertFalse(any(os.path.exists(x) for x in parts))
        self.assertTrue(os.path.exists(os.path.join(self.dst, "a.txt")))   # placed before: kept, never re-run
        # UX review: after 434 MB it said `bytes: 0` (the file being written gave its bytes back as grovyd went):
        # what reached the disk isn't known from the record, so it isn't a number
        self.assertIn("$unknown", rec["bytes"])
        self.assertIn("removed", rec["bytes"]["$unknown"]["reason"])
        p = self.call("promise.get", {"promise": t["result"]["$promise"]})
        self.assertEqual((p["state"], p["error"]["message"]), ("rejected", objects_interrupted()))
        self.assertEqual(self.call("stream.get", {"stream": t["log"]["$stream"]})["state"], "failed")
        self.assertEqual(self.err("transfer.cancel", {"transfer": t["transfer"]}).code, "conflict")
        self.call("transfer.remove", {"transfer": t["transfer"]})
        time.sleep(0.2)
        self.assertEqual(self.call("transfer.list"), [])

    def test_finished_ones_survive_a_restart(self):
        t = self.start()
        self.settled_and_gone(t)
        self.host.unload("transfer")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        load_builtins(st, self.dir)
        self.store = st
        self.assertEqual(self.call("transfer.get", {"transfer": t["transfer"]})["state"], "done")
        self.assertEqual(self.call("promise.get", {"promise": t["result"]["$promise"]})["state"], "resolved")


def objects_interrupted():
    from grovylib import objects
    return objects.INTERRUPTED["message"]


class TestPromiseApi(TransferCase):
    def test_promise_get_waits_and_a_plugin_promise_is_its_callers(self):
        api = self.host.apis["transfer"]
        call = mock.Mock(spec=plugins.PluginCall)
        call.caller, call.name, call.resources = S("a"), "transfer.new", [("grovy:path", self.d)]
        p = api.promise(caller=call)
        self.assertEqual(self.call("promise.get", {"promise": p.id}, S("b"))["state"], "pending")   # possession
        t0 = time.monotonic()
        self.assertEqual(self.call("promise.get", {"promise": p.id, "wait": 0.3})["state"], "pending")
        self.assertGreater(time.monotonic() - t0, 0.25)
        threading.Timer(0.2, lambda: p.resolve({"n": 1})).start()
        self.assertEqual(self.call("promise.get", {"promise": p.id, "wait": 10}),
                         {"state": "resolved", "value": {"n": 1}})
        with self.assertRaises(registry.CmdError) as e:
            p.reject("failed", "again")
        self.assertEqual(e.exception.code, "conflict")
        # its origin is that caller's call: revoking a's grant for it revokes the promise
        self.reg.stop()
        write_grants({"sessions": {"a": {"deny": [f"transfer.new({self.d})"]}}})
        self.assertEqual(self.err("promise.get", {"promise": p.id}, U).code, "denied")
        self.reg.start()
        # never on grovy's own behalf; never something that isn't a caller
        with self.assertRaises(registry.CmdError):
            api.promise(caller=registry.Caller("grovy"))
        with self.assertRaises(TypeError):
            api.promise(caller="user")
        self.assertEqual(self.err("promise.get", {"promise": "0" * 32}).code, "not_found")
        self.assertEqual(self.err("promise.get", {"promise": "x"}).code, "invalid")

    def test_principal(self):
        api = self.host.apis["transfer"]
        self.assertEqual(api.principal(U), "user")
        self.assertEqual(api.principal(L), "local")
        self.assertEqual(api.principal(S("a")), "session:1")
        self.assertIsNone(api.principal(S("zz")))
        self.assertEqual(api.principal(registry.Caller.for_rule("r1", S("b"))), "session:2")


class TestRules(TransferCase):
    def test_a_rule_observes_completion(self):
        rs = rules.Rules(self.store)
        self.store.rules = rs
        rs.start()
        self.addCleanup(rs.stop)
        g = self.gate()
        t = self.start(S("a"))
        r = self.call("rule.new", {"watch": dict(t["watch"], map="_.state"),
                                   "fn": 's => s == "done" ? [{cmd: "notification.new", '
                                         'args: {text: "copy done"}}] : []'}, S("a"))
        until(lambda: self.call("rule.get", {"rule": r["id"]}, U)["evaluations"] >= 1)

        def mine():
            return [x for x in self.call("notification.list", {}, U)["records"] if "copy done" in x["text"]]
        self.assertEqual(mine(), [])
        g.go.set()
        until(mine)
        (n,) = mine()
        self.assertEqual((n["kind"], n["session"]), ("done", "a"))
        # another session's rule can't watch it (it doesn't exist for that session)
        e = self.err("rule.new", {"watch": dict(t["watch"], map="_.state"), "fn": "s => []"}, S("b"))
        self.assertEqual(e.code, "not_found")


class TestOverTheSocket(unittest.TestCase):
    """A session starts a transfer and goes away: the copy goes on, on grovyd's own thread."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1}})
        self.reg.start()
        self.addCleanup(self.reg.stop)
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a, **k: None)
        self.store.panes = __import__("grovylib.identity", fromlist=["x"]).Panes(self.sdir, lambda: {})
        load_builtins(self.store, self.sdir)
        self.mod = sys.modules["grovy_plugin_transfer"]
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
            self.store.socks = grovyd.SessionSocks(self.main, core.session_sock_dir())
        self.main.store, self.main.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.store.reconcile()
        self.addCleanup(self.stop)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        with open(os.path.join(self.d, "big"), "wb") as f:
            f.write(os.urandom(2 << 20))

    def stop(self):
        self.store.socks.close_all()
        self.main.shutdown()
        self.main.server_close()

    def test_the_caller_disconnecting_leaves_it_running(self):
        g = Gate()
        self.addCleanup(g.go.set)
        with mock.patch.object(self.mod, "pace", g), mock.patch.object(self.mod, "CHUNK", 256 * 1024), \
                mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(10)
            s.connect(self.store.socks.path("a"))
            s.sendall(json.dumps({"type": "cmd", "name": "transfer.new",
                                  "args": {"from": self.d + "/big", "to": self.d + "/copy"}}).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                data += s.recv(65536)
            t = json.loads(data)["result"]
            self.assertTrue(g.seen.wait(10))
            s.close()   # the session's call is over: its connection is gone
            g.go.set()
            p = self.store.registry.call(self.store, "promise.get", {"promise": t["result"]["$promise"], "wait": 20},
                                         registry.Caller("session", "a"))
        self.assertEqual(p["state"], "resolved")
        with open(self.d + "/big", "rb") as a, open(self.d + "/copy", "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertGreater(g.chunks, 4)


    def test_a_client_waits_for_the_job(self):
        """UX review: scripts couldn't wait on a job (transfer new exited 0 at once). cmdclient.call(wait=...) (the
        CLI's --wait) follows the promise the result hands out: its value, or its rejection's code."""
        from grovylib import cmdclient
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            env = {k: v for k, v in os.environ.items() if k not in ("GROVY_SESSION", "CCS_SESSION")}
            with mock.patch.dict(os.environ, env, clear=True):
                rec = cmdclient.call("transfer.new", {"from": self.d + "/big", "to": self.d + "/w1"}, wait=True)
                self.assertEqual((rec["state"], rec["bytes"]), ("done", 2 << 20))
                with self.assertRaises(cmdclient.CommandError) as c:   # again: in the way
                    cmdclient.call("transfer.new", {"from": self.d + "/big", "to": self.d + "/w1"}, wait=30)
                self.assertEqual((c.exception.code, c.exception.exit_code), ("conflict", 5))
                with self.assertRaises(cmdclient.CommandError) as c:   # nothing to wait for
                    cmdclient.call("transfer.list", wait=True)
                self.assertEqual(c.exception.code, "invalid")
                g = Gate()
                self.addCleanup(g.go.set)
                with mock.patch.object(self.mod, "pace", g), mock.patch.object(self.mod, "CHUNK", 256 * 1024):
                    with self.assertRaises(cmdclient.CommandError) as c:
                        cmdclient.call("transfer.new", {"from": self.d + "/big", "to": self.d + "/w2"}, wait=1)
                    self.assertEqual(c.exception.code, "unavailable")   # still going: never a guess
                    g.go.set()
                words, w = cmdclient.wait_flag({"args": {"properties": {"from": {}}}}, ["a", "--wait=5", "b"])
                self.assertEqual((words, w), (["a", "b"], 5.0))
                self.assertEqual(cmdclient.wait_flag({"args": {"properties": {"wait": {}}}}, ["--wait"])[1], None)


@slow
class TestTransferOnAPeer(unittest.TestCase):
    """`--machine pc`: the copy runs on pc, both paths there; its handles come back proxied by the hub."""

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
        os.makedirs(self.d + "/src")
        with open(self.d + "/src/f.txt", "w") as f:
            f.write("remote bytes")

    def test_runs_there_and_is_watchable_from_the_hub(self):
        c = self.case
        self.assertIsNone(c.hub.registry.get("transfer.new"))   # the hub has no such command: pc's runs it
        t = c.call("transfer.new", {"from": self.d + "/src", "to": self.d + "/dst"}, machine="pc")
        p = c.call("promise.get", {"promise": t["result"]["$promise"], "wait": 20})   # a hub handle, routed there
        self.assertEqual(p["state"], "resolved")
        with open(self.d + "/dst/f.txt") as f:
            self.assertEqual(f.read(), "remote bytes")
        g = c.call("transfer.get", {"transfer": t["transfer"]}, machine="pc")
        self.assertEqual((g["state"], g["files"]["done"]), ("done", 1))
        sub = c.hub.objects.subscribe(U, handle=t["state"]["$watch"])
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(10)["value"]["state"], "done")
        log = c.call("stream.get", {"stream": t["log"]["$stream"]})
        self.assertIn(b"f.txt", base64.b64decode(log["data"]))
        # the Callable it gave names no machine: run as given on the hub, it isn't found here
        self.assertEqual(c.err(t["cancel"]["cmd"], t["cancel"]["args"]).code, "not_found")
        self.assertEqual(c.err("transfer.cancel", t["cancel"]["args"], machine="pc").code, "conflict")


class TestReviewFixes(TransferCase):
    """Regressions from the adversarial review of phase 4."""

    def restart(self):
        self.host.unload("transfer")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st.reconcile()
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = load_builtins(st, self.dir)
        self.store = st

    def test_a_fifo_swapped_in_fails_that_entry_instead_of_hanging(self):
        z = os.path.join(self.src, "zz")
        open(z, "w").close()
        real, seen = os.stat, []

        def racy(name, *a, **k):   # between copy_entry's lstat of zz and its open: a fifo takes its place
            r = real(name, *a, **k)
            if name == "zz" and k.get("dir_fd") is not None:
                seen.append(1)
                if len(seen) == 2:
                    os.unlink(z)
                    os.mkfifo(z)
            return r
        with mock.patch.object(self.mod.os, "stat", racy):
            t = self.start()
            p = self.call("promise.get", {"promise": t["result"]["$promise"], "wait": 8})
        self.assertEqual(p["state"], "rejected")
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual([f["path"] for f in g["failures"]], ["zz"])

    def test_fail_mode_sees_a_file_where_a_folder_goes(self):
        os.makedirs(self.dst)
        open(os.path.join(self.dst, "sub"), "w").close()
        t = self.start()
        self.assertEqual(self.settle(t)["state"], "rejected")
        self.assertEqual(os.listdir(self.dst), ["sub"])   # nothing written
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual(g["conflicted"], [os.path.join(self.dst, "sub")])

    def test_a_newline_in_a_name_never_makes_a_restart_remove_another_file(self):
        os.makedirs(self.dst)
        victim = os.path.join(self.dst, ".victim")
        with open(victim, "w") as f:
            f.write("precious")
        shutil.rmtree(self.src)
        os.makedirs(self.src)
        with open(os.path.join(self.src, "victim\nzz"), "wb") as f:
            f.write(b"y" * (200 * 1024))
        g = self.gate()
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.start(on_conflict="skip")
            self.assertTrue(g.seen.wait(10))
        part = [n for n in os.listdir(self.dst) if n.endswith(".part")]
        self.assertEqual(len(part), 1)
        self.restart()
        self.assertEqual(self.call("transfer.get", {"transfer": t["transfer"]})["state"], "interrupted")
        self.assertTrue(os.path.exists(victim))
        self.assertEqual(os.listdir(self.dst), [".victim"])   # its own partial file did go

    def test_a_name_that_isnt_utf8_is_copied_and_shown_escaped(self):
        with open(os.path.join(os.fsencode(self.src), b"bad\xff"), "w") as f:
            f.write("x")
        t = self.start()
        self.assertEqual(self.settle(t)["state"], "resolved")
        self.assertTrue(os.path.exists(os.path.join(os.fsencode(self.dst), b"bad\xff")))
        self.assertIn("bad\\xff", [x["path"] for x in self.log(t)])

    def test_small_files_are_synced_in_batches_and_never_placed_before(self):
        """UX review: 20k small files took 25 s (an fsync, then a placement, one file after another). Now the files of
        a batch are fsynced together, but still each one before it gets its final name, and every folder before
        the transfer says done."""
        many = os.path.join(self.src, "many")
        os.makedirs(many)
        for i in range(300):
            with open(os.path.join(many, f"f{i:03d}"), "w") as f:
                f.write(str(i))
        synced, placed_early, real_fsync, real_link, threads = set(), [], os.fsync, os.link, set()

        def fsync(fd):
            st = os.fstat(fd)
            synced.add((st.st_dev, st.st_ino))
            threads.add(threading.current_thread().name)
            return real_fsync(fd)

        def link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
            st = os.stat(src, dir_fd=src_dir_fd, follow_symlinks=False)
            if __import__("stat").S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) not in synced:   # (a link's is its entry)
                placed_early.append(dst)
            return real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)
        with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "link", link):
            p = self.settle(self.start())
        self.assertEqual(p["state"], "resolved")
        self.assertEqual(placed_early, [])
        self.assertTrue(any(n.startswith("grovy-transfer-sync") for n in threads), threads)   # (together)
        for dp, _, _ in os.walk(self.dst):
            st = os.stat(dp)
            self.assertIn((st.st_dev, st.st_ino), synced, dp)
        self.assertEqual(self.tree(self.dst), self.tree(self.src))
        data = os.path.join(self.dir, "plugins", "transfer")
        self.assertFalse([n for n in os.listdir(data) if n.endswith(".partial")])

    def test_long_names_sharing_their_start_in_one_batch(self):
        """Review: a temporary name was the first 120 characters of the name plus the job's suffix: three files of
        130 characters differing only at the end, pending in one batch, collided on O_EXCL (2 of 7 failed)."""
        for c in "123":
            with open(os.path.join(self.src, "p" * 130 + c), "w") as f:
                f.write(c)
        p = self.settle(self.start())
        self.assertEqual(p["state"], "resolved", p.get("error"))
        self.assertEqual(self.tree(self.dst), self.tree(self.src))

    def test_bytes_of_a_file_not_placed_are_given_back(self):
        b, calls = os.path.join(self.dst, "sub", "b.bin"), []

        def appear(ctx):
            calls.append(1)
            if len(calls) == 2:   # while sub/b.bin is copied, a file of that name appears there
                os.makedirs(os.path.dirname(b), exist_ok=True)
                with open(b, "w") as f:
                    f.write("theirs")
        with mock.patch.object(self.mod, "pace", appear):
            t = self.start(on_conflict="skip")
            self.settle(t)
        g = self.call("transfer.get", {"transfer": t["transfer"]})
        self.assertEqual((g["files"]["skipped"], g["bytes"]), (1, 10))   # a.txt and c.txt

    def test_an_unreadable_jobs_file_is_kept_aside_and_partials_still_go(self):
        g = self.gate(skip=1)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            self.start()
            self.assertTrue(g.seen.wait(10))
            parts = until(lambda: [os.path.join(dp, n) for dp, _, fs in os.walk(self.dst) for n in fs
                                   if n.endswith(".part")])
        data = os.path.join(self.dir, "plugins", "transfer")   # (as loaded: GROVY_STATE_DIR was this test's)
        with open(os.path.join(data, "jobs.json"), "a") as f:
            f.write("garbage")
        self.restart()
        self.assertFalse(any(os.path.exists(x) for x in parts))
        self.assertTrue([n for n in os.listdir(data) if n.startswith("jobs.json.unreadable-")])
        self.assertFalse([n for n in os.listdir(data) if n.endswith(".partial")])

    def test_a_grant_revoked_meanwhile_still_settles_the_promise_and_ends_the_log(self):
        g = self.gate(skip=1)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.start(S("a"))
            self.assertTrue(g.seen.wait(10))
            write_grants({"deny": [f"transfer.new({self.d}/dst)"]})
            g.go.set()
            until(lambda: self.call("transfer.get", {"transfer": t["transfer"]}, U)["state"] != "running")
        drop_grants()
        self.assertEqual(self.call("promise.get", {"promise": t["result"]["$promise"], "wait": 5}, U)["state"],
                         "resolved")
        self.assertEqual(self.call("stream.get", {"stream": t["log"]["$stream"]}, U)["state"], "closed")

    def test_caps_hold_for_calls_at_once_and_a_failed_new_leaves_nothing(self):
        jobs_mod = sys.modules["grovylib.jobs"]
        api = self.host.apis["transfer"]
        real_cell = api.cell

        def slow_cell(*a, **k):
            time.sleep(0.3)
            return real_cell(*a, **k)
        g = self.gate()
        out = []
        with mock.patch.object(jobs_mod, "ACTIVE_MAX", 1), mock.patch.object(api, "cell", slow_cell):
            ts = [threading.Thread(target=lambda i=i: out.append(self._try(f"{self.dst}{i}"))) for i in range(2)]
            for x in ts:
                x.start()
            for x in ts:
                x.join(10)
        self.assertEqual(sorted(out), ["ok", "unavailable"])
        g.go.set()
        cells = len(self.store.objects.cells)
        with mock.patch.object(api, "promise", side_effect=RuntimeError("boom")):
            self.assertEqual(self._try(self.dst + "x"), "failed")
        self.assertEqual(len(self.store.objects.cells), cells)

    def _try(self, to):
        try:
            self.call("transfer.new", {"from": self.src, "to": to})
            return "ok"
        except registry.CmdError as e:
            return e.code

    def test_remove_takes_its_handles_and_the_journal_stays_small(self):
        t = self.start()
        self.settle(t)
        data = os.path.join(self.dir, "plugins", "transfer")   # (as loaded: GROVY_STATE_DIR was this test's)
        self.assertFalse([n for n in os.listdir(data) if n.endswith(".partial")])
        self.call("transfer.remove", {"transfer": t["transfer"]})
        self.assertEqual(self.err("stream.get", {"stream": t["log"]["$stream"]}).code, "not_found")
        self.assertEqual(self.err("promise.get", {"promise": t["result"]["$promise"]}).code, "not_found")

    def test_list_reads_who_you_are_once(self):
        for i in range(3):
            self.settle(self.call("transfer.new", {"from": self.src, "to": f"{self.dst}{i}"}, S("a")), S("a"))
        n = []
        real = sessions.registry
        with mock.patch.object(sessions, "registry", lambda: n.append(1) or real()):
            self.assertEqual(len(self.call("transfer.list", {}, S("a"))), 3)
        self.assertLessEqual(len(n), 2)


def rd(p):
    with open(p) as f:
        return f.read()


class TestTreesAndOwnFolders(TransferCase):
    """transfer.new honours what the grants say below a folder it reads or writes (review: a deny on T/keep/** was
    overwritten by copying into T with replace; a deny on P/secret/** was read by copying P), and grovy's own folders
    are never read or written for anyone but you (it copied the login token out, and a file over grants.json)."""

    def test_a_deny_below_a_folder_covers_copying_it(self):
        tgt = os.path.join(self.d, "target")
        os.makedirs(tgt + "/keep")
        with open(tgt + "/keep/precious", "w") as f:
            f.write("ORIGINAL")
        src = os.path.join(self.d, "evil")
        os.makedirs(src + "/keep")
        with open(src + "/keep/precious", "w") as f:
            f.write("CLOBBERED")
        pub = os.path.join(self.d, "pub")
        os.makedirs(pub + "/secret")
        with open(pub + "/secret/k", "w") as f:
            f.write("SECRET")
        write_grants({"deny": [f"*({tgt}/keep/**)", f"*({pub}/secret/**)"]})
        e = self.err("transfer.new", {"from": src, "to": tgt, "on_conflict": "replace"}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(rd(tgt + "/keep/precious"), "ORIGINAL")
        self.assertEqual(self.err("transfer.new", {"from": pub, "to": self.d + "/out"}, S("a")).code, "denied")
        self.assertFalse(os.path.exists(self.d + "/out"))
        # an ask below is a refusal too (it can't be asked about as a whole)
        write_grants({"ask": [f"transfer.new({pub}/secret/**)"]})
        self.assertEqual(self.err("transfer.new", {"from": pub, "to": self.d + "/out"}, S("a")).code, "denied")
        # a file on its own is only that file; and you are never refused
        self.settle(self.call("transfer.new", {"from": pub + "/secret/k", "to": self.d + "/k"}, U), U)
        self.settle(self.call("transfer.new", {"from": pub, "to": self.d + "/out"}, U), U)
        self.assertEqual(rd(self.d + "/out/secret/k"), "SECRET")

    def test_grovys_own_folders(self):
        cfg = os.path.realpath(core.config_dir())
        os.makedirs(cfg, exist_ok=True)
        state = os.path.realpath(core.state_dir())
        secret = os.path.join(state, "secret-for-test")
        with open(secret, "w") as f:
            f.write("TOKEN")
        self.addCleanup(os.unlink, secret)
        g = os.path.join(cfg, "grants.json")
        for caller in (L, S("a")):
            for args in ({"from": secret, "to": self.d + "/tok"},
                         {"from": self.src + "/a.txt", "to": g, "on_conflict": "replace"},
                         {"from": self.src, "to": cfg + "/plugins-for-test"},
                         {"from": os.path.dirname(cfg), "to": self.d + "/cfgcopy"},   # a folder holding them
                         {"from": self.src, "to": os.path.dirname(cfg)}):   # merged into one holding them
                e = self.err("transfer.new", args, caller)
                self.assertEqual(e.code, "denied", (caller.principal, args))
                self.assertIn("grovy's", e.message)
        self.assertFalse(os.path.exists(self.d + "/tok"))
        self.assertFalse(os.path.exists(g))
        self.assertFalse(os.path.exists(cfg + "/plugins-for-test"))

    def test_a_bind_mount_of_them_in_the_tree_is_not_walked(self):
        """One met inside the tree (a bind mount: the same device and inode as grovy's own) is neither read nor
        written for anyone but you (simulated: the plugin Api's own_folders names a folder of the source)."""
        sub = os.stat(os.path.join(self.src, "sub"))
        with mock.patch.object(plugins.Api, "own_folders", lambda api: {(sub.st_dev, sub.st_ino)}):
            p = self.settle(self.call("transfer.new", {"from": self.src, "to": self.dst}, S("a")), S("a"))
            self.assertEqual(p["state"], "rejected")
            self.assertFalse(os.path.exists(os.path.join(self.dst, "sub")))
            self.assertEqual(rd(os.path.join(self.dst, "a.txt")), "alpha")
            # the destination too
            os.makedirs(self.d + "/d2/sub")
            d2 = os.stat(self.d + "/d2/sub")
        with mock.patch.object(plugins.Api, "own_folders", lambda api: {(d2.st_dev, d2.st_ino)}):
            p = self.settle(self.call("transfer.new", {"from": self.src, "to": self.d + "/d2"}, S("a")), S("a"))
            self.assertEqual(p["state"], "rejected")
            self.assertEqual(os.listdir(self.d + "/d2/sub"), [])
            p = self.settle(self.call("transfer.new", {"from": self.src, "to": self.d + "/d3"}, U), U)   # you: copied
            self.assertEqual(p["state"], "resolved")
