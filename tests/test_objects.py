"""Objects (grovylib/objects.py, docs/commands.md §3): watches and versions, streams, promises, handles, persistence,
and their transports (HTTP, socket, Python, CLI)."""
from _base import *  # noqa: F401,F403
from grovylib import objects, registry  # noqa: E402

U = registry.Caller.user()
S = registry.Caller("session", "a")


def drain(sub, t=0.3):
    """Messages until none comes for `t` seconds."""
    out = []
    while True:
        m = sub.next(t)
        if m is None:
            return out
        out.append(m)


class TestVersions(StoreCase):
    def test_epoch_is_new_at_every_start_and_old_versions_never_match(self):
        code, p = self.store.publish_page("a", "rep", "", "<p>1</p>")
        at = p["at"]
        self.assertIsNone(self.store.objects.check_version(at, "page:" + p["id"]))
        again = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a: None)
        self.assertNotEqual(again.objects.epoch, self.store.objects.epoch)
        code, res = again.publish_page("a", "rep", "", "<p>2</p>", if_version=at)
        self.assertEqual(code, 409)
        self.assertIn("restarted", res)

    def test_if_version_is_checked_with_the_write(self):
        reg = self.store.registry
        got = reg.call(self.store, "page.new", {"session": "a", "name": "rep", "html": "<p>1</p>"}, S)
        seen = reg.call(self.store, "page.get", {"page": "a/rep"}, S)["at"]
        self.assertEqual(seen, got["at"])
        self.store.share_page(got["id"], True)   # someone else changed it
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "page.new", {"session": "a", "name": "rep", "html": "<p>mine</p>", "if_version": seen}, S)
        self.assertEqual(c.exception.code, "conflict")
        self.assertEqual(self.store.page_html(got["id"])[1], b"<p>1</p>")   # not written
        fresh = reg.call(self.store, "page.list", {}, S)[0]["at"]
        reg.call(self.store, "page.new", {"session": "a", "name": "rep", "html": "<p>2</p>", "if_version": fresh}, S)
        with self.assertRaises(registry.CmdError) as c:   # a page that isn't there has no version to match
            reg.call(self.store, "page.new", {"session": "a", "name": "new", "html": "x", "if_version": fresh}, S)
        self.assertEqual(c.exception.code, "conflict")
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "page.new", {"session": "a", "name": "rep", "html": "x", "if_version": "nope"}, S)
        self.assertEqual(c.exception.code, "conflict")

    def test_if_version_two_writers_one_wins(self):
        """Both read the same version and write at once: exactly one gets through (the check is under Store.lock,
        in the same critical section as the write)."""
        code, p = self.store.publish_page("a", "rep", "", "<p>0</p>")
        at, results = p["at"], []
        barrier = threading.Barrier(8)

        def go(i):
            barrier.wait()
            results.append(self.store.publish_page("a", "rep", "", f"<p>{i}</p>", if_version=at)[0])
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(results), [200] + [409] * 7)
        self.assertEqual(self.store.list_pages()[0]["version"], 2)

    def test_a_watch_version_works_as_if_version(self):
        code, p = self.store.publish_page("a", "rep", "", "<p>0</p>")
        sub = self.store.objects.watch_command(U, "page.get", {"page": p["id"]})
        v = sub.next(1)["version"]
        self.assertEqual(self.store.publish_page("a", "rep", "", "<p>1</p>", if_version=v)[0], 200)
        self.assertEqual(self.store.publish_page("a", "rep", "", "<p>2</p>", if_version=v)[0], 409)
        sub.close()


class TestWatch(StoreCase):
    def test_derived_watch_notifies_only_when_the_value_changes(self):
        sub = self.store.objects.watch_command(U, "session.get", {"session": "a"})
        first = sub.next(1)
        self.assertEqual(first["result"]["session"]["name"], "a")
        self.store.publish("a")   # invalidated, but nothing changed: no message
        self.assertIsNone(sub.next(0.4))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hi"))
        m = sub.next(2)
        self.assertEqual(m["result"]["session"]["state"], "working")
        self.assertNotEqual(m["version"], first["version"])
        sub.close()
        self.assertEqual(self.store.objects.derived, {})   # the last watcher gone: nothing left computing

    def test_changes_while_nobody_reads_are_one_message(self):
        cid, cell = self.store.objects.cell_new(U, "test", 0)
        sub = self.store.objects.watch_handle(cid)
        self.assertEqual(sub.next(1)["value"], 0)
        for i in range(1, 20):
            self.store.objects.cell_set(cell, i)
        self.assertEqual([m["value"] for m in drain(sub)], [19])
        self.store.objects.cell_set(cell, 19)   # the same value: nothing to say
        self.assertIsNone(sub.next(0.2))

    def test_min_interval(self):
        cid, cell = self.store.objects.cell_new(U, "test", 0)
        sub = self.store.objects.watch_handle(cid, min_interval=0.5)
        sub.next(1)
        t = time.monotonic()
        self.store.objects.cell_set(cell, 1)
        self.store.objects.cell_set(cell, 2)
        m = sub.next(3)
        self.assertGreaterEqual(time.monotonic() - t, 0.45)
        self.assertEqual(m["value"], 2)

    def test_sharing_never_crosses_principals_unless_caller_independent(self):
        o = self.store.objects
        B = registry.Caller("session", "b")
        subs = [o.watch_command(U, "session.get", {"session": "a"}),
                o.watch_command(U, "session.get", {"session": "a"}),
                o.watch_command(B, "session.get", {"session": "a"}),
                o.watch_command(S, "session.get", {"session": "self"})]   # self = a, for this caller
        self.assertEqual(len(o.derived), 3)   # you; b looking at a; a looking at itself: never shared
        self.assertTrue(subs[0].next(1)["result"].get("events") is not None)
        self.assertTrue(subs[2].next(1)["result"]["limited"])   # each principal gets its own view
        self.assertIsNotNone(subs[3].next(1)["result"].get("events"))   # a session sees itself in full
        subs += [o.watch_command(U, "page.list", {}), o.watch_command(S, "page.list", {})]
        self.assertEqual(len(o.derived), 4)
        for s in subs:
            s.close()

    def test_only_read_commands_can_be_watched(self):
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.watch_command(U, "session.stop", {"session": "a"})
        self.assertEqual(c.exception.code, "invalid")
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.watch_command(U, "session.get", {"session": "zz"})
        self.assertEqual(c.exception.code, "not_found")

    def test_page_changes_reach_page_watches(self):
        sub = self.store.objects.watch_command(S, "page.list", {})
        self.assertEqual(sub.next(1)["result"], [])
        self.store.publish_page("a", "rep", "", "<p>1</p>")
        self.assertEqual([p["name"] for p in sub.next(2)["result"]], ["rep"])
        sub.close()

    def test_grant_change_ends_a_watch_no_longer_allowed(self):
        o = self.store.objects
        sub = o.watch_command(S, "session.get", {"session": "a"})
        sub.next(1)
        allowed = {"session"}

        def authorize(store_, caller, name, resources):
            return "allow" if caller.principal in allowed else "deny"
        with mock.patch.object(self.store.registry, "authorize", authorize):
            o.grants_changed()
            self.assertIsNone(sub.next(0.3))   # still allowed: nothing to say
            allowed.clear()
            o.grants_changed()
            m = sub.next(2)
            self.assertEqual(m["error"]["code"], "denied")   # a last "changed", whose reading is denied
            self.assertEqual(sub.next(0.1), {"end": True})


