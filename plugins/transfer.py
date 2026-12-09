"""grovy's built-in transfer plugin: copy files and folders on the machine it runs on, as jobs you can leave and come
back to (docs/DESIGN.md, "Transfers"). Through the plugin Api only, like any plugin; another machine's are its own
grovyd's (`--machine pc`: both paths there, forwarded by the hub like any command, its handles proxied).

Commands:
    transfer.new {from, to, on_conflict: fail|skip|replace}   start copying `from` (a file, or a folder and all inside
        it) to `to` (the copy's own path: a folder that exists is merged into). Answers at once: {transfer, state (a
        watch of the record), log (a stream of JSON lines, one per entry), result (a promise), cancel (a Callable)}.
    transfer.get {transfer}      the record (watchable): state queued | running | done | failed | cancelled |
        interrupted, bytes, total (Known: unknown until counted), files {done, failed, skipped, total}, conflicts
    transfer.list {where?, sort_by?}   yours (all of them, for you)
    transfer.cancel {transfer}   stop it: what is placed stays, the file being written is removed
    transfer.remove {transfer}   forget a finished one

Both paths are `grovy:path` (canonical before grants see them): a grant on transfer.new is checked on each, and for
a folder on everything below each (grovy:tree: a deny or ask on something inside refuses it). grovy's own folders
are never read or written for anyone but the user (the dispatcher refuses the paths; a bind mount of one met in the
walk, by device and inode, is a failed entry). Only
the transfer's owner (its caller's stable principal) and you see it or act on it; for anyone else it doesn't exist.

How a file is copied: into a temporary name beside its destination (`.NAME~N.grovy-ID.part`), its mode and mtime set,
fsynced, then placed: renamed over (replace) or hard-linked into place only if nothing is there (fail, skip: never
clobbering what appeared meanwhile), and its folder fsynced before the file counts as done. Small files go in
batches (BATCH_FILES, BATCH_BYTES, BATCH_AGE): written to their temporary names, then fsynced together (SYNC_THREADS
at once, so the file system commits them together), then placed, then their folders fsynced: never a file under its
final name before its bytes are on disk, and 20,000 small files in about 2.5 s instead of 21 s (one fsync after
another). A file of BIG bytes or more is its own batch (what was pending is placed first). Every destination folder is
opened component by component without following links (O_NOFOLLOW, relative to the folder's descriptor), so a link
inside the destination tree can't take a write outside it; links in the source are copied as links. A file that
changed while it was copied fails (never a mix of two versions). on_conflict fail checks the whole tree first and
writes nothing if anything is in the way.
"""
import errno
import os
import stat
import time

CHUNK = 1 << 20          # bytes read and written at a time (progress and cancel are checked between chunks)
BIG = 1 << 20            # a file this big or bigger is placed on its own (what is pending is placed first)
BATCH_FILES = 128        # small files written before they are fsynced and placed together (each holds a descriptor)
BATCH_BYTES = 32 << 20   # ... or this many bytes of them
BATCH_AGE = 2.0          # ... or after this many seconds (so `done` and the log keep moving on a slow source)
SYNC_THREADS = 32        # fsyncs at once: the file system commits concurrent ones together
CONFLICTS_SHOWN = 100    # conflicts listed in a failure's data (the count is always whole)
FAILED_SHOWN = 100       # failed entries listed in a failure's data (each is in the log)
pace = None              # tests: called with the job's ctx after each chunk (a throttle)

KNOWN_INT = {"type": ["integer", "object"], "description": "a number, or {\"$unknown\": {reason}} while not known"}
STATE = {"enum": ["queued", "running", "done", "failed", "cancelled", "interrupted"]}
HANDLE = {"type": ["object", "null"]}
CALLABLE = {"type": "object", "required": ["cmd", "args"], "properties": {"cmd": {"type": "string"},
                                                                         "args": {"type": "object"}}}
