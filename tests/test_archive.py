"""The archive plugin (plugins/archive.py) through the public interface: the registry, grants, jobs (cancel, restart),
and extraction attacks (traversal, links, devices, bombs) in tar and zip."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import core, grants, registry  # noqa: E402
import bz2  # noqa: E402
import stat  # noqa: E402
import gzip  # noqa: E402
import tarfile  # noqa: E402
import zipfile  # noqa: E402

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


def rd(p, mode="r"):
    with open(p, mode) as f:
        return f.read()


def tar_with(path, members, comp=""):
    """A tar made by hand: members are (TarInfo fields, data or None)."""
    with tarfile.open(path, "w:" + comp, format=tarfile.PAX_FORMAT) as tf:
        for fields, data in members:
            ti = tarfile.TarInfo(fields.pop("name"))
            for k, v in fields.items():
                setattr(ti, k, v)
            if data is not None:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            else:
                tf.addfile(ti)
    return path


class Gate:
    def __init__(self, skip=0):
        self.go, self.seen = threading.Event(), threading.Event()
        self.chunks, self.skip = 0, skip

    def __call__(self, ctx):
        self.chunks += 1
        if self.chunks <= self.skip:
            return
        self.seen.set()
        self.go.wait()


class ArchiveCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        drop_grants()
        self.addCleanup(drop_grants)
        self.host = load_builtins(self.store, self.dir)
        self.mod = sys.modules["grovy_plugin_archive"]
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.src = os.path.join(self.d, "src")
        os.makedirs(os.path.join(self.src, "sub", "deep"))
        with open(os.path.join(self.src, "a.txt"), "w") as f:
            f.write("alpha")
        os.chmod(os.path.join(self.src, "a.txt"), 0o640)
        with open(os.path.join(self.src, "sub", "run.sh"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(self.src, "sub", "run.sh"), 0o755)
        with open(os.path.join(self.src, "sub", "deep", "big.bin"), "wb") as f:
            f.write(os.urandom(3 * 1024 * 1024 + 5))
        os.symlink("a.txt", os.path.join(self.src, "ln"))
        self.out = os.path.join(self.d, "out")

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def settle(self, t, caller=L):
        p = self.call("promise.get", {"promise": t["result"]["$promise"], "wait": 20}, caller)
        self.assertNotEqual(p["state"], "pending")
        return p

    def job(self, t, caller=L):
        return self.call("archive.job.get", {"job": t["job"]}, caller)

    def log(self, t, caller=L):
        r = self.call("stream.get", {"stream": t["log"]["$stream"]}, caller)
        return [json.loads(x) for x in base64.b64decode(r["data"]).decode().splitlines()]

    def extract(self, path, to=None, caller=L, **kw):
        t = self.call("archive.open", dict({"path": path, "to": to or self.out}, **kw), caller)
        p = self.settle(t, caller)
        return t, p, self.job(t, caller)

    def tree(self, root):
        out = {}
        for dp, dns, fns in os.walk(root):
            for n in fns + [x for x in dns if os.path.islink(os.path.join(dp, x))]:
                p = os.path.join(dp, n)
                rel = os.path.relpath(p, root)
                out[rel] = ("link", os.readlink(p)) if os.path.islink(p) else rd(p, "rb")
        return out

    def parts_left(self):
        return [os.path.join(dp, n) for dp, dns, fns in os.walk(self.d) for n in dns + fns if n.endswith(".part")]

    def gate(self, skip=0):
        g = Gate(skip)
        self.addCleanup(g.go.set)
        p = mock.patch.object(self.mod, "pace", g)
        p.start()
        self.addCleanup(p.stop)
        return g


class TestRoundTrip(ArchiveCase):
    def test_every_format_makes_lists_and_extracts_the_same_tree(self):
        want = self.tree(self.src)
        for fmt in ("tar", "tar.gz", "tar.bz2", "tar.xz", "zip"):
            arc = os.path.join(self.d, "x." + fmt)
            t = self.call("archive.new", {"path": arc, "from": [self.src]})
            self.assertEqual(set(t), {"job", "state", "log", "result", "cancel", "watch"})
            self.assertEqual(self.settle(t)["state"], "resolved", fmt)
            got = self.job(t)
            self.assertEqual((got["state"], got["op"], got["format"]), ("done", "new", fmt))
            self.assertEqual(got["files"]["done"], 4)
            lst = self.call("archive.list", {"path": arc})
            self.assertEqual(lst["format"], fmt)   # (read from the bytes, not the name)
            names = {e["name"].rstrip("/"): e for e in lst["items"]}
            self.assertEqual(names["src/ln"]["type"], "link")
            self.assertEqual(names["src/ln"]["target"], "a.txt")
            self.assertTrue(all(e["refused"] is None for e in lst["items"]))
            out = os.path.join(self.d, "out-" + fmt)
            t, p, rec = self.extract(arc, out)
            self.assertEqual(p["state"], "resolved", (fmt, rec))
            self.assertEqual((rec["files"]["total"], rec["total"]), (4, rec["bytes"]))   # known at the end
            self.assertEqual(self.tree(os.path.join(out, "src")), want, fmt)
            self.assertEqual(os.stat(os.path.join(out, "src/sub/run.sh")).st_mode & 0o777, 0o755)
            self.assertEqual(os.stat(os.path.join(out, "src/a.txt")).st_mode & 0o777, 0o640)
            self.assertEqual(self.parts_left(), [])
            os.rename(arc, arc + ".renamed")   # the format is the file's, whatever its name
            self.assertEqual(self.call("archive.list", {"path": arc + ".renamed"})["format"], fmt)

    def test_one_file_gz_bz2_xz(self):
        for fmt in ("gz", "bz2", "xz"):
            arc = os.path.join(self.d, "a.txt." + fmt)
            self.settle(self.call("archive.new", {"path": arc, "from": [self.src + "/a.txt"]}))
            lst = self.call("archive.list", {"path": arc})
            self.assertEqual((lst["format"], [e["name"] for e in lst["items"]]), (fmt, ["a.txt"]))
            out = os.path.join(self.d, "o-" + fmt)
            self.assertEqual(self.extract(arc, out)[1]["state"], "resolved")
            self.assertEqual(rd(os.path.join(out, "a.txt")), "alpha")
        self.assertEqual(self.err("archive.new", {"path": self.d + "/s.gz", "from": [self.src]}).code, "invalid")

    def test_what_new_refuses_before_starting(self):
        e = self.err("archive.new", {"path": self.d + "/x.what", "from": [self.src]})
        self.assertEqual(e.code, "invalid")
        self.assertEqual(self.err("archive.new", {"path": self.src + "/in.tar", "from": [self.src]}).code, "invalid")
        self.assertEqual(self.err("archive.new", {"path": self.d + "/x.tar", "from": [self.d + "/nope"]}).code,
                         "not_found")
        open(self.d + "/there.zip", "w").close()
        self.assertEqual(self.err("archive.new", {"path": self.d + "/there.zip", "from": [self.src]}).code,
                         "conflict")
        t = self.call("archive.new", {"path": self.d + "/there.zip", "from": [self.src], "if_absent": False})
        self.assertEqual(self.settle(t)["state"], "resolved")
        self.assertTrue(zipfile.is_zipfile(self.d + "/there.zip"))
        # relative paths are the caller's
        t = self.call("archive.new", {"path": "rel.tar", "from": ["src/a.txt"]}, registry.Caller("local", cwd=self.d))
        self.settle(t)
        with tarfile.open(self.d + "/rel.tar") as tf:
            self.assertEqual(tf.getnames(), ["a.txt"])

    def test_extract_merges_into_a_folder_with_conflict_modes(self):
        arc = os.path.join(self.d, "x.tar.gz")
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        os.makedirs(self.out + "/src/sub")
        with open(self.out + "/src/a.txt", "w") as f:
            f.write("mine")
        with open(self.out + "/keep.txt", "w") as f:
            f.write("keep")
        t, p, rec = self.extract(arc)   # fail: checked first, nothing placed
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "conflict"))
        self.assertEqual(rec["conflicted"], [self.out + "/src/a.txt"])
        self.assertFalse(os.path.exists(self.out + "/src/ln"))
        self.assertEqual(self.parts_left(), [])
        t, p, rec = self.extract(arc, on_conflict="skip")
        self.assertEqual(p["state"], "resolved")
        self.assertEqual((rd(self.out + "/src/a.txt"), rd(self.out + "/keep.txt")), ("mine", "keep"))
        self.assertEqual(rd(self.out + "/src/sub/run.sh"), "#!/bin/sh\n")
        self.assertEqual((rec["files"]["skipped"], rec["conflicts"]), (1, 1))
        t, p, rec = self.extract(arc, on_conflict="replace")
        self.assertEqual(p["state"], "resolved")
        self.assertEqual(rd(self.out + "/src/a.txt"), "alpha")
        self.assertEqual(self.parts_left(), [])
        open(self.d + "/afile", "w").close()
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.d + "/afile"}).code, "conflict")
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.d + "/no/where"}).code, "not_found")

    def test_not_an_archive(self):
        with open(self.d + "/plain.txt", "w") as f:
            f.write("just text, not an archive " * 50)
        self.assertEqual(self.err("archive.list", {"path": self.d + "/plain.txt"}).code, "invalid")
        self.assertEqual(self.err("archive.open", {"path": self.d + "/plain.txt", "to": self.out}).code, "invalid")
        self.assertEqual(self.err("archive.open", {"path": self.src, "to": self.out}).code, "invalid")

    def test_list_pages(self):
        arc = tar_with(self.d + "/many.tar", [({"name": f"f{i:03}"}, b"x") for i in range(25)])
        a = self.call("archive.list", {"path": arc, "limit": 10})
        self.assertEqual(([e["name"] for e in a["items"]][:2], a["next"]), (["f000", "f001"], 10))
        b = self.call("archive.list", {"path": arc, "limit": 10, "after": 20})
        self.assertEqual(([e["name"] for e in b["items"]], b["next"]), ([f"f{i:03}" for i in range(20, 25)], None))
        w = self.call("archive.list", {"path": arc, "where": '_.name.ends_with("7")'})
        self.assertEqual([e["name"] for e in w["items"]], ["f007", "f017"])


class TestAttacks(ArchiveCase):
    """What an archive made by someone else can't do: write outside the folder, through a link, a device, a bomb."""

    def outside(self):
        o = os.path.join(self.d, "outside")
        os.makedirs(o, exist_ok=True)
        return o

    def assert_refused(self, rec, p, names):
        self.assertEqual(p["state"], "rejected")
        self.assertEqual(sorted(f["path"] for f in rec["failures"]), sorted(names))

    def test_tar_traversal_and_absolute_names(self):
        o = self.outside()
        arc = tar_with(self.d + "/evil.tar", [
            ({"name": "ok.txt"}, b"fine"),
            ({"name": "../outside/escaped"}, b"x"),
            ({"name": "a/../../outside/escaped2"}, b"x"),
            ({"name": o + "/abs"}, b"x"),
            ({"name": "./also-ok"}, b"y")])
        lst = self.call("archive.list", {"path": arc})["items"]
        self.assertEqual([e["refused"] is not None for e in lst], [False, True, True, True, False])
        t, p, rec = self.extract(arc)
        self.assert_refused(rec, p, ["../outside/escaped", "a/../../outside/escaped2", o + "/abs"])
        self.assertEqual(os.listdir(o), [])
        self.assertEqual(sorted(os.listdir(self.out)), ["also-ok", "ok.txt"])   # the rest is placed
        self.assertEqual({x["status"] for x in self.log(t)}, {"extracted", "failed"})

    def test_tar_symlink_tricks(self):
        o = self.outside()
        S_ = tarfile.SYMTYPE
        arc = tar_with(self.d + "/links.tar", [
            ({"name": "abs", "type": S_, "linkname": o}, None),             # a link to an absolute path
            ({"name": "up", "type": S_, "linkname": "../outside"}, None),   # a link leading out
            ({"name": "dot", "type": S_, "linkname": "."}, None),           # fine on its own...
            ({"name": "esc", "type": S_, "linkname": "dot/.."}, None),      # ...but through it, out
            ({"name": "abs/written", "type": tarfile.REGTYPE}, b"x"),       # where a refused link would be
            ({"name": "dir", "type": tarfile.DIRTYPE}, None),
            ({"name": "dir/in", "type": S_, "linkname": "../ok"}, None),    # inside: kept
            ({"name": "ok"}, b"ok")])
        t, p, rec = self.extract(arc)
        self.assertEqual(p["state"], "rejected")
        failed = {f["path"] for f in rec["failures"]}
        self.assertEqual(failed, {"abs", "up", "esc"})
        self.assertEqual(os.listdir(o), [])
        self.assertFalse(os.path.islink(self.out + "/abs"))   # a real folder of its own, inside
        self.assertEqual(rd(self.out + "/abs/written"), "x")
        self.assertEqual(os.readlink(self.out + "/dir/in"), "../ok")
        self.assertEqual(os.readlink(self.out + "/dot"), ".")
        self.assertFalse(os.path.lexists(self.out + "/esc"))

    def test_tar_link_then_file_through_it(self):
        """A link inside the tree, then an entry through it: never followed (even when the link is fine)."""
        o = self.outside()
        os.makedirs(self.out)
        arc = tar_with(self.d + "/through.tar", [
            ({"name": "d", "type": tarfile.SYMTYPE, "linkname": "sub"}, None),
            ({"name": "sub", "type": tarfile.DIRTYPE}, None),
            ({"name": "d/x"}, b"x")])
        t, p, rec = self.extract(arc)
        self.assertEqual([f["path"] for f in rec["failures"]], ["d/x"])
        self.assertEqual(os.listdir(self.out + "/sub"), [])
        # and a destination that already holds a link where a folder goes: never written through
        os.symlink(o, self.out + "/sub2")
        arc = tar_with(self.d + "/into.tar", [({"name": "sub2/x"}, b"x")])
        t, p, rec = self.extract(arc, on_conflict="replace")
        self.assertEqual(p["state"], "rejected")
        self.assertEqual(os.listdir(o), [])

    def test_tar_hardlinks(self):
        o = self.outside()
        with open(o + "/secret", "w") as f:
            f.write("SECRET")
        H = tarfile.LNKTYPE
        arc = tar_with(self.d + "/hard.tar", [
            ({"name": "f"}, b"data"),
            ({"name": "h1", "type": H, "linkname": "f"}, None),                  # to a file before it: copied
            ({"name": "h2", "type": H, "linkname": o + "/secret"}, None),        # absolute
            ({"name": "h3", "type": H, "linkname": "../outside/secret"}, None),  # outside
            ({"name": "h4", "type": H, "linkname": "later"}, None),              # not extracted before it
            ({"name": "later"}, b"l")])
        t, p, rec = self.extract(arc)
        self.assertEqual({f["path"] for f in rec["failures"]}, {"h2", "h3", "h4"})
        self.assertEqual(rd(self.out + "/h1"), "data")
        self.assertNotEqual(os.stat(self.out + "/h1").st_ino, os.stat(self.out + "/f").st_ino)
        self.assertEqual(rd(o + "/secret"), "SECRET")

    def test_devices_fifos_and_modes(self):
        arc = tar_with(self.d + "/dev.tar", [
            ({"name": "null", "type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}, None),
            ({"name": "blk", "type": tarfile.BLKTYPE, "devmajor": 8, "devminor": 0}, None),
            ({"name": "fifo", "type": tarfile.FIFOTYPE}, None),
            ({"name": "suid", "mode": 0o6777}, b"#!/bin/sh\n"),
            ({"name": "noexec", "mode": 0o066}, b"x")])
        t, p, rec = self.extract(arc)
        self.assertEqual({f["path"] for f in rec["failures"]}, {"null", "blk", "fifo"})
        self.assertEqual(sorted(os.listdir(self.out)), ["noexec", "suid"])
        self.assertEqual(os.stat(self.out + "/suid").st_mode & 0o7777, 0o755)   # no setuid/setgid/sticky, no g/o w
        self.assertEqual(os.stat(self.out + "/noexec").st_mode & 0o7777, 0o644)

    def test_zip_traversal_and_symlinks(self):
        o = self.outside()
        arc = self.d + "/evil.zip"
        with zipfile.ZipFile(arc, "w") as zf:
            zf.writestr("ok.txt", "fine")
            zf.writestr("../outside/zz", "x")
            zf.writestr("/abs/zz", "x")
            zf.writestr("a/../../outside/zz2", "x")
            zi = zipfile.ZipInfo("lnk")
            zi.create_system, zi.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, o)                                   # a symlink entry to an absolute path
            zi = zipfile.ZipInfo("lnk2")
            zi.create_system, zi.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "ok.txt")                            # one inside: a link
            zi = zipfile.ZipInfo("dev")
            zi.create_system, zi.external_attr = 3, (stat.S_IFCHR | 0o666) << 16
            zf.writestr(zi, "")
        lst = self.call("archive.list", {"path": arc})["items"]
        self.assertEqual([e["name"] for e in lst if e["refused"]], ["../outside/zz", "/abs/zz",
                                                                   "a/../../outside/zz2", "lnk", "dev"])
        t, p, rec = self.extract(arc)
        self.assertEqual(p["state"], "rejected")
        self.assertEqual(os.listdir(o), [])
        self.assertEqual(os.readlink(self.out + "/lnk2"), "ok.txt")
        self.assertEqual(sorted(os.listdir(self.out)), ["lnk2", "ok.txt"])

    def test_bombs(self):
        # bytes: a small gzip of many zeros
        arc = self.d + "/zeros.tar.gz"
        with tarfile.open(arc, "w:gz") as tf:
            ti = tarfile.TarInfo("zeros")
            ti.size = 50 << 20
            tf.addfile(ti, io.BytesIO(b"\0" * ti.size))
        self.assertLess(os.path.getsize(arc), 1 << 20)
        t, p, rec = self.extract(arc, max_bytes=10 << 20)
        self.assertEqual(p["state"], "rejected")
        self.assertIn("max_bytes", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))   # nothing placed
        self.assertEqual(self.parts_left(), [])
        # the same as a zip
        z = self.d + "/zeros.zip"
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros", b"\0" * (50 << 20))
        t, p, rec = self.extract(z, max_bytes=10 << 20)
        self.assertIn("max_bytes", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        # entries
        arc = tar_with(self.d + "/count.tar", [({"name": f"e{i}"}, b"") for i in range(30)])
        t, p, rec = self.extract(arc, max_entries=20)
        self.assertIn("max_entries", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        z = self.d + "/count.zip"
        with zipfile.ZipFile(z, "w") as zf:
            for i in range(30):
                zf.writestr(f"e{i}", "")
        t, p, rec = self.extract(z, max_entries=20)
        self.assertIn("max_entries", p["error"]["message"])
        # a pax header bigger than HEADER_MAX: refused before it is read into memory
        arc = self.d + "/pax.tar"
        with tarfile.open(arc, "w", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo("p")
            ti.pax_headers = {"comment": "x" * (3 << 20)}
            tf.addfile(ti, io.BytesIO(b""))
        with mock.patch.object(self.mod, "HEADER_MAX", 1 << 20):
            t, p, rec = self.extract(arc)
            self.assertIn("header", p["error"]["message"])
            self.assertEqual(self.err("archive.list", {"path": arc}).code, "failed")
        # the disk nearly full
        arc = tar_with(self.d + "/small.tar", [({"name": "s"}, b"x")])
        with mock.patch.object(self.mod, "MIN_FREE", 1 << 62):
            t, p, rec = self.extract(arc)
            self.assertIn("nearly full", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))

    def test_a_damaged_archive_places_nothing(self):
        arc = self.d + "/x.tar.gz"
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        data = rd(arc, "rb")
        with open(self.d + "/cut.tar.gz", "wb") as f:
            f.write(data[:len(data) // 2])
        t, p, rec = self.extract(self.d + "/cut.tar.gz")
        self.assertEqual(p["state"], "rejected")
        self.assertIn("damaged", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.parts_left(), [])


class TestJobs(ArchiveCase):
    def test_cancel_mid_extraction_places_nothing_and_removes_the_staging_folder(self):
        arc = self.d + "/x.tar"
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        g = self.gate()
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.call("archive.open", {"path": arc, "to": self.out})
            self.assertTrue(g.seen.wait(10))
            self.assertTrue(self.parts_left())
            self.call("archive.job.cancel", t["cancel"]["args"])
            g.go.set()
            p = self.settle(t)
        self.assertEqual((p["state"], self.job(t)["state"]), ("rejected", "cancelled"))
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.parts_left(), [])

    def test_cancel_mid_creation_leaves_no_partial_archive(self):
        g = self.gate()
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.call("archive.new", {"path": self.d + "/c.tar.gz", "from": [self.src]})
            self.assertTrue(g.seen.wait(10))
            self.assertTrue(self.parts_left())
            self.call("archive.job.cancel", {"job": t["job"]})
            g.go.set()
            self.settle(t)
        self.assertEqual(self.job(t)["state"], "cancelled")
        self.assertFalse(os.path.exists(self.d + "/c.tar.gz"))
        self.assertEqual(self.parts_left(), [])

    def restart(self):
        self.host.unload("archive")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st.reconcile()
        load_builtins(st, self.dir)
        self.store = st

    def test_restart_mid_extraction_is_interrupted_and_the_staging_folder_goes(self):
        arc = self.d + "/x.tar"
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        os.makedirs(self.out)   # (merging: the staging folder is inside it)
        g = self.gate(skip=1)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.call("archive.open", {"path": arc, "to": self.out})
            self.assertTrue(g.seen.wait(10))
            staged = until(self.parts_left)
        self.assertTrue(any(os.path.isdir(x) for x in staged))
        self.restart()   # (its thread is left waiting: as if grovyd were gone)
        rec = self.job(t)
        self.assertEqual(rec["state"], "interrupted")
        self.assertIn("$unknown", rec["bytes"])
        self.assertEqual(self.parts_left(), [])
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(self.call("promise.get", {"promise": t["result"]["$promise"]})["state"], "rejected")

    def test_restart_mid_creation(self):
        g = self.gate(skip=1)
        with mock.patch.object(self.mod, "CHUNK", 64 * 1024):
            t = self.call("archive.new", {"path": self.d + "/r.zip", "from": [self.src]})
            self.assertTrue(g.seen.wait(10))
            until(self.parts_left)
        self.restart()
        self.assertEqual(self.job(t)["state"], "interrupted")
        self.assertEqual(self.parts_left(), [])
        self.assertFalse(os.path.exists(self.d + "/r.zip"))

    def test_only_the_owner_and_you_see_a_job(self):
        t = self.call("archive.new", {"path": self.d + "/o.tar", "from": [self.src]}, S("a"))
        self.settle(t, S("a"))
        self.assertEqual(self.job(t, S("a"))["state"], "done")
        self.assertEqual(self.err("archive.job.get", {"job": t["job"]}, S("b")).code, "not_found")
        self.assertEqual(self.call("archive.job.list", {}, S("b")), [])
        self.assertEqual(len(self.call("archive.job.list", {}, U)), 1)
        self.call("archive.job.remove", {"job": t["job"]}, S("a"))
        self.assertEqual(self.call("archive.job.list", {}, U), [])


class TestGrants(ArchiveCase):
    def test_grants_deny_the_destination_and_what_is_inside_it(self):
        arc = self.d + "/x.tar"
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        write_grants({"deny": [f"archive.open({self.out})"]})
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.out}).code, "denied")
        write_grants({"deny": [f"archive.open({self.out}/secret/**)"]})   # something below it
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.out}, S("a")).code, "denied")
        write_grants({"deny": [f"archive.open({arc})"]})                  # the archive itself
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.out}).code, "denied")
        write_grants({"deny": [f"archive.new({self.src}/sub/**)"]})       # a source's inside
        self.assertEqual(self.err("archive.new", {"path": self.d + "/y.tar", "from": [self.src]}).code, "denied")
        write_grants({"deny": [f"archive.list({arc})"]})
        self.assertEqual(self.err("archive.list", {"path": arc}).code, "denied")
        write_grants({"ask": ["archive.open"]})   # it makes handles: an ask can't cover it
        self.assertEqual(self.err("archive.open", {"path": arc, "to": self.out}).code, "denied")
        self.assertEqual(self.extract(arc, caller=U)[1]["state"], "resolved")   # never you

    def test_grovys_own_folders(self):
        cfg = os.path.realpath(core.config_dir())
        os.makedirs(cfg, exist_ok=True)
        arc = self.d + "/x.tar"
        self.settle(self.call("archive.new", {"path": arc, "from": [self.src]}))
        for caller in (L, S("a")):
            for name, args in (("archive.open", {"path": arc, "to": cfg + "/plugins-x"}),
                               ("archive.open", {"path": arc, "to": os.path.dirname(cfg)}),
                               ("archive.new", {"path": self.d + "/c.tar", "from": [cfg]}),
                               ("archive.new", {"path": cfg + "/c.tar", "from": [self.src]})):
                e = self.err(name, args, caller)
                self.assertEqual(e.code, "denied", (caller.principal, args))
        self.assertFalse(os.path.exists(cfg + "/plugins-x"))


