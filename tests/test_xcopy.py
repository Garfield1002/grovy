"""Copying between machines, composed by the caller (grovylib/xcopy.py, the REPL's `copy`), through the public
interface: a hub and its peer (tests/test_peers.py's), the hub's socket as `local`, the files and transfer plugins
on both. Hub and peer run in this one process on one file system: "pc:" paths are folders under TMP too."""
import io
import os
import tempfile
import unittest
from unittest import mock

import _base as base   # noqa: F401  (bootstrap first)
from _base import TMP, slow

from grovylib import cmdclient, plugins, repl, xcopy  # noqa: E402


def load_builtins(st):
    with mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"GROVY_STATE_DIR": st.dir}):
        st.plugins = plugins.Plugins(st, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()


def read(p):
    with open(p, "rb") as f:
        return f.read()


def write(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


def leftovers(folder):
    """Temporary files files.new or a transfer could leave."""
    out = []
    for root, _, names in os.walk(folder):
        out += [os.path.join(root, n) for n in names if n.startswith(".grovy-") or n.endswith(".part")]
    return out


@slow
class TestCopyAcrossMachines(unittest.TestCase):
    def setUp(self):
        import test_peers
        test_peers.drop_grants()
        self.addCleanup(test_peers.drop_grants)
        self.grants = test_peers.write_grants
        self.case = test_peers.TestCliThroughHub("test_attach_and_logs_refused_inside_a_session")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.addCleanup(self.case.tearDown)
        load_builtins(self.case.peer)
        load_builtins(self.case.hub)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.big = os.urandom(3 * xcopy.CHUNK + 123)
        write(self.d + "/src/a.txt", b"alpha")
        write(self.d + "/src/sub/b.bin", self.big)
        write(self.d + "/src/sub/deep/c.txt", b"gamma")
        os.symlink("a.txt", self.d + "/src/ln")

    def copy(self, src, dst, **kw):
        return xcopy.copy(src, dst, **kw)

    def err(self, src, dst, **kw):
        with self.assertRaises(cmdclient.CommandError) as c:
            self.copy(src, dst, **kw)
        return c.exception

    def test_a_file_local_to_pc_and_pc_to_local(self):
        r = self.copy(self.d + "/src/sub/b.bin", f"pc:{self.d}/up.bin")
        self.assertEqual((r["state"], r["files"]["done"], r["bytes"]), ("done", 1, len(self.big)))
        self.assertEqual(read(self.d + "/up.bin"), self.big)
        r = self.copy(f"pc:{self.d}/src/a.txt", self.d + "/down.txt")
        self.assertEqual(read(self.d + "/down.txt"), b"alpha")
        self.assertEqual(r["to"], self.d + "/down.txt")
        self.assertEqual(leftovers(self.d), [])
        # nothing it made stays: its streams are removed on both machines
        self.assertEqual(self.case.hub.objects.streams, {})
        self.assertEqual(self.case.peer.objects.streams, {})

    def test_pc_to_pc2_is_relayed_through_here(self):
        from grovylib import peers
        peers.write_config({"pc": {"socket": self.case.sock, "token": "peer-token-0123456789", "tls": False},
                            "pc2": {"socket": self.case.sock, "token": "peer-token-0123456789", "tls": False}},
                           self.case.conf)
        self.case.hub.peers.reload()
        import test_peers
        self.assertTrue(test_peers.wait_for(lambda: self.case.hub.peers.get("pc2").status()["state"] == "online"))
        r = self.copy(f"pc:{self.d}/src/a.txt", f"pc2:{self.d}/twice.txt")
        self.assertEqual((r["state"], read(self.d + "/twice.txt")), ("done", b"alpha"))

    def test_a_tree_and_what_is_not_copied(self):
        seen = []
        e = self.err(self.d + "/src", f"pc:{self.d}/tree", on_progress=lambda r: seen.append(r["bytes"]))
        self.assertEqual(e.code, "failed")   # the link: said, not hidden
        rep = e.data
        self.assertEqual((rep["files"]["done"], rep["files"]["failed"], rep["files"]["total"]), (3, 1, 4))
        self.assertEqual(rep["failures"][0]["path"], "ln")
        self.assertEqual(read(self.d + "/tree/sub/b.bin"), self.big)
        self.assertEqual(read(self.d + "/tree/sub/deep/c.txt"), b"gamma")
        self.assertFalse(os.path.lexists(self.d + "/tree/ln"))
        self.assertEqual(rep["bytes"], len(self.big) + 10)
        self.assertGreater(len(seen), 4)   # progress, chunk by chunk
        os.unlink(self.d + "/src/ln")
        r = self.copy(f"pc:{self.d}/src", self.d + "/back")   # and back: a folder there is merged into
        self.assertEqual((r["state"], read(self.d + "/back/sub/b.bin")), ("done", self.big))

    def test_conflicts_fail_first_skip_or_replace(self):
        os.unlink(self.d + "/src/ln")
        write(self.d + "/dst/sub/b.bin", b"old")
        e = self.err(self.d + "/src", f"pc:{self.d}/dst")
        self.assertEqual(e.code, "conflict")
        self.assertEqual(e.data["conflicted"], [f"pc:{self.d}/dst/sub/b.bin"])
        self.assertEqual(sorted(os.listdir(self.d + "/dst")), ["sub"])   # nothing written
        self.assertEqual(os.listdir(self.d + "/dst/sub"), ["b.bin"])
        r = self.copy(self.d + "/src", f"pc:{self.d}/dst", on_conflict="skip")
        self.assertEqual((r["files"]["done"], r["files"]["skipped"]), (2, 1))
        self.assertEqual(read(self.d + "/dst/sub/b.bin"), b"old")
        r = self.copy(self.d + "/src", f"pc:{self.d}/dst", on_conflict="replace")
        self.assertEqual(r["files"]["done"], 3)
        self.assertEqual(read(self.d + "/dst/sub/b.bin"), self.big)
        # a file given where the copy of a folder goes (and the other way): refused, as transfer.new does
        self.assertEqual(self.err(self.d + "/src/a.txt", f"pc:{self.d}/dst").code, "conflict")
        self.assertEqual(self.err(self.d + "/src", f"pc:{self.d}/src/a.txt").code, "conflict")
        self.assertEqual(self.err(self.d + "/src", f"pc:{self.d}/no/such").code, "not_found")
        self.assertEqual(leftovers(self.d), [])

    def test_a_denied_read_on_the_source(self):
        self.grants({"deny": ["stream.new(pc)"]})   # the hub's grants: reading on pc
        e = self.err(f"pc:{self.d}/src/a.txt", self.d + "/x")
        self.assertEqual(e.code, "denied")
        self.assertFalse(os.path.exists(self.d + "/x"))

    def test_a_denied_write_on_the_destination(self):
        self.grants({"deny": ["files.new(pc)"]})
        e = self.err(self.d + "/src/a.txt", f"pc:{self.d}/x")
        self.assertEqual(e.code, "denied")
        self.assertFalse(os.path.exists(self.d + "/x"))
        self.assertEqual(self.case.peer.objects.streams, {})   # its stream there removed

    def test_interrupted_mid_file_leaves_no_partial_file(self):
        def stop(r):
            if r["bytes"] >= 2 * xcopy.CHUNK:
                raise KeyboardInterrupt
        c = xcopy.Copy(self.d + "/src/sub/b.bin", f"pc:{self.d}/half.bin", on_progress=stop)
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        self.assertEqual((c.report["state"], c.report["bytes"]), ("stopped", 0))
        self.assertFalse(os.path.exists(self.d + "/half.bin"))
        self.assertEqual(leftovers(self.d), [])
        self.assertEqual(self.case.peer.objects.streams, {})

    def test_interrupted_mid_tree_keeps_what_was_placed(self):
        os.unlink(self.d + "/src/ln")

        def stop(r):
            if r["files"]["done"] == 1 and r["bytes"] > 5:
                raise KeyboardInterrupt
        c = xcopy.Copy(f"pc:{self.d}/src", self.d + "/part", on_progress=stop)
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        self.assertEqual(read(self.d + "/part/a.txt"), b"alpha")   # placed before: stays (as a cancelled transfer)
        self.assertFalse(os.path.exists(self.d + "/part/sub/b.bin"))
        self.assertEqual(leftovers(self.d), [])

    def _interrupt_on(self, pred):
        """xcopy's calls, with Ctrl-C arriving (in the main thread, as a terminal sends it) while the first call
        `pred` picks is in flight, just before its answer."""
        import _thread
        import time
        real, hit = xcopy._call, []

        def call(name, args, machine, timeout=30.0):
            if not hit and pred(name, args):
                hit.append(name)
                _thread.interrupt_main()
                time.sleep(0.3)
            return real(name, args, machine, timeout)
        return mock.patch.object(xcopy, "_call", call)

    def test_ctrl_c_while_a_stream_is_made_leaves_no_stream(self):
        """Review: a Ctrl-C after the source's stream.new answered but before the try (or during the destination's
        stream.new, where only CommandError was caught) left the source stream until its TTL (500 at most)."""
        for pred in (lambda n, a: n == "stream.new" and a.get("open"), lambda n, a: n == "stream.new" and "path" in a):
            c = xcopy.Copy(f"pc:{self.d}/src/a.txt", self.d + "/x.txt")
            with self._interrupt_on(pred), self.assertRaises(KeyboardInterrupt):
                c.run()
            self.assertEqual(c.report["state"], "stopped")
            self.assertEqual(self.case.peer.objects.streams, {})
            self.assertEqual(self.case.hub.objects.streams, {})
            self.assertFalse(os.path.exists(self.d + "/x.txt"))

    def test_ctrl_c_while_a_transfer_starts_names_it(self):
        """Review: the same machine's copy stopped while transfer.new was being answered said "the file being
        written was not placed" while the transfer went on: the report now always names it."""
        os.unlink(self.d + "/src/ln")
        c = xcopy.Copy(f"pc:{self.d}/src", f"pc:{self.d}/job2")
        with self._interrupt_on(lambda n, a: n == "transfer.new"), self.assertRaises(KeyboardInterrupt):
            c.run()
        self.assertTrue(c.report.get("transfer"))
        self.assertEqual(c.report["state"], "running")   # (it goes on: its own state, not "stopped")

    def test_a_lost_socket_ends_the_report_failed(self):
        """Review: an OSError (the socket lost) left report.state "running"."""
        real = xcopy._call

        def call(name, args, machine, timeout=30.0):
            if name == "stream.get":
                raise ConnectionResetError(104, "Connection reset by peer")
            return real(name, args, machine, timeout)
        c = xcopy.Copy(f"pc:{self.d}/src/a.txt", self.d + "/y.txt")
        with mock.patch.object(xcopy, "_call", call), self.assertRaises(cmdclient.CommandError) as e:
            c.run()
        self.assertEqual((e.exception.code, c.report["state"]), ("failed", "failed"))
        self.assertEqual(self.case.peer.objects.streams, {})

    def test_a_name_that_isnt_utf8_fails_alone_and_says_why(self):
        os.unlink(self.d + "/src/ln")
        os.makedirs(os.path.join(os.fsencode(self.d), b"src", b"d\xff"))
        write(os.path.join(self.d, "src", "d\udcff", "in.txt"), b"x")
        e = self.err(self.d + "/src", f"pc:{self.d}/odd")
        r = e.data
        self.assertEqual((r["state"], r["files"]["failed"]), ("failed", 1))
        self.assertIn("isn't UTF-8", r["failures"][0]["error"])
        self.assertEqual(read(self.d + "/odd/a.txt"), b"alpha")

    def test_the_same_machine_is_a_transfer(self):
        os.unlink(self.d + "/src/ln")
        r = self.copy(f"pc:{self.d}/src", f"pc:{self.d}/job")
        self.assertEqual((r["state"], r["machine"]), ("done", "pc"))
        self.assertTrue(r["transfer"])
        self.assertEqual(read(self.d + "/job/sub/b.bin"), self.big)
        r = self.copy(self.d + "/src/a.txt", self.d + "/here.txt")
        self.assertEqual((r["state"], read(self.d + "/here.txt")), ("done", b"alpha"))
        self.assertEqual(self.err(self.d + "/src/a.txt", self.d + "/here.txt").code, "conflict")

    def test_the_repl_line(self):
        os.unlink(self.d + "/src/ln")
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        r.line(f"copy {self.d}/src pc:{self.d}/r")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(read(self.d + "/r/sub/deep/c.txt"), b"gamma")
        self.assertEqual(r.results[-1]["files"]["done"], 3)
        r.line(f"copy {self.d}/src pc:{self.d}/r")
        self.assertIn("conflict", err.getvalue())
        self.assertEqual(r.failed, 5)
        r.line(f"copy --on-conflict skip pc:{self.d}/src {self.d}/r")
        self.assertEqual(r.results[-1]["files"]["skipped"], 3)
        r.line("copy onlyone")
        self.assertIn("copy [--on-conflict", err.getvalue())


if __name__ == "__main__":
    unittest.main()