RECORD = {"type": "object", "required": ["transfer", "state", "from", "to", "on_conflict", "bytes", "total", "files",
                                         "conflicts"], "properties": {
    "transfer": {"type": "string"}, "state": STATE, "who": {"type": ["string", "null"]},
    "created": {"type": ["number", "null"], "format": "time"},
    "started": {"type": ["number", "null"], "format": "time"},
    "ended": {"type": ["number", "null"], "format": "time"},
    "from": {"type": "string"}, "to": {"type": "string"}, "on_conflict": {"enum": ["fail", "skip", "replace"]},
    "kind": {"enum": ["file", "dir"]},
    "bytes": dict(KNOWN_INT, description="bytes placed so far (files done) and being written; unknown once "
                                         "interrupted (what reached the disk then isn't known from it)", format="bytes"),
    "total": dict(KNOWN_INT, format="bytes"),
    "files": {"type": "object", "properties": {"done": {"type": "integer"}, "failed": {"type": "integer"},
                                               "skipped": {"type": "integer"}, "total": KNOWN_INT}},
    "conflicts": {"type": "integer", "description": "entries found already at the destination"},
    "error": {"type": ["object", "null"]}, "log": HANDLE, "result": HANDLE, "watch": CALLABLE, "cancel": CALLABLE,
    "failures": {"type": "array", "description": f"(failed) the first {FAILED_SHOWN} entries that failed, and why"},
    "conflicted": {"type": "array", "description": f"(failed) the first {CONFLICTS_SHOWN} paths in the way"},
    "log_full": {"type": "string", "description": "the log couldn't take more records: why"}}}


def unknown(reason):
    return {"$unknown": {"reason": reason}}


def os_error(grovy, path, e):
    why = f"{path}: {e.strerror or e}"
    if e.errno == errno.ENOENT:
        return grovy.Error("not_found", why)
    return grovy.Error("failed", why, {"errno": errno.errorcode.get(e.errno, str(e.errno))})


def kind(mode):
    return ("dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "link" if stat.S_ISLNK(mode)
            else "other")


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def open_dir(path):
    """A folder's descriptor, walked from / one component at a time, following no link on the way (the path is
    canonical: a link swapped in since grants saw it is refused, ELOOP/ENOTDIR)."""
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in [p for p in path.split("/") if p]:
            nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def lstat_at(dfd, name):
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