def zip_cd_only(path, n, says):
    """A zip whose central directory holds n records (one local header, shared) while its end record says `says`."""
    name = b"a"
    with open(path, "wb") as out:
        out.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0, 0, 0, 0, 0, 0, 0, len(name), 0) + name)
        at = out.tell()
        cd = bytearray()
        for i in range(n):
            nm = b"%x" % i
            cd += struct.pack("<4s6H3L5H2L", b"PK\x01\x02", 20, 20, 0, 0, 0, 0, 0, 0, 0, len(nm), 0, 0, 0, 0, 0,
                              0) + nm
        out.write(cd)
        out.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, says, says, len(cd), at, 0))
    return path


class TestReview2(ArchiveCase):
    """Round-2 review findings (docs/DESIGN.md, "Archives")."""

    def deep_bomb(self, n=3, depth=100):
        arc = self.d + "/b.tar.gz"
        with tarfile.open(arc, "w:gz", format=tarfile.GNU_FORMAT) as tf:
            for i in range(n):
                tf.addfile(tarfile.TarInfo(f"u{i}/" + "/".join(["a"] * depth) + "/f"))
        return arc

    def test_folders_a_deep_name_needs_count_as_entries_and_bytes(self):
        arc = self.deep_bomb()   # 3 entries, 303 folders, no bytes
        t, p, rec = self.extract(arc, max_entries=50)
        self.assertEqual(p["state"], "rejected")
        self.assertIn("max_entries", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.parts_left(), [])
        t, p, rec = self.extract(arc, max_bytes=100 * 4096)
        self.assertIn("max_bytes", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        # the disk (its inodes) is checked every so many things made, not only every 64 MB written
        real, calls = os.fstatvfs, []

        def low(fd):
            v = real(fd)
            calls.append(fd)
            if len(calls) == 1:
                return v
            return os.statvfs_result((v.f_bsize, v.f_frsize, v.f_blocks, v.f_bfree, v.f_bavail, 10 ** 9, 5, 5,
                                      v.f_flag, v.f_namemax))
        with mock.patch.object(os, "fstatvfs", low), mock.patch.object(self.mod, "FREE_NODES", 50, create=True):
            t, p, rec = self.extract(arc)
        self.assertIn("inodes", p["error"]["message"])
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.parts_left(), [])
        t, p, rec = self.extract(arc)   # (within the caps: all there)
        self.assertEqual(p["state"], "resolved")
        self.assertTrue(os.path.isfile(self.out + "/u2/" + "/".join(["a"] * 100) + "/f"))

    def test_a_zip_central_directory_is_counted_before_zipfile_reads_it(self):
        z = zip_cd_only(self.d + "/lie.zip", 5000, 1)   # its end record says 1 entry
        import zipfile as zf_mod
        real, parsed = zf_mod.ZipFile._RealGetContents, []

        def spy(this):
            parsed.append(1)
            return real(this)
        with mock.patch.object(zf_mod.ZipFile, "_RealGetContents", spy):
            t, p, rec = self.extract(z, max_entries=100)
            self.assertIn("max_entries", p["error"]["message"])
            self.assertEqual(parsed, [])   # refused before a ZipInfo was made
            with mock.patch.object(self.mod, "LIST_ZIP", 100, create=True):
                e = self.err("archive.list", {"path": z, "limit": 2}, S("a"))
            self.assertEqual(e.code, "failed")
            self.assertIn("entries", e.message)
            self.assertEqual(parsed, [])
        self.assertEqual(len(self.call("archive.list", {"path": z, "limit": 2}, S("a"))["items"]), 2)

    def test_merging_closes_each_folder_when_its_merge_ends(self):
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("no /proc")
        arc = tar_with(self.d + "/many.tar", [({"name": f"d{i:04}", "type": tarfile.DIRTYPE}, None)
                                              for i in range(300)] + [({"name": "d0000/f"}, b"x")])
        self.assertEqual(self.extract(arc)[1]["state"], "resolved")
        seen, real = [], self.mod.Extract.merge

        def spy(this, *a):
            seen.append(len(os.listdir("/proc/self/fd")))
            return real(this, *a)
        with mock.patch.object(self.mod.Extract, "merge", spy):
            t, p, rec = self.extract(arc, on_conflict="skip")
        self.assertEqual(p["state"], "resolved")
        self.assertGreater(len(seen), 300)
        self.assertLess(max(seen) - min(seen), 50)

    def test_placing_is_never_cancelled_and_a_late_conflict_is_left_alone(self):
        arc = tar_with(self.d + "/m.tar", [({"name": f"f{i}"}, b"x") for i in range(5)])
        os.makedirs(self.out)
        real, box = self.mod.rename_noreplace, {}

        def cancel_once(*a):
            real(*a)
            if not box.get("done"):
                box["done"] = True
                self.call("archive.job.cancel", {"job": box["t"]["job"]})
        with mock.patch.object(self.mod, "rename_noreplace", cancel_once):
            g = self.gate()
            box["t"] = t = self.call("archive.open", {"path": arc, "to": self.out})
            g.go.set()
            p = self.settle(t)
        self.assertEqual((p["state"], self.job(t)["state"]), ("resolved", "done"))
        self.assertEqual(sorted(os.listdir(self.out)), [f"f{i}" for i in range(5)])
        # on_conflict fail: something that appears between the check and its placing is left; the rest placed
        out2 = self.d + "/out2"
        os.makedirs(out2)

        def intrude(*a):
            if not box.get("in"):
                box["in"] = True
                with open(out2 + "/f3", "w") as f:
                    f.write("theirs")
            real(*a)
        with mock.patch.object(self.mod, "rename_noreplace", intrude):
            t, p, rec = self.extract(arc, out2)
        self.assertEqual(p["error"]["code"], "conflict")
        self.assertEqual(rec["conflicted"], [out2 + "/f3"])
        self.assertEqual(sorted(os.listdir(out2)), [f"f{i}" for i in range(5)])
        self.assertEqual(rd(out2 + "/f3"), "theirs")
        self.assertEqual(self.parts_left(), [])

    def test_the_conflict_check_doesnt_look_into_grovys_own_folders(self):
        own = self.d + "/to/m"   # (stands for a bind mount of grovy's settings)
        os.makedirs(own + "/plugins")
        with open(own + "/plugins/secret_name.py", "w") as f:
            f.write("x")
        st = os.stat(own)
        arc = tar_with(self.d + "/w.tar", [({"name": "m/plugins/secret_name.py"}, b""),
                                           ({"name": "m/plugins/guess.py"}, b""), ({"name": "n"}, b"ok")])
        with mock.patch.object(plugins.Api, "own_folders", lambda api: {(st.st_dev, st.st_ino)}):
            t, p, rec = self.extract(arc, self.d + "/to", caller=S("a"))
        self.assertNotEqual(p["error"]["code"], "conflict")
        self.assertEqual(rec["conflicted"], [])
        self.assertEqual([x["path"] for x in rec["failures"]], ["m"])
        self.assertEqual(sorted(os.listdir(own + "/plugins")), ["secret_name.py"])
        self.assertEqual(rd(self.d + "/to/n"), "ok")

    def test_a_tar_member_of_an_unknown_kind_with_data_is_one_refused_entry(self):
        arc = tar_with(self.d + "/u.tar", [({"name": "weird", "type": b"Z"}, os.urandom(2 << 20)),
                                           ({"name": "ok"}, b"fine")])
        items = self.call("archive.list", {"path": arc})["items"]
        self.assertEqual([(x["name"], x["type"], x["refused"] is not None) for x in items],
                         [("weird", "other", True), ("ok", "file", False)])
        t, p, rec = self.extract(arc)
        self.assertEqual(p["error"]["code"], "failed")
        self.assertEqual([x["path"] for x in rec["failures"]], ["weird"])
        self.assertEqual(rd(self.out + "/ok"), "fine")