class TestHandles(StoreCase):
    def test_origin_is_rechecked_on_every_access(self):
        o = self.store.objects
        res = self.store.registry.call(self.store, "stream.new", {"text": "hi"}, S)
        self.assertEqual(o.stream_read(res["id"])["data"], b"hi")
        deny = lambda store_, caller, name, resources: "deny" if caller.principal == "session" else "allow"  # noqa: E731
        with mock.patch.object(self.store.registry, "authorize", deny):
            with self.assertRaises(registry.CmdError) as c:   # any holder: the creator's authority is gone
                o.stream_read(res["id"])
            self.assertEqual(c.exception.code, "denied")
            with self.assertRaises(registry.CmdError):
                o.watch_handle(res["stream"])
        self.assertEqual(o.stream_read(res["id"])["data"], b"hi")   # allowed again

    def test_handle_encoding(self):
        self.assertEqual(objects.handle_id({"$stream": "a" * 32}), "a" * 32)
        self.assertEqual(objects.handle_id("b" * 32), "b" * 32)
        self.assertIsNone(objects.handle_id({"$nope": "a" * 32}))
        self.assertIsNone(objects.handle_id({"$stream": "../x"}))

    def test_revoke_and_ttl(self):
        o = self.store.objects
        pid, res = o.promise_new(U, "test", ttl=60)
        sub = o.watch_handle({"$promise": pid})
        sub.next(1)
        o.revoke(pid)
        self.assertEqual(sub.next(1)["error"]["code"], "not_found")
        sid, w = o.stream_new(U, data=b"x", ttl=1)
        with mock.patch.object(time, "time", lambda: 1e12):
            o.sweep()
        with self.assertRaises(registry.CmdError):
            o.stream_read(sid)
        self.assertEqual(o._stream_files(sid), [])
        self.assertEqual(o.disk, 0)

    def test_ids_are_unguessable_and_writers_are_kept_hashed(self):
        o = self.store.objects
        sid, w = o.stream_new(U, data=b"x")
        self.assertRegex(sid, "^[0-9a-f]{32}$")
        with open(os.path.join(o.sdir, sid + ".json")) as f:
            self.assertNotIn(w, f.read())


class TestStreams(StoreCase):
    def test_offsets_and_writer_only_append(self):
        o, reg = self.store.objects, self.store.registry
        res = reg.call(self.store, "stream.new", {"open": True, "name": "log.txt"}, S)
        sid, w = res["id"], res["writer"]
        reg.call(self.store, "stream.send", {"writer": w, "text": "hello "}, S)
        reg.call(self.store, "stream.send", {"writer": w, "text": "world", "at": 6}, S)
        got = reg.call(self.store, "stream.get", {"stream": sid, "from": 6}, S)
        self.assertEqual((objects.unb64(got["data"]), got["next"], got["state"], got["eof"]), (b"world", 11, "open", False))
        with self.assertRaises(registry.CmdError) as c:   # the read handle can't write
            reg.call(self.store, "stream.send", {"writer": sid, "text": "x"}, S)
        self.assertEqual(c.exception.code, "not_found")
        with self.assertRaises(registry.CmdError) as c:   # a resuming writer that is wrong about the size
            reg.call(self.store, "stream.send", {"writer": w, "text": "x", "at": 3}, S)
        self.assertEqual((c.exception.code, c.exception.data), ("conflict", {"size": 11}))
        reg.call(self.store, "stream.finish", {"writer": w}, S)
        self.assertTrue(o.stream_read(sid, 11)["eof"])
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "stream.send", {"writer": w, "text": "x"}, S)
        self.assertEqual(c.exception.code, "conflict")
        with self.assertRaises(registry.CmdError) as c:
            o.stream_read(sid, 12)
        self.assertEqual(c.exception.code, "invalid")

    def test_wait_for_more(self):
        o = self.store.objects
        sid, w = o.stream_new(U, open_=True)
        threading.Timer(0.2, o.stream_send, (w, b"late")).start()
        t = time.monotonic()
        self.assertEqual(o.stream_read(sid, 0, wait=5)["data"], b"late")
        self.assertLess(time.monotonic() - t, 3)

    def test_open_window_and_gone(self):
        o = self.store.objects
        with mock.patch.object(objects, "SEG", 4), mock.patch.object(objects, "OPEN_WINDOW", 8):
            sid, w = o.stream_new(U, open_=True)
            for i in range(10):
                o.stream_send(w, b"%02d" % i)   # 20 bytes
            got = o.stream_read(sid, 12)   # at least the last 8 bytes, dropped a segment (4) at a time
            self.assertEqual((got["data"], got["earliest"]), (b"06070809", 12))
            with self.assertRaises(registry.CmdError) as c:
                o.stream_read(sid, 8)
            self.assertEqual((c.exception.code, c.exception.data["earliest"]), ("gone", 12))
            self.assertEqual(c.exception.http_status, 410)
            self.assertEqual(len(o._stream_files(sid)), 3)   # the meta and two segments
            o.stream_finish(w)
            self.assertEqual(o.stream_read(sid, 12)["data"], b"06070809")   # closed: kept as it is

    def test_size_and_disk_limits(self):
        o = self.store.objects
        with mock.patch.object(objects, "STREAM_MAX", 10):
            sid, w = o.stream_new(U, open_=True)
            o.stream_send(w, b"x" * 10)
            with self.assertRaises(registry.CmdError) as c:
                o.stream_send(w, b"y")
            self.assertEqual(c.exception.code, "invalid")
        with mock.patch.object(objects, "DISK_MAX", 15):
            with self.assertRaises(registry.CmdError) as c:
                o.stream_new(U, data=b"z" * 10)
            self.assertEqual(c.exception.code, "unavailable")

    def test_path_stream_is_the_original_bytes_or_nothing(self):
        path = os.path.join(self.dir, "out.bin")
        with open(path, "wb") as f:
            f.write(b"original")
        res = self.store.registry.call(self.store, "stream.new", {"path": path}, U)
        self.assertEqual((res["state"], res["size"], res["name"]), ("closed", 8, "out.bin"))
        o = self.store.objects
        self.assertEqual(o.stream_read(res["id"], 4)["data"], b"inal")
        with open(path, "wb") as f:   # same size, new bytes
            f.write(b"changed!")
        os.utime(path, ns=(1, 1))
        with self.assertRaises(registry.CmdError) as c:
            o.stream_read(res["id"])
        self.assertEqual(c.exception.code, "conflict")
        os.unlink(path)
        with self.assertRaises(registry.CmdError):
            o.stream_read(res["id"])
        with self.assertRaises(registry.CmdError) as c:
            self.store.registry.call(self.store, "stream.new", {"path": self.dir}, U)
        self.assertEqual(c.exception.code, "invalid")
        with self.assertRaises(registry.CmdError) as c:   # from the phone, a relative path means nothing
            self.store.registry.call(self.store, "stream.new", {"path": "x"}, U)
        self.assertEqual(c.exception.code, "invalid")

    def test_a_file_changed_while_being_read_stops_short(self):
        path = os.path.join(self.dir, "big.bin")
        with open(path, "wb") as f:
            f.write(b"a" * 300000)
        sid, w = self.store.objects.stream_new(U, path=path)
        snap, n, chunks = self.store.objects.stream_chunks(sid)
        next(chunks)
        with open(path, "ab") as f:
            f.write(b"b")
        with self.assertRaises(registry.CmdError):
            for _ in chunks:
                pass

    def test_stream_watch_follows_length_and_state(self):
        o = self.store.objects
        sid, w = o.stream_new(U, open_=True)
        sub = o.watch_handle({"$stream": sid})
        self.assertEqual(sub.next(1)["value"]["size"], 0)
        o.stream_send(w, b"abc")
        self.assertEqual(sub.next(1)["value"]["size"], 3)
        o.stream_finish(w, error="make failed")
        v = sub.next(1)["value"]
        self.assertEqual((v["state"], v["error"]["message"]), ("failed", "make failed"))

    def test_remove_with_the_writer(self):
        o, reg = self.store.objects, self.store.registry
        res = reg.call(self.store, "stream.new", {"data": objects.b64(b"\x00\x01")}, S)
        self.assertEqual(o.stream_read(res["id"])["data"], b"\x00\x01")
        reg.call(self.store, "stream.remove", {"writer": res["writer"]}, S)
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "stream.get", {"stream": res["id"]}, S)
        self.assertEqual(c.exception.code, "not_found")