class Copy:
    """One transfer's work, on the job's thread."""

    def __init__(self, ctx, forbidden=frozenset()):
        self.ctx = ctx
        self.forbidden = forbidden   # (dev, ino) of grovy's own folders: never read or written below (not for you)
        a = ctx.args
        self.src, self.dst, self.mode = a["from"], a["to"], a["on_conflict"]
        self.bytes = self.done = self.failed = self.skipped = self.conflicts = 0
        self.total = self.count = None
        self.failures, self.conflicted = [], []
        self.subtree = {}   # source folder (relative) -> files under it (counted): what a folder that fails costs
        self.pending = []   # small files written, not yet fsynced nor placed: [_Pending]
        self.dirs = {}      # (dev, ino) -> a descriptor (dup) of each destination folder to fsync with the batch
        self.batch_bytes, self.batch_at, self.pool = 0, None, None

    def show(self, **extra):
        self.ctx.progress(bytes=self.bytes, total=self.total if self.total is not None else unknown("counting"),
                          files={"done": self.done, "failed": self.failed, "skipped": self.skipped,
                                 "total": self.count if self.count is not None else unknown("counting")},
                          conflicts=self.conflicts, **extra)

    # ---- counting (and, for fail, every conflict before anything is written)
    def count_tree(self):
        """Count the source as the copy will walk it (folder descriptors, no link followed), and note what is in
        the way at the destination: a file or link where a file goes, anything but a real folder where a folder
        goes (nothing under that is looked at: a link there would lead elsewhere)."""
        st = os.lstat(self.src)
        here = lstat_at_path(self.dst)
        if not stat.S_ISDIR(st.st_mode):
            if here is not None:
                self.conflicted.append(self.dst)
            self.total, self.count = st.st_size if stat.S_ISREG(st.st_mode) else 0, 1
            return
        self.total = self.count = 0
        dst_dir = here is not None and stat.S_ISDIR(here.st_mode)
        fd = open_dir(self.src)
        try:
            self.count_dir(fd, "", dst_dir)
        finally:
            os.close(fd)

    def count_dir(self, sfd, rel, dst_dir):
        """Files under source folder rel (sfd); dst_dir: rel's destination is a real folder (else it doesn't
        exist yet, and nothing under it can be in the way)."""
        self.ctx.check()
        n = 0
        try:
            with os.scandir(sfd) as it:
                names = [e.name for e in it]
        except OSError:
            return 1   # (copying it will fail, saying why)
        for name in names:
            r = os.path.join(rel, name) if rel else name
            try:
                s = os.stat(name, dir_fd=sfd, follow_symlinks=False)
            except OSError:
                n += 1
                continue
            there = lstat_at_path(os.path.join(self.dst, r)) if dst_dir else None
            if stat.S_ISDIR(s.st_mode) and (s.st_dev, s.st_ino) in self.forbidden:
                n += 1   # (copying it fails, saying why)
                continue
            if stat.S_ISDIR(s.st_mode):
                sub_dir = there is not None and stat.S_ISDIR(there.st_mode)
                if there is not None and not sub_dir:
                    self.conflicted.append(shown(os.path.join(self.dst, r)))
                try:
                    cfd = os.open(name, DIR_FLAGS, dir_fd=sfd)
                except OSError:
                    n += 1
                    continue
                try:
                    n += self.count_dir(cfd, r, sub_dir)
                finally:
                    os.close(cfd)
                continue
            n += 1
            self.count += 1
            if stat.S_ISREG(s.st_mode):
                self.total += s.st_size
            if there is not None:
                self.conflicted.append(shown(os.path.join(self.dst, r)))
        self.subtree[rel] = n
        return n

    # ---- copying
    def run(self):
        self.show()
        self.count_tree()
        self.conflicts = len(self.conflicted)
        self.show()
        if self.mode == "fail" and self.conflicted:
            for p in self.conflicted[:CONFLICTS_SHOWN]:
                self.ctx.log({"path": p, "status": "conflict"})
            raise self.fail(f"{len(self.conflicted)} already at the destination (on_conflict fail: nothing written)",
                            "conflict")
        self.conflicts = 0   # (counted again as they are met: what was there when it came to it)
        parent, name = os.path.split(self.dst)
        pfd = open_dir(parent)
        try:
            st = os.lstat(self.src)
            if stat.S_ISDIR(st.st_mode):
                sfd = open_dir(self.src)
                try:
                    self.copy_dir(sfd, pfd, name, "", st)
                finally:
                    os.close(sfd)
            else:
                sp, sn = os.path.split(self.src)
                sfd = open_dir(sp)
                try:
                    self.copy_entry(sfd, sn, pfd, name, os.path.basename(self.src), parent)
                finally:
                    os.close(sfd)
            self.sync_dir(pfd)
            self.flush()   # the last batch, and every folder written to: on disk before it says done
        finally:
            self.drop_pending()   # (cancelled or failed: what wasn't placed goes)
            if self.pool is not None:
                self.pool.shutdown(wait=True)
            os.close(pfd)
        self.show()
        if self.failed:
            raise self.fail(f"{self.failed} of {self.count} failed (each one is in the log)")
        return None   # (the promise resolves with the final record)

    def fail(self, message, code="failed"):
        return self.ctx.Failed(message, {"failures": self.failures[:FAILED_SHOWN],
                                         "conflicted": self.conflicted[:CONFLICTS_SHOWN]}, code)

    def entry_failed(self, rel, why, n=1):
        self.failed += n
        if len(self.failures) < FAILED_SHOWN:
            self.failures.append({"path": shown(rel), "error": why})
        self.ctx.log({"path": shown(rel), "status": "failed", "error": why, "entries": n})
        self.show()

    def conflict(self, rel):
        """Something is already at rel's destination: skipped (skip), or the transfer stops (fail)."""
        self.conflicts += 1
        if self.mode == "skip":
            self.skipped += 1
            self.ctx.log({"path": shown(rel), "status": "skipped", "error": "already at the destination"})
            self.show()
            return
        self.conflicted.append(shown(os.path.join(self.dst, rel) if rel else self.dst))
        self.ctx.log({"path": shown(rel), "status": "conflict"})
        raise self.fail(f"{shown(rel) if rel else self.dst} appeared at the destination while copying (on_conflict fail)",
                        "conflict")

    def copy_dir(self, sfd, dparent, dname, rel, st):
        self.ctx.check()
        made = False
        try:
            os.mkdir(dname, 0o700, dir_fd=dparent)
            made = True
        except FileExistsError:
            pass
        except OSError as e:
            return self.entry_failed(rel or ".", e.strerror or str(e), max(1, self.subtree.get(rel, 1)))
        if made:
            self.sync_dir(dparent)   # (its new entry)
        try:
            dfd = os.open(dname, DIR_FLAGS, dir_fd=dparent)
        except OSError as e:   # a file or a link is in the way: never followed
            return self.entry_failed(rel or ".", f"not a folder at the destination ({e.strerror})",
                                     max(1, self.subtree.get(rel, 1)))
        dst = os.fstat(dfd)
        if (dst.st_dev, dst.st_ino) in self.forbidden:   # (a bind mount of one, in the destination)
            os.close(dfd)
            return self.entry_failed(rel or ".", OWN, max(1, self.subtree.get(rel, 1)))
        try:
            try:
                with os.scandir(sfd) as it:
                    names = sorted(e.name for e in it)
            except OSError as e:
                return self.entry_failed(rel or ".", e.strerror or str(e), max(1, self.subtree.get(rel, 1)))
            for n in names:
                r = os.path.join(rel, n) if rel else n
                try:
                    s = os.stat(n, dir_fd=sfd, follow_symlinks=False)
                except OSError as e:
                    self.entry_failed(r, e.strerror or str(e))
                    continue
                if stat.S_ISDIR(s.st_mode) and (s.st_dev, s.st_ino) in self.forbidden:
                    self.entry_failed(r, OWN)
                    continue
                if stat.S_ISDIR(s.st_mode):
                    try:
                        cfd = os.open(n, DIR_FLAGS, dir_fd=sfd)
                    except OSError as e:
                        self.entry_failed(r, e.strerror or str(e), max(1, self.subtree.get(r, 1)))
                        continue
                    try:
                        self.copy_dir(cfd, dfd, n, r, s)
                    finally:
                        os.close(cfd)
                else:
                    self.copy_entry(sfd, n, dfd, n, r, os.path.join(self.dst, rel) if rel else self.dst)
            if made:
                try:
                    os.chmod(dfd, stat.S_IMODE(st.st_mode) & 0o777 | 0o700)
                except OSError:
                    pass
            self.sync_dir(dfd)   # (fsynced with the batch: its descriptor is kept until then)
        finally:
            os.close(dfd)

    def copy_entry(self, sfd, sname, dfd, dname, rel, dpath):
        """Copy one file or link: sname in folder sfd to dname in folder dfd (whose path is dpath). A small file
        joins the batch (placed by flush()); a big one, or a link, is placed now (after what is pending)."""
        self.ctx.check()
        try:
            s = os.stat(sname, dir_fd=sfd, follow_symlinks=False)
        except OSError as e:
            return self.entry_failed(rel, e.strerror or str(e))
        t = kind(s.st_mode)
        if t == "other":
            return self.entry_failed(rel, "not a file, folder or link: not copied")
        here = lstat_at(dfd, dname)
        if here is not None:
            if self.mode != "replace":
                return self.conflict(rel)
            if stat.S_ISDIR(here.st_mode):
                self.conflicts += 1
                return self.entry_failed(rel, "a folder is in the way (replace replaces files, not folders)")
        small = t == "file" and s.st_size < BIG
        if not small:
            self.flush()   # (in order: what was written before it is placed before it)
        tmp = self.ctx.partial_name(dname)
        made = []   # tmp once this transfer created it (O_EXCL / symlink: never someone else's file of that name)

        def created():
            made.append(tmp)
            self.ctx.partial(os.path.join(dpath, tmp))

        def drop():
            if made:
                self._unlink(dfd, tmp)
                self.ctx.settled(os.path.join(dpath, tmp))
        n, fo = 0, None
        try:
            if t == "link":
                os.symlink(os.readlink(sname, dir_fd=sfd), tmp, dir_fd=dfd)
                created()
            else:
                n, fo = self.copy_bytes(sfd, sname, dfd, tmp, s, created)
                if not small:
                    try:
                        os.fsync(fo)
                    finally:
                        os.close(fo)
                        fo = None
        except _Changed as e:
            drop()
            return self.entry_failed(rel, str(e))
        except OSError as e:
            if fo is not None:
                os.close(fo)
            self.bytes -= n
            self.show()
            drop()
            return self.entry_failed(rel, e.strerror or str(e))
        except BaseException:   # cancelled (or the job failing): the partial file goes
            if fo is not None:
                os.close(fo)
            drop()
            raise
        p = _Pending(self.keep_dir(dfd), tmp, dname, fo, rel, dpath, n, here)
        if small:
            self.pending.append(p)
            self.batch_bytes += n
            if self.batch_at is None:
                self.batch_at = time.monotonic()
            if (len(self.pending) >= BATCH_FILES or self.batch_bytes >= BATCH_BYTES
                    or time.monotonic() - self.batch_at >= BATCH_AGE):
                self.flush()
            return
        self.pending.append(p)
        self.flush()

    # ---- batches: fsync the files, place them, fsync their folders, then count them done
    def keep_dir(self, dfd):
        """The batch's own descriptor of folder dfd (one per folder: dfd itself is closed when its walk ends)."""
        st = os.fstat(dfd)
        key = (st.st_dev, st.st_ino)
        if key not in self.dirs:
            self.dirs[key] = os.dup(dfd)
        return self.dirs[key]

    def sync_dir(self, dfd):
        """Folder dfd changed (an entry made, its mode set): fsynced with the next batch, before done."""
        self.keep_dir(dfd)
        if len(self.dirs) >= BATCH_FILES:
            self.flush()

    def _all(self, fn, items):
        """fn(x) for each item, SYNC_THREADS at once: [None, or the OSError it raised]."""
        def one(x):
            try:
                fn(x)
                return None
            except OSError as e:
                return e
        if len(items) < 2:
            return [one(x) for x in items]
        if self.pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self.pool = ThreadPoolExecutor(SYNC_THREADS, thread_name_prefix="grovy-transfer-sync")
        return list(self.pool.map(one, items))

    def flush(self):
        """Place the pending files: fsync them all, place each (a conflict met here is told after the others are
        dealt with), fsync every folder written to, then count them done."""
        batch, self.pending = self.pending, []
        self.batch_bytes, self.batch_at = 0, None
        stop, placed = None, []
        try:
            errs = self._all(lambda p: os.fsync(p.fo), [p for p in batch if p.fo is not None])
            errs = iter(errs)
            while batch:
                p = batch.pop(0)
                err = next(errs) if p.fo is not None else None
                if p.fo is not None:
                    os.close(p.fo)
                    p.fo = None
                if err is None and stop is None:
                    try:
                        ok = self.place(p.dfd, p.tmp, p.name)
                    except OSError as e:
                        err = e
                if err is not None or stop is not None:
                    self._drop(p)
                    self.unplaced(p.n)
                    if stop is None:
                        self.entry_failed(p.rel, err.strerror or str(err))
                    continue
                if not ok:
                    self._drop(p)
                    self.unplaced(p.n)
                    try:
                        self.conflict(p.rel)
                    except self.ctx.Failed as e:   # (fail: the rest of the batch isn't placed)
                        stop = e
                    continue
                placed.append(p)
            dirs, self.dirs = self.dirs, {}
            derrs = self._all(os.fsync, list(dirs.values()))
            bad = {fd for fd, e in zip(dirs.values(), derrs) if e is not None}
            for fd in dirs.values():
                os.close(fd)
            self.ctx.settled(*[os.path.join(p.dpath, p.tmp) for p in placed])
            for p in placed:
                if p.dfd in bad:
                    self.entry_failed(p.rel, "placed, but its folder couldn't be written to disk (fsync failed): it "
                                             "may not be there after a crash")
                    continue
                if p.here is not None:
                    self.conflicts += 1
                self.done += 1
                self.ctx.log({"path": shown(p.rel), "status": "done", "bytes": p.n,
                              **({"replaced": True} if p.here is not None else {})})
            self.show()
        finally:
            for p in batch:   # (an exception above: what wasn't dealt with goes)
                self._drop(p)
                self.unplaced(p.n)
        if stop is not None:
            raise stop

    def _drop(self, p):
        if p.fo is not None:
            try:
                os.close(p.fo)
            except OSError:
                pass
            p.fo = None
        self._unlink(p.dfd, p.tmp)
        self.ctx.settled(os.path.join(p.dpath, p.tmp))

    def drop_pending(self):
        """Cancelled or failed: the files written but not placed go (their bytes aren't counted)."""
        batch, self.pending = self.pending, []
        for p in batch:
            self._drop(p)
            self.bytes -= p.n
        for fd in self.dirs.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self.dirs = {}
        if batch:
            self.show()

    def unplaced(self, n):
        """A file's bytes were written but it wasn't placed: they aren't counted."""
        self.bytes -= n
        self.show()

    def place(self, dfd, tmp, name):
        """Put tmp in place as name: True, or False when something is there and it may not be replaced."""
        if self.mode == "replace":
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            return True
        try:
            os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
        except FileExistsError:
            return False
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV):
                raise
            # no hard links here (vfat, some network file systems): a check, then a rename (a narrow race)
            if lstat_at(dfd, name) is not None:
                return False
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            return True
        self._unlink(dfd, tmp)
        return True

    @staticmethod
    def _unlink(dfd, name):
        try:
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass

    def copy_bytes(self, sfd, sname, dfd, tmp, s0, created):
        """Copy a regular file's bytes into tmp (created here, O_EXCL): (how many, its descriptor, open and not yet
        fsynced: the caller's). Opened without blocking (a fifo swapped in after the lstat would otherwise wait for a
        writer for ever) and checked to be the very file the lstat saw (device and inode), then read normally."""
        fi = os.open(sname, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=sfd)
        try:
            s = os.fstat(fi)
            if not stat.S_ISREG(s.st_mode) or (s.st_dev, s.st_ino) != (s0.st_dev, s0.st_ino):
                raise _Changed("it changed before it was copied (not the same regular file)")
            os.set_blocking(fi, True)
            fo = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                         0o600, dir_fd=dfd)
            n = 0
            try:
                created()
                while True:
                    self.ctx.check()
                    b = os.read(fi, CHUNK)
                    if not b:
                        break
                    view = memoryview(b)
                    while view:
                        w = os.write(fo, view)
                        view = view[w:]
                    n += len(b)
                    self.bytes += len(b)
                    self.show()
                    if pace is not None:
                        pace(self.ctx)
                after = os.fstat(fi)
                if (after.st_size, after.st_mtime_ns) != (s.st_size, s.st_mtime_ns) or n != s.st_size:
                    raise _Changed("it changed while it was copied")
                os.fchmod(fo, stat.S_IMODE(s.st_mode) & 0o777)
                os.utime(fo, ns=(s.st_atime_ns, s.st_mtime_ns))
            except BaseException:   # its bytes aren't placed: not counted
                os.close(fo)
                self.bytes -= n
                self.show()
                raise
            return n, fo
        finally:
            os.close(fi)