class TestLinkChains(ArchiveCase):
    def chain(self, n):
        ms = [({"name": "l0", "type": tarfile.SYMTYPE, "linkname": "f"}, None)]
        ms += [({"name": f"l{i}", "type": tarfile.SYMTYPE, "linkname": f"l{i - 1}"}, None) for i in range(1, n)]
        return tar_with(os.path.join(self.d, f"c{n}.tar"), ms)

    def test_a_chain_of_links_is_followed_40_deep_at_most(self):
        t, p, rec = self.extract(self.chain(60), caller=S("a"))
        self.assertEqual(p["error"]["code"], "failed")
        kept = set(os.listdir(self.out))
        self.assertTrue({f"l{i}" for i in range(40)} <= kept, kept)   # (l39: 40 links, as the kernel allows)
        self.assertNotIn("l40", kept)
        self.assertIn("more than 40 links", json.dumps(rec["failures"]))

    def test_a_long_chain_costs_linear_time(self):
        # realpath has no hop limit: 4000 links cost ~8M lookups (50 s); bounded, ~160k (well under 1 s)
        arc = self.chain(4000)
        t0 = time.monotonic()
        t = self.call("archive.open", {"path": arc, "to": self.out}, S("a"))
        p = self.call("promise.get", {"promise": t["result"]["$promise"], "wait": 120}, S("a"))
        self.assertNotEqual(p["state"], "pending")
        self.assertLess(time.monotonic() - t0, 20)


class TestVariadicCli(unittest.TestCase):
    def test_the_last_positional_list_takes_the_rest_of_the_words(self):
        from grovylib import cmdcli
        desc = {"name": "archive.new", "positional": ["path", "from"], "args": {"type": "object", "properties": {
            "path": {"$ref": "grovy:path"}, "from": {"type": "array", "items": {"$ref": "grovy:path"}},
            "format": {"type": "string"}}}}
        self.assertEqual(cmdcli.parse_args(desc, ["o.tgz", "a", "b c", "--format", "zip"])[0],
                         {"path": "o.tgz", "from": ["a", "b c"], "format": "zip"})
        self.assertEqual(cmdcli.parse_args(desc, ["o.tgz", "--from", '["x", "y"]'])[0],
                         {"path": "o.tgz", "from": ["x", "y"]})
        self.assertEqual(cmdcli.parse_args(desc, ["o.tgz", "--from", "x"])[0], {"path": "o.tgz", "from": ["x"]})
        self.assertEqual(cmdcli.parse_args(desc, ["o.tgz", '["x", "y"]'])[0], {"path": "o.tgz", "from": ["x", "y"]})


if __name__ == "__main__":
    unittest.main()