class TestPromisesAndCells(StoreCase):
    def test_settle_once(self):
        o = self.store.objects
        pid, r = o.promise_new(U, "test")
        self.assertEqual(o.get(pid)["value"], {"state": "pending"})
        o.promise_settle(r, value={"ok": 1})
        with self.assertRaises(registry.CmdError) as c:
            o.promise_settle(r, error={"code": "failed", "message": "late"})
        self.assertEqual(c.exception.code, "conflict")
        self.assertEqual(o.get({"$promise": pid})["value"], {"state": "resolved", "value": {"ok": 1}})
        with self.assertRaises(registry.CmdError):   # the read handle can't settle it
            o.promise_settle(pid, value=1)


class TestRestart(StoreCase):
    def restart(self):
        return store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a: None).objects

    def test_what_survives_a_restart(self):
        o = self.store.objects
        closed = o.stream_new(U, data=b"kept")[0]
        outside, ow = o.stream_new(S, open_=True, data=b"half")
        inside, iw = o.stream_new(U, open_=True, data=b"plugin's", inside=True)
        pend, pr = o.promise_new(U, "test")
        done, dr = o.promise_new(U, "test")
        o.promise_settle(dr, value=42)
        keep, kc = o.cell_new(U, "test", {"x": 1}, persistent=True)
        lost, lc = o.cell_new(U, "test", {"x": 2})
        o.cell_set(kc, {"x": 3})

        o2 = self.restart()
        self.assertEqual(o2.stream_read(closed)["data"], b"kept")
        # an outside writer carries on from its offset
        self.assertEqual(o2.stream_read(outside)["state"], "open")
        self.assertEqual(o2.stream_send(ow, b"+rest", at=4), {"size": 9})
        self.assertEqual(o2.stream_read(outside)["data"], b"half+rest")
        # a writer that was the old daemon: failed, readers keep what was written
        got = o2.stream_read(inside)
        self.assertEqual((got["state"], got["error"]["message"][:11], got["data"]), ("failed", "interrupted", b"plugin's"))
        # pending promises are rejected, never resurrected; settled ones stay
        self.assertEqual(o2.get(pend)["value"]["state"], "rejected")
        self.assertIn("interrupted", o2.get(pend)["value"]["error"]["message"])
        with self.assertRaises(registry.CmdError):
            o2.promise_settle(pr, value=1)
        self.assertEqual(o2.get(done)["value"], {"state": "resolved", "value": 42})
        self.assertEqual(o2.get(keep)["value"], {"x": 3})
        with self.assertRaises(registry.CmdError):
            o2.get(lost)
        self.assertEqual(o2.disk, len(b"kept") + len(b"half+rest") + len(b"plugin's"))

    def test_a_torn_append_and_stray_segments(self):
        o = self.store.objects
        sid, w = o.stream_new(S, open_=True, data=b"abc")
        with open(o._seg_path(sid, 0), "ab") as f:   # bytes written, the process gone before it answered
            f.write(b"d")
        stray = o._seg_path("f" * 32, 0)
        with open(stray, "wb") as f:
            f.write(b"x")
        o2 = self.restart()
        self.assertEqual(o2.stream_read(sid)["data"], b"abcd")
        self.assertFalse(os.path.exists(stray))
        with self.assertRaises(registry.CmdError) as c:   # the writer resumes from what is really there
            o2.stream_send(w, b"d", at=3)
        self.assertEqual(c.exception.data, {"size": 4})