class _Pending:
    """A file written to its temporary name, waiting for its batch: fsynced, then placed."""
    __slots__ = ("dfd", "tmp", "name", "fo", "rel", "dpath", "n", "here")

    def __init__(self, dfd, tmp, name, fo, rel, dpath, n, here):
        self.dfd, self.tmp, self.name, self.fo, self.rel, self.dpath, self.n, self.here = (
            dfd, tmp, name, fo, rel, dpath, n, here)


OWN = "grovy's own folder (a bind mount of its settings or state?): not read or written"


class _Changed(Exception):
    pass


def shown(p):
    """A path for JSON (the log, the record): a name that isn't UTF-8 shows its odd bytes as \\xNN."""
    return p.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def lstat_at_path(p):
    try:
        return os.lstat(p)
    except OSError:
        return None


def search_hits(result, q):
    """search.find's transfers (docs/DESIGN.md, "Search"): every word in its id, paths or state."""
    out = []
    for t in result:
        score = q.match(t["transfer"], t.get("from"), t.get("to"), t.get("state"), "transfer copy")
        if score:
            out.append({"kind": "transfer", "title": f"{t.get('from')} → {t.get('to')}", "score": score,
                        "id": "transfer:" + t["transfer"], "snippet": f"{t['transfer']} · {t.get('state')}",
                        "data": {"transfer": t["transfer"], "state": t.get("state")},
                        "actions": [{"label": "details", "cmd": "transfer.get", "args": {"transfer": t["transfer"]}},
                                    {"label": "cancel", "cmd": "transfer.cancel", "args": {"transfer": t["transfer"]}}]})
    return out


SEARCH = {"kinds": ["transfer"], "args": lambda q: {}, "hits": search_hits, "budget": 3}


def setup(grovy):
    def run(ctx):   # grovy's own folders are never walked into for anyone but you (a bind mount of one in the tree)
        return Copy(ctx, frozenset() if ctx.owner == "user" else frozenset(grovy.own_folders())).run()
    def present(view, record):
        # Stopped with grovyd: `bytes` was saved up to SAVE_EVERY before, and counted the file being written (removed
        # since): what is on disk isn't known from it, so it isn't given as a number (never a wrong one).
        if view.get("state") == "interrupted" and isinstance(view.get("bytes"), int):
            done = (view.get("files") or {}).get("done")
            view["bytes"] = unknown(
                "grovyd stopped while it was copying: the file being written was removed; the files its log says "
                f"done are in place ({done if isinstance(done, int) else 'some'} by its last save)")
        return view
    jobs = grovy.jobs("transfer", run, present=present)
    PATH = {"$ref": "grovy:path"}
    JOB = {"$ref": "transfer:job"}

    grovy.type("job", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="list",
               doc="a transfer's id (transfer list)")

    @grovy.define("new", args={
        "from": dict(PATH, description="what to copy: a file, or a folder and everything in it"),
        "to": dict(PATH, description="the copy's own path (a folder there is merged into)"),
        "on_conflict": {"enum": ["fail", "skip", "replace"], "default": "fail",
                        "description": "something already there: fail (checked first: nothing written), skip it, "
                                       "or replace it (files only)"}},
        handles=True, positional=["from", "to"],
        returns={"type": "object", "required": ["transfer", "state", "log", "result", "cancel"]},
        doc="Copy a file or a folder on this machine, as a job: answers at once with its id, a watch of its state, "
            "its log (a stream), its result (a promise) and how to cancel it. transfer get ID to look again.")
    def new(call):
        a = call.args
        src, dst = a["from"], a["to"]
        try:
            st = os.lstat(src)
        except OSError as e:
            raise os_error(grovy, src, e)
        t = kind(st.st_mode)
        if t not in ("file", "dir"):
            raise grovy.Error("invalid", f"{src}: not a file or a folder")
        if src == dst or dst.startswith(src.rstrip("/") + "/") or src.startswith(dst.rstrip("/") + "/"):
            raise grovy.Error("invalid", "from and to overlap: one is inside the other")
        # Folders: what the grants say about everything below `from` (read) and `to` (written): a deny or ask on
        # something inside can't be bypassed by copying the folder above it (grovy's own folders: never, but for you)
        trees = [p for p in (src, dst) if t == "dir"]
        if trees:
            d, why = grovy.authorize(call, [("grovy:tree", p) for p in trees])
            if d != "allow":
                raise grovy.Error("denied", f"transfer.new: a folder, and the grants "
                                            f"{'ask about' if d == 'ask' else 'refuse'} something inside it ({why})"
                                  + (": copy that on its own, where you can be asked" if d == "ask" else ""),
                                  {"decision": d})
        parent = os.path.dirname(dst)
        if not os.path.isdir(parent):
            raise grovy.Error("not_found", f"{parent}: no such folder (the copy goes in an existing folder)")
        here = lstat_at_path(dst)
        if here is not None and stat.S_ISDIR(here.st_mode) != (t == "dir"):
            raise grovy.Error("conflict", f"{dst} is a {'folder' if stat.S_ISDIR(here.st_mode) else 'file'} already "
                                          f"(to is the copy's own path, not a folder to copy into)",
                              {"to": kind(here.st_mode)})
        return jobs.new(call, {"from": src, "to": dst, "on_conflict": a["on_conflict"], "kind": t},
                        progress={"bytes": 0, "total": unknown("counting"),
                                  "files": {"done": 0, "failed": 0, "skipped": 0, "total": unknown("counting")},
                                  "conflicts": 0})

    @grovy.define("get", args={"transfer": JOB}, read=True, depends=["transfer:{transfer}"], returns=RECORD,
                  positional=["transfer"],
                  doc="One transfer: state, bytes, total (unknown until counted), files done/failed/skipped, "
                      "conflicts, its log and result. Watch it to follow it.")
    def get(call):
        return jobs.get(call, call.args["transfer"])

    @grovy.define("list", args={"type": "object", "properties": {
                      "where": grovy.fn(input=RECORD, doc="only those for which this twig gives true, e.g. "
                                                          "'_.state == \"running\"'"),
                      "sort_by": grovy.fn(input=RECORD, doc="order by this twig's value, e.g. '-_.created'")}},
                  read=True, depends=["transfer"], search=SEARCH, returns={"type": "array", "items": RECORD},
                  columns=["transfer", "state", "bytes", "from", "to"],
                  doc="Your transfers (all of them, for you), oldest first.")
    def list_(call):
        return grovy.where(call, jobs.list(call), label=lambda j: j.get("transfer"))

    @grovy.define("cancel", args={"transfer": JOB}, positional=["transfer"], returns=RECORD,
                  doc="Stop a transfer: what is already in place stays (its log says which), the file being "
                      "written is removed.")
    def cancel(call):
        return jobs.cancel(call, call.args["transfer"])

    @grovy.define("remove", args={"transfer": JOB}, positional=["transfer"], destructive=True,
                  doc="Forget a finished transfer (its copied files stay).")
    def remove(call):
        return jobs.remove(call, call.args["transfer"])