class TestReviewFixes(StoreCase):
    """Defects the adversarial reviews of phase 3 found; each test fails on 604ec40."""

    def _blocked(self, fn, *args):
        """Run fn in a thread while core.atomic_write_json blocks; returns (release, thread) once it is blocked."""
        entered, release = threading.Event(), threading.Event()
        real = core.atomic_write_json

        def slow(path, data):
            entered.set()
            release.wait(5)
            return real(path, data)
        patch = mock.patch.object(core, "atomic_write_json", slow)
        patch.start()
        self.addCleanup(patch.stop)
        t = threading.Thread(target=fn, args=args)
        t.start()
        self.assertTrue(entered.wait(5))
        return release, t

    def assert_touch_is_quick(self):
        done = threading.Event()
        threading.Thread(target=lambda: (self.store.objects.touch("page:x"), done.set()), daemon=True).start()
        self.assertTrue(done.wait(1), "touch() (under Store.lock) waited on a file write")

    def test_1_no_file_io_under_cond_stream_meta(self):
        o = self.store.objects
        sid, w = o.stream_new(U, open_=True)
        release, t = self._blocked(o.stream_finish, w)
        try:
            self.assert_touch_is_quick()
        finally:
            release.set()
            t.join()

    def test_1_no_file_io_under_cond_promises(self):
        o = self.store.objects
        pid, r = o.promise_new(U, "test")
        release, t = self._blocked(o.promise_settle, r, 1)
        try:
            self.assert_touch_is_quick()
        finally:
            release.set()
            t.join()

    def test_1_removal_never_lists_the_folder_per_stream(self):
        o = self.store.objects
        for _ in range(30):
            o.stream_new(U, data=b"x", ttl=1)
        with mock.patch("os.listdir", wraps=os.listdir) as ls, mock.patch.object(time, "time", lambda: 1e12):
            o.sweep()
        self.assertEqual(ls.call_count, 0)
        self.assertEqual(os.listdir(o.sdir), [])

    def test_1_values_are_bounded_in_total(self):
        o = self.store.objects
        with mock.patch.object(objects, "VALUES_MAX", 100):
            o.cell_new(U, "test", "x" * 60)
            with self.assertRaises(registry.CmdError) as c:
                o.cell_new(U, "test", "y" * 60)
            self.assertEqual(c.exception.code, "unavailable")

    def test_2_watches_never_wait(self):
        sid, w = self.store.objects.stream_new(U, open_=True)
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.watch_command(U, "stream.get", {"stream": sid, "wait": 5})
        self.assertEqual(c.exception.code, "invalid")

    def test_2_a_slow_read_command_does_not_starve_others(self):
        slow, inside, gate = threading.Event(), threading.Event(), threading.Event()

        def slow_get(call):
            if slow.is_set():
                inside.set()
                gate.wait(10)
            return "v"
        self.store.registry.define("test.get", slow_get, read=True, depends=["slow"])
        s1 = self.store.objects.watch_command(U, "test.get", {})
        s2 = self.store.objects.watch_command(U, "page.list", {})
        s1.next(1), s2.next(1)
        slow.set()
        self.store.objects.invalidate("slow")
        try:
            self.assertTrue(inside.wait(5))   # the slow one is being recomputed now, and stays so
            self.store.publish_page("a", "rep", "", "<p>1</p>")
            self.assertIsNotNone(s2.next(3), "page.list waited for an unrelated slow command")
        finally:
            gate.set()
        s1.close(), s2.close()

    def test_3_cwd_is_not_part_of_a_watch(self):
        o = self.store.objects
        subs = [o.watch_command(registry.Caller("session", "a", f"/tmp/{i}"), "session.get", {"session": "a"})
                for i in range(5)]
        self.assertEqual(len(o.derived), 1)
        for s in subs:
            s.close()

    def test_3_watches_per_caller_are_capped(self):
        o = self.store.objects
        with mock.patch.object(objects, "SUBS_PER_CALLER", 2):
            subs = [o.watch_command(S, "session.get", {"session": "a"}) for _ in range(2)]
            with self.assertRaises(registry.CmdError) as c:
                o.watch_command(S, "session.list", {})
            self.assertEqual(c.exception.code, "unavailable")
            subs[0].close()
            subs.append(o.watch_command(S, "session.list", {}))   # room again
        for s in subs:
            s.close()

    def test_4_a_change_during_the_first_computation_is_not_lost(self):
        reg, first = self.store.registry, [True]
        real = reg.call

        def call(store_, name, args, caller, info=None, **kw):
            res = real(store_, name, args, caller, info=info, **kw)
            if first and name == "session.get":
                first.clear()
                self.store.ingest("a", ev("UserPromptSubmit", prompt="hi"))   # after our read, before we register
            return res
        with mock.patch.object(reg, "call", call):
            sub = self.store.objects.watch_command(U, "session.get", {"session": "a"})
            self.assertEqual(sub.next(1)["result"]["session"]["state"], "starting")
            m = sub.next(2)
        self.assertIsNotNone(m, "the watch stayed stale")
        self.assertEqual(m["result"]["session"]["state"], "working")
        sub.close()

    def test_5_an_open_stream_written_to_outlives_its_first_ttl_across_a_restart(self):
        o = self.store.objects
        real = time.time()
        with mock.patch.object(time, "time", lambda: real - 1000):
            sid, w = o.stream_new(S, open_=True, ttl=60)
        o.stream_send(w, b"still going")
        o2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a: None).objects
        self.assertEqual(o2.stream_read(sid)["data"], b"still going")

    def test_6_a_rewrite_with_mtime_set_back_is_a_conflict(self):
        path = os.path.join(self.dir, "f.txt")
        with open(path, "wb") as f:
            f.write(b"original")
        sid, w = self.store.objects.stream_new(U, path=path)
        st = os.stat(path)
        time.sleep(0.02)
        with open(path, "r+b") as f:
            f.write(b"swapped!")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.stream_read(sid)
        self.assertEqual(c.exception.code, "conflict")

    def test_7_a_path_that_isnt_what_was_resolved_is_refused(self):
        real = os.path.join(self.dir, "secret.txt")
        with open(real, "w") as f:
            f.write("s")
        link = os.path.join(self.dir, "innocent.txt")
        os.symlink(real, link)   # swapped in after the grant saw `link`'s realpath
        with self.assertRaises(registry.CmdError) as c:
            self.store.objects.stream_new(U, path=link)
        self.assertEqual(c.exception.code, "invalid")

    def test_8_closing_unread_chunks_closes_the_file(self):
        path = os.path.join(self.dir, "f.bin")
        with open(path, "wb") as f:
            f.write(b"abc")
        sid, w = self.store.objects.stream_new(U, path=path)
        opened, real_open = [], os.open

        def track(p, *a, **k):
            fd = real_open(p, *a, **k)
            if p == path:
                opened.append(fd)
            return fd
        with mock.patch.object(os, "open", track), mock.patch.object(os, "close", wraps=os.close) as close:
            snap, n, chunks = self.store.objects.stream_chunks(sid)
            chunks.close()   # never iterated: the client left while the headers were being sent
        self.assertEqual(len(opened), 1)
        self.assertIn(mock.call(opened[0]), close.call_args_list)

    def test_9_a_recomputation_never_moves_a_version_back(self):
        o = self.store.objects
        sub = o.watch_command(U, "page.list", {})
        sub.next(1)
        d = next(iter(o.derived.values()))
        with o.cond:
            d.n = 10 ** 9
        computed = d.computed
        o.invalidate("page")
        for _ in range(200):
            if d.computed != computed and not getattr(d, "computing", False):
                break
            time.sleep(0.01)
        self.assertEqual(d.n, 10 ** 9)
        sub.close()

    def test_10_one_denied_watcher_does_not_poison_a_shared_watch(self):
        o = self.store.objects
        s_subs = [o.watch_command(registry.Caller("session", f"s{i}"), "page.list", {}) for i in range(8)]
        u_sub = o.watch_command(U, "page.list", {})
        for x in s_subs + [u_sub]:
            x.next(1)
        self.assertEqual(len(o.derived), 1)   # caller_independent: one computation for all nine
        deny = lambda store_, caller, name, resources: "deny" if caller.principal == "session" else "allow"  # noqa: E731
        with mock.patch.object(self.store.registry, "authorize", deny):
            o.grants_changed()
            self.assertEqual(s_subs[0].next(2)["error"]["code"], "denied")
            m = u_sub.next(0.6)
            self.assertTrue(m is None or "result" in m, m)   # not the session's denial
        for x in s_subs + [u_sub]:
            x.close()

    def test_11_a_closed_stream_keeps_all_it_was_given(self):
        o = self.store.objects
        with mock.patch.object(objects, "SEG", 4), mock.patch.object(objects, "OPEN_WINDOW", 8):
            sid, w = o.stream_new(U, data=b"0123456789abcdefghij")
            self.assertEqual(o.stream_read(sid)["data"], b"0123456789abcdefghij")

    def test_11_a_failed_write_leaves_nothing_behind(self):
        o = self.store.objects
        before = (o.disk, sorted(os.listdir(o.sdir)) if os.path.isdir(o.sdir) else [])
        with mock.patch.object(os, "write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(registry.CmdError):
                o.stream_new(U, data=b"x" * 10)
        self.assertEqual((o.disk, sorted(os.listdir(o.sdir))), before)


class TestReviewFixes2(StoreCase):
    """The second review pass; each fails on 33b5949."""

    def assert_disk(self, o):
        with o.cond:
            live = sum(s.size - s.earliest for s in o.streams.values() if not s.path)
            self.assertEqual(o.disk, live)

    def test_1_removed_during_an_append_past_the_window(self):
        o = self.store.objects
        with mock.patch.object(objects, "SEG", 4), mock.patch.object(objects, "OPEN_WINDOW", 8):
            sid, w = o.stream_new(U, open_=True, data=b"0123456")
            real = o._write

            def write(s, start, data):
                t = threading.Thread(target=o.stream_remove, args=(w,))
                t.start()
                for _ in range(200):   # removal has detached it (its cleanup then waits for this append)
                    if s.gone is not None:
                        break
                    time.sleep(0.005)
                return real(s, start, data)
            with mock.patch.object(o, "_write", write):
                o.stream_send(w, b"789abcdef")
            for _ in range(200):
                if not o._stream_files(sid):
                    break
                time.sleep(0.01)
        self.assertEqual(o.disk, 0)
        self.assertEqual(o._stream_files(sid), [])
        self.assert_disk(o)

    def test_2_a_failed_new_past_the_window_refunds_once(self):
        o = self.store.objects
        real = core.atomic_write_json

        def fail(path, data):
            if os.sep + "streams" + os.sep in path:
                raise OSError(28, "No space left on device")
            return real(path, data)
        with mock.patch.object(objects, "SEG", 4), mock.patch.object(objects, "OPEN_WINDOW", 8), \
                mock.patch.object(core, "atomic_write_json", fail):
            with self.assertRaises(registry.CmdError):
                o.stream_new(U, open_=True, data=b"x" * 20)
        self.assertEqual(o.disk, 0)
        self.assert_disk(o)

    def test_3_path_streams_work_where_the_system_cant_name_an_fd(self):
        path = os.path.join(self.dir, "f.txt")
        with open(path, "wb") as f:
            f.write(b"bytes")
        real_readlink = os.readlink

        def no_proc(p, *a, **k):
            if str(p).startswith("/proc/self/fd/"):
                raise OSError(2, "No such file or directory")
            return real_readlink(p, *a, **k)
        with mock.patch.object(os, "readlink", no_proc), mock.patch.object(sys, "platform", "freebsd14"):
            sid, w = self.store.objects.stream_new(U, path=path)
            self.assertEqual(self.store.objects.stream_read(sid)["data"], b"bytes")
            link = os.path.join(self.dir, "link.txt")
            os.symlink(path, link)
            with self.assertRaises(registry.CmdError):   # still refused: not canonical
                self.store.objects.stream_new(U, path=link)

    def test_4_unsortable_result_keys_never_kill_the_recomputation(self):
        o, bad = self.store.objects, threading.Event()
        self.store.registry.define("test.get", lambda call: {1: "a", "b": 2} if bad.is_set() else {"ok": 1},
                                   read=True, depends=["bad"], args={"type": "object", "properties": {
                                       "i": {"type": "integer"}}})
        with self.assertRaises(registry.CmdError):   # refused as not JSON, never a TypeError
            bad.set()
            o.watch_command(U, "test.get", {"i": 99})
        bad.clear()
        subs = [o.watch_command(U, "test.get", {"i": i}) for i in range(6)]
        for x in subs:
            x.next(1)
        bad.set()
        o.invalidate("bad")
        for x in subs:
            self.assertEqual(x.next(3)["error"]["code"], "failed")
        page = o.watch_command(U, "page.list", {})
        page.next(1)
        self.store.publish_page("a", "rep", "", "<p>1</p>")
        self.assertIsNotNone(page.next(3), "recomputation stopped")
        with o.cond:
            self.assertEqual(o.running, 0)
        for x in subs + [page]:
            x.close()

    def test_5_local_callers_are_counted_per_connection(self):
        o, L = self.store.objects, registry.Caller("local")
        with mock.patch.object(objects, "SUBS_PER_CALLER", 2), mock.patch.object(objects, "LOCAL_SUBS_MAX", 3):
            subs = [o.subscribe(L, "session.list", {}, client=("socket", i)) for i in range(3)]
            with self.assertRaises(registry.CmdError):   # the ceiling for all of them
                o.subscribe(L, "session.list", {}, client=("socket", 9))
            subs[0].close()
            subs.append(o.subscribe(L, "session.list", {}, client=("socket", 1)))   # one connection's second
            with self.assertRaises(registry.CmdError):   # its third
                o.subscribe(L, "session.list", {}, client=("socket", 1))
        for x in subs:
            x.close()
        self.assertEqual(o.sub_count, {})


class TestObjectTransports(unittest.TestCase):
    """HTTP (/api/watch, /api/stream/ID), the socket (watch), the Python client and the CLI."""

    @classmethod
    def setUpClass(cls):
        cls.sdir = tempfile.mkdtemp(dir=TMP)
        cls.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        cls.reg.start()
        cls.store = store.Store(cls.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        cls.store.reconcile()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, "tok"
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": cls.sdir}):
            cls.sock = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        cls.sock.store, cls.sock.url = cls.store, "http://grovy.test/"
        threading.Thread(target=cls.sock.serve_forever, daemon=True).start()
        cls.env = dict(os.environ, GROVY_STATE_DIR=cls.sdir, GROVY_SESSION="a", PYTHONPATH=ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.stopping = True
        cls.httpd.shutdown()
        cls.sock.shutdown()
        cls.sock.server_close()
        cls.reg.stop()

    def get(self, path):
        r = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer tok"})
        try:
            resp = urllib.request.urlopen(r, timeout=5)
            return resp.status, resp.headers, resp
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e

    def cli(self, *args, stdin=""):
        return subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), *args], input=stdin, env=self.env,
                              capture_output=True, timeout=20)

    def test_http_stream_is_a_download(self):
        sid, w = self.store.objects.stream_new(U, data=b"<script>alert(1)</script>", ctype="text/html",
                                               name="x.html")
        code, h, resp = self.get(f"/api/stream/{sid}?from=8")
        self.assertEqual(code, 200)
        self.assertEqual(resp.read(), b"alert(1)</script>")
        self.assertEqual(h["Content-Type"], "application/octet-stream")   # never rendered, whatever its type
        self.assertIn("attachment", h["Content-Disposition"])
        self.assertEqual(h["Content-Security-Policy"], "default-src 'none'")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual((h["X-Grovy-Stream-State"], h["X-Grovy-Stream-Next"]), ("closed", "25"))
        self.assertEqual(self.get("/api/stream/" + "0" * 32)[0], 404)
        self.assertEqual(self.get(f"/api/stream/{sid}?from=99")[0], 400)
        r = urllib.request.Request(self.base + f"/api/stream/{sid}")
        with self.assertRaises(urllib.error.HTTPError) as c:   # behind the login
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(c.exception.code, 401)

    def test_http_watch(self):
        cid, cell = self.store.objects.cell_new(U, "test", "one")
        code, h, resp = self.get(f"/api/watch?handle={cid}")
        self.assertEqual((code, h["Content-Type"]), (200, "text/event-stream"))
        line = resp.readline()
        self.assertEqual(json.loads(line[6:])["value"], "one")
        resp.readline()
        self.store.objects.cell_set(cell, "two")
        self.assertEqual(json.loads(resp.readline()[6:])["value"], "two")
        resp.close()
        code, h, resp = self.get("/api/watch?cmd=session.get&args=" + urllib.parse.quote('{"session":"a"}'))
        self.assertIn("events", json.loads(resp.readline()[6:])["result"])   # the phone is the user
        resp.close()
        code, h, resp = self.get("/api/watch?cmd=session.stop&args=" + urllib.parse.quote('{"session":"a"}'))
        self.assertEqual((code, json.loads(resp.read())["error"]["code"]), (400, "invalid"))

    def test_socket_watch_from_python(self):
        script = ("import grovy, json\n"
                  "for m in grovy.watch('session.get', session='self', timeout=10):\n"
                  "    print(json.dumps(m['result']['session']['state']), flush=True)\n"
                  "    break\n"
                  "try:\n"
                  "    next(grovy.watch('session.stop', session='a'))\n"
                  "except grovy.CommandError as e:\n"
                  "    print(e.code)\n")
        r = subprocess.run([sys.executable, "-c", script], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.stdout.split(), ['"starting"', "invalid"], r.stderr)

    def test_cli_watch(self):
        r = self.cli("watch", "session", "get", "self", "--count", "1", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["result"]["session"]["name"], "a")
        r = self.cli("watch", "session", "get", "self", "--count", "1", "--map", "_.session.name")
        self.assertRegex(r.stdout.decode(), r"^\d\d:\d\d:\d\d  a\n$")   # as grovy NOUN VERB prints it
        r = self.cli("watch", "session", "stop", "a")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_cli_stream_new_and_get(self):
        r = self.cli("stream", "new", "--name", "build.log", stdin=b"line 1\nline 2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        sid = r.stdout.decode().strip()
        self.assertEqual(self.store.objects.stream_read(sid)["state"], "closed")
        r = self.cli("stream", "get", sid, "--from", "7")
        self.assertEqual((r.returncode, r.stdout), (0, b"line 2\n"))
        path = os.path.join(self.sdir, "f.bin")
        with open(path, "wb") as f:
            f.write(bytes(range(256)) * 10)
        r = self.cli("stream", "new", "--path", path, "--json")
        res = json.loads(r.stdout)
        self.assertEqual(res["size"], 2560)
        self.assertEqual(self.cli("stream", "get", res["id"]).stdout, bytes(range(256)) * 10)
        r = self.cli("stream", "new", path)   # a FILE (not --path): its bytes, copied
        self.assertEqual(self.cli("stream", "get", r.stdout.decode().strip()).stdout, bytes(range(256)) * 10)
        r = self.cli("stream", "get", "0" * 32)
        self.assertEqual(r.returncode, 3)

    def test_python_streams(self):
        script = ("import grovy, sys\n"
                  "with grovy.stream_open('out.txt') as w:\n"
                  "    w.write('a' * 3000000)\n"
                  "    w.write(b'end')\n"
                  "data = b''.join(grovy.read(w.stream))\n"
                  "print(len(data), data[-3:].decode())\n"
                  "h = grovy.stream_new('small')\n"
                  "print(b''.join(grovy.read(h)).decode())\n")
        r = subprocess.run([sys.executable, "-c", script], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.split(), ["3000003", "end", "small"], r.stderr)



class TestPhase2And3Together(StoreCase):
    """Found reviewing the merge of phases 2 (grants, asks) and 3 (objects); each fails on ca312b8."""

    def setUp(self):
        super().setUp()
        from grovylib import grants
        self.grants = grants
        self.addCleanup(self._drop)

    def _write(self, obj):
        p = self.grants.path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as f:
            json.dump(obj, f)
        os.replace(p + ".tmp", p)

    def _drop(self):
        try:
            os.unlink(self.grants.path())
        except FileNotFoundError:
            pass

    def test_a_watch_never_asks_the_phone(self):
        self._write({"ask": ["session.get(b)"]})
        with mock.patch.object(type(self.store), "ask_open", side_effect=AssertionError("asked the phone")):
            with self.assertRaises(registry.CmdError) as c:
                self.store.objects.watch_command(S, "session.get", {"session": "b"})
        self.assertEqual(c.exception.code, "denied")
        self.assertIn("watch can't ask", c.exception.message)

    def test_shared_recomputes_are_not_under_grants(self):
        sub = self.store.objects.watch_command(U, "page.list", {})
        drain(sub)
        self._write({"defaults": False, "allow": ["session.*"]})   # nothing allows page.list for sessions or grovy
        self.store.publish_page("a", "p", "t", "<p>x</p>")
        got = drain(sub, 0.6)
        self.assertTrue(got)
        self.assertTrue(all("error" not in m for m in got), got)   # you still get your own watch's updates
        self.assertEqual([p["name"] for p in got[-1]["result"]], ["p"])
        sub.close()

    def test_a_command_making_a_handle_needs_allow_not_ask(self):
        self._write({"ask": ["stream.new"]})
        with mock.patch.object(type(self.store), "ask_open", side_effect=AssertionError("asked the phone")):
            with self.assertRaises(registry.CmdError) as c:
                self.store.registry.call(self.store, "stream.new", {"text": "x"}, S)
        self.assertIn("needs a grant that allows it", c.exception.message)

    def test_editing_grants_ends_a_watch_no_longer_allowed(self):
        sub = self.store.objects.watch_command(S, "session.get", {"session": "b"})
        drain(sub)
        self._write({"deny": ["session.get(b)"]})
        self.assertIsNone(sub.next(0.05))   # an idle look notices the edit...
        m = sub.next(2)                      # ...and the watch ends at once, without waiting for b to change
        self.assertEqual(m["error"]["code"], "denied")
        sub.close()


class TestLongLivedSlots(unittest.TestCase):
    """A session's watches can't take the slots its hooks need (merge review of phases 2 and 3)."""

    def test_watches_are_capped_below_the_socket_cap(self):
        self.assertLess(grovyd.LONG_SESSION, grovyd.SessionSocks.MAX_CONNECTIONS // 2)
        self.assertLess(grovyd.LONG_SHARED, grovyd.SockServer.MAX_CONNECTIONS // 2)
        sdir = tempfile.mkdtemp(dir=TMP)
        reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        reg.start()
        self.addCleanup(reg.stop)
        st = store.Store(sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        st.reconcile()
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": sdir}):
            srv = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        srv.store, srv.url = st, ""
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        conns, refused = [], None
        for i in range(grovyd.LONG_SHARED + 1):
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(10)
            c.connect(srv.server_address)
            c.sendall(json.dumps({"type": "watch", "cmd": "page.list", "args": {}}).encode() + b"\n")
            first = json.loads(c.makefile().readline())
            if "error" in first and first["error"].get("code") == "unavailable":
                refused = i
                c.close()
                break
            conns.append(c)
        self.assertEqual(refused, grovyd.LONG_SHARED)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": sdir}):
            reply = client.sock_request({"type": "status"}, timeout=5)   # a short message still gets through
        self.assertIn("pid", reply)
        for c in conns:
            c.close()



class TestReviewFixes(StoreCase):
    """Regressions from the adversarial review of the objects layer."""

    def test_slow_watches_cannot_starve_the_rest(self):
        # Six watches each slower than their interval, invalidated all the time: with POOL slots, picking the first
        # ready one let four of them take every slot for good and the last two never recomputed.
        reg = self.store.registry
        counts = collections.Counter()

        def mk(i):
            def fn(call):
                counts[i] += 1
                time.sleep(0.15)
                return {"i": i, "t": time.time()}
            return fn
        for i in range(6):
            reg.define(f"slow.r{i}", mk(i), read=True, depends=["slowkey"], caller_independent=True)
        subs = [self.store.objects.subscribe(U, f"slow.r{i}", {}) for i in range(6)]
        try:
            counts.clear()
            stop = time.monotonic() + 1.5
            while time.monotonic() < stop:
                self.store.objects.invalidate("slowkey")
                time.sleep(0.03)
            self.assertGreaterEqual(min(counts[i] for i in range(6)), 1, dict(counts))
        finally:
            for x in subs:
                x.close()

    def test_a_session_has_its_own_share_of_streams(self):
        reg, o = self.store.registry, self.store.objects
        with mock.patch.object(objects, "STREAMS_PER_CALLER", 3):
            mine = [reg.call(self.store, "stream.new", {"text": "x"}, S) for _ in range(3)]
            with self.assertRaises(registry.CmdError) as c:
                reg.call(self.store, "stream.new", {"text": "x"}, S)
            self.assertEqual(c.exception.code, "unavailable")
            reg.call(self.store, "stream.new", {"text": "x"}, registry.Caller("session", "b"))   # another's share
            reg.call(self.store, "stream.new", {"text": "x"}, U)                                # yours: no share
            # counted again after a restart
            again = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
            with self.assertRaises(registry.CmdError):
                again.registry.call(again, "stream.new", {"text": "x"}, S)
            reg.call(self.store, "stream.remove", {"writer": mine[0]["writer"]}, S)
            reg.call(self.store, "stream.new", {"text": "x"}, S)   # room again
        with mock.patch.object(objects, "DISK_PER_CALLER", 100):
            got = reg.call(self.store, "stream.new", {"text": "y" * 60, "open": True}, registry.Caller("session", "c"))
            with self.assertRaises(registry.CmdError) as c:
                reg.call(self.store, "stream.new", {"text": "y" * 60}, registry.Caller("session", "c"))
            self.assertEqual(c.exception.code, "unavailable")
            with self.assertRaises(registry.CmdError):
                o.stream_send(got["writer"], b"z" * 60)
            o.stream_send(got["writer"], b"z" * 30)
            reg.call(self.store, "stream.remove", {"writer": got["writer"]}, registry.Caller("session", "c"))
            self.assertNotIn(objects._caller_key(registry.Caller("session", "c")), o.quota)   # all given back

    def test_a_sessions_stream_lives_at_most_a_week(self):
        reg = self.store.registry
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "stream.new", {"text": "x", "ttl": objects.TTL_MAX}, S)
        self.assertEqual(c.exception.code, "invalid")
        reg.call(self.store, "stream.new", {"text": "x", "ttl": objects.TTL_MAX_OTHERS}, S)
        reg.call(self.store, "stream.new", {"text": "x", "ttl": objects.TTL_MAX}, U)

    def test_you_list_and_remove_any_stream(self):
        reg = self.store.registry
        got = reg.call(self.store, "stream.new", {"text": "hello", "name": "h.txt"}, S)
        (row,) = [r for r in reg.call(self.store, "stream.list", {}, U) if r["id"] == got["id"]]
        self.assertEqual((row["who"], row["size"], row["disk"], row["name"]), ("session a", 5, 5, "h.txt"))
        with self.assertRaises(registry.CmdError) as c:   # yours alone
            reg.call(self.store, "stream.list", {}, S)
        self.assertEqual(c.exception.code, "denied")
        with self.assertRaises(registry.CmdError) as c:
            reg.call(self.store, "stream.remove", {"stream": got["id"]}, S)
        self.assertEqual(c.exception.code, "denied")
        reg.call(self.store, "stream.remove", {"stream": got["id"]}, U)
        self.assertEqual(reg.call(self.store, "stream.list", {}, U), [])
        self.assertEqual(self.store.objects.disk, 0)

    def test_restart_after_a_crash_between_unlink_and_meta(self):
        # The window unlinks a segment, then rewrites the meta: a crash in between left the old earliest in the meta.
        # At start, a reader told `gone` with that earliest read from it and was told the same again, for ever.
        with mock.patch.object(objects, "SEG", 1024), mock.patch.object(objects, "OPEN_WINDOW", 4096):
            o = self.store.objects
            sid, w = o.stream_new(U, data=b"", open_=True)
            for _ in range(8):
                o.stream_send(w, b"z" * 1024)
            s = o.streams[sid]
            self.assertGreater(s.earliest, 0)
            path = os.path.join(o.sdir, sid + ".json")
            with open(path) as f:
                meta = json.load(f)
            meta["earliest"] = s.earliest - 1024   # the crash
            with open(path, "w") as f:
                json.dump(meta, f)
            o2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None).objects
            s2 = o2.streams[sid]
            self.assertEqual(s2.earliest, s.earliest)
            self.assertEqual(o2.disk, s.size - s.earliest)   # what the segments hold, not more
            got = o2.stream_read(sid, s2.earliest)
            self.assertEqual(len(got["data"]), s.size - s.earliest)

    def test_watches_on_ask_list_hear_new_asks(self):
        sub = self.store.objects.subscribe(U, "ask.list", {})
        try:
            self.assertEqual(sub.next(1)["result"], [])
            a = self.store.ask_open(S, "session.stop", {"session": "b"}, [("grovy:session", "b")], "test")
            m = sub.next(2)
            self.assertIsNotNone(m, "a watch on ask.list never heard of the new ask")
            self.assertEqual([x["id"] for x in m["result"]], [a["id"]])
            self.store.ask_answer(a["id"], "deny")
            m = sub.next(2)
            self.assertIsNotNone(m)
            self.assertEqual(m["result"], [])
        finally:
            sub.close()

    def test_watches_on_settings_and_commands_hear_changes(self):
        reg, o = self.store.registry, self.store.objects
        # (settings are files shared by the whole run: put them back)
        self.addCleanup(reg.call, self.store, "theme.set", {"theme": None}, U)
        self.addCleanup(reg.call, self.store, "extension.set", {"name": "push", "on": True}, U)
        self.addCleanup(reg.call, self.store, "model.set", {"model": None}, U)
        for cmd, change in [
                ("theme.get", lambda: reg.call(self.store, "theme.set", {"theme": "nature"}, U)),
                ("extension.list", lambda: reg.call(self.store, "extension.set", {"name": "push", "on": False}, U)),
                ("model.get", lambda: reg.call(self.store, "model.set", {"model": "opus"}, U)),
                ("command.list", lambda: reg.define("zzz.ping", lambda c: 1)),
                ("plugin.list", lambda: self.store.plugins.warn("p", "w"))]:
            with self.subTest(cmd=cmd):
                if cmd == "plugin.list":
                    self.store.plugins = plugins.Plugins(self.store, folder="/nonexistent")
                    self.store.plugins.loaded.append("p")
                    self.addCleanup(setattr, self.store, "plugins", None)
                sub = o.subscribe(U, cmd, {})
                try:
                    self.assertIsNotNone(sub.next(1))
                    change()
                    self.assertIsNotNone(sub.next(2), f"a watch on {cmd} never heard of the change")
                finally:
                    sub.close()

    def test_widget_list_hears_an_edited_widget_file(self):
        srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
        srv.index_mtime, srv.store = None, self.store
        srv.refresh_index()
        sub = self.store.objects.subscribe(U, "widget.list", {})
        try:
            self.assertIsNotNone(sub.next(1))
            d = os.path.join(core.config_dir(), "widgets")
            os.makedirs(d, exist_ok=True)
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
            with open(os.path.join(d, "zz.json"), "w") as f:
                json.dump({"name": "zz", "doc": "a test widget", "schema": {"type": "object", "properties": {}},
                           "example": {"type": "zz"}}, f)
            srv.refresh_index()   # (the daemon's loop, or a page load)
            m = sub.next(2)
            self.assertIsNotNone(m, "a watch on widget.list never heard of the new file")
            self.assertIn("zz", [w["name"] for w in m["result"]])
        finally:
            sub.close()


class TestRecomputeResolvesAgain(StoreCase):
    def test_a_shared_watch_never_shows_what_its_arguments_name_now(self):
        """Review (shell-p1): a caller-independent watch recomputes as grovy and resolved its arguments again (a
        path's realpath), so a symlink swapped in after it was watched showed its watchers what they were never
        authorized for (each was checked on the first call's resources). It reads conflict until they name the
        same again."""
        d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.mkdir(os.path.join(d, "other"))
        self.store.registry.define("test.where.get", lambda c: c.args["path"],
                                   {"type": "object", "properties": {"path": {"$ref": "grovy:path"}}},
                                   read=True, caller_independent=True, depends=["tw"])
        real = os.path.join(d, "flip")
        os.mkdir(real)
        sub = self.store.objects.subscribe(registry.Caller("session", "a"), "test.where.get", {"path": real})
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(5)["result"], real)
        os.rmdir(real)
        os.symlink(os.path.join(d, "other"), real)
        self.store.objects.invalidate("tw")
        m = sub.next(5)
        self.assertEqual(m["error"]["code"], "conflict")
        self.assertNotIn("result", m)
        os.unlink(real)
        os.mkdir(real)
        self.store.objects.invalidate("tw")
        self.assertEqual(sub.next(5)["result"], real)


class TestOwnFolders(StoreCase):
    def test_a_session_never_reads_grovys_state_or_settings(self):
        """Shell integration review: stream.new {path} (and share.new, anything taking a grovy:path) let a caller other
        than the user read $STATE/token (= becoming the user) or grovy's settings (grants.json, peers.json). Only the
        user may name grovy's own folders, whatever the grants say."""
        from grovylib import core
        state = core.state_dir()
        tok = os.path.join(state, "token-test")
        with open(tok, "w") as f:
            f.write("SECRET")
        self.addCleanup(os.unlink, tok)
        cfg = core.config_dir()
        os.makedirs(cfg, exist_ok=True)
        g = os.path.join(cfg, "grants.json")
        with open(g, "w") as f:   # a grants file that allows everything: it can't open grovy's own folders
            json.dump({"allow": ["*"]}, f)
        self.addCleanup(os.unlink, g)
        for who in (registry.Caller("session", "a"), registry.Caller("local", None)):
            for p in (tok, g):
                with self.assertRaises(registry.CmdError) as c:
                    self.store.registry.call(self.store, "stream.new", {"path": p}, who)
                self.assertEqual(c.exception.code, "denied", (who.principal, p))
        self.assertIn("stream", self.store.registry.call(self.store, "stream.new", {"path": tok},
                                                         registry.Caller.user()))

    def _moved_aside(self, path):
        """`path` out of the way for this test (restored after it): the test puts a symlink there."""
        saved = path + ".saved-by-test"
        if os.path.lexists(path):
            os.rename(path, saved)

        def undo():
            if os.path.islink(path):
                os.unlink(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)
            if os.path.lexists(saved):
                os.rename(saved, path)
        self.addCleanup(undo)

    def _refused(self, ref, path):
        d, why = self.store.registry.decide(self.store, registry.Caller("session", "a"), "stream.new", [(ref, path)])
        return d == "deny" and "grovy's own" in why

    def test_a_symlinked_settings_folder_cant_be_moved_or_held(self):
        """Review of protect.py: the roots were canonical paths compared as strings, so with ~/.config/grovy a symlink
        (dotfiles) the link itself was neither in nor holding a root: a session could rename or remove it (grants.json
        gone = the built-in defaults) or copy the folder above it. The configured paths and every symlink on the way
        to them count too, by name and by device and inode."""
        from grovylib import core, protect
        cfg = core.config_dir()
        self._moved_aside(cfg)
        real = tempfile.mkdtemp(dir=TMP)
        os.symlink(real, cfg)
        with open(os.path.join(real, "grants.json"), "w") as f:
            json.dump({"allow": ["*"]}, f)
        self.assertTrue(self._refused("grovy:entry", cfg))                     # the link: renamed, removed
        self.assertTrue(self._refused("grovy:entry", os.path.dirname(cfg)))    # the folder holding it
        self.assertTrue(self._refused("grovy:tree", os.path.dirname(cfg)))
        self.assertTrue(self._refused("grovy:tree", os.path.dirname(real)))    # holding the real one
        self.assertTrue(self._refused("grovy:path", os.path.join(real, "grants.json")))
        self.assertTrue(protect.protected(os.path.join(cfg, "grants.json")))   # what plugins ask
        other = tempfile.mkdtemp(dir=TMP)
        self.assertFalse(self._refused("grovy:entry", other))
        self.assertFalse(self._refused("grovy:tree", other))
        self.assertIsNone(protect.protected(other))
        # XDG_CONFIG_HOME itself a link (to a link): each link on the way is grovy's too
        base = os.environ["XDG_CONFIG_HOME"]
        os.unlink(cfg)
        self._moved_aside(base)
        deep = tempfile.mkdtemp(dir=TMP)
        os.mkdir(os.path.join(deep, "grovy"))
        hop = os.path.join(TMP, "hop-" + os.path.basename(deep))
        os.symlink(deep, hop)
        self.addCleanup(os.unlink, hop)
        os.symlink(hop, base)
        self.assertTrue(self._refused("grovy:entry", base))
        self.assertTrue(self._refused("grovy:entry", hop))
        self.assertTrue(self._refused("grovy:tree", deep))
        d, _ = self.store.registry.decide(self.store, registry.Caller.user(), "stream.new", [("grovy:entry", base)])
        self.assertEqual(d, "allow")   # you may


if __name__ == "__main__":
    unittest.main()
