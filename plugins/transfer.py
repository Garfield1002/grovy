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

Both paths are `grovy:path` (canonical before grants see them): a grant on transfer.new is checked on each. Only
the transfer's owner (its caller's stable principal) and you see it or act on it; for anyone else it doesn't exist.

How a file is copied: into a temporary name beside its destination (`.NAME.grovy-ID.part`), fsynced, its mode and
mtime set, then placed: renamed over (replace) or hard-linked into place only if nothing is there (fail, skip: never
clobbering what appeared meanwhile), and each folder fsynced before the transfer says done. Every destination folder is
opened component by component without following links (O_NOFOLLOW, relative to the folder's descriptor), so a link
inside the destination tree can't take a write outside it; links in the source are copied as links. A file that
changed while it was copied fails (never a mix of two versions). on_conflict fail checks the whole tree first and
writes nothing if anything is in the way.
"""
import errno
import os
import stat

CHUNK = 1 << 20          # bytes read and written at a time (progress and cancel are checked between chunks)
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
    "created": {"type": ["number", "null"]}, "started": {"type": ["number", "null"]},
    "ended": {"type": ["number", "null"]},
    "from": {"type": "string"}, "to": {"type": "string"}, "on_conflict": {"enum": ["fail", "skip", "replace"]},
    "kind": {"enum": ["file", "dir"]},
    "bytes": {"type": "integer", "description": "bytes placed so far (files done) and being written"},
    "total": KNOWN_INT,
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

    def __init__(self, ctx):
        self.ctx = ctx
        a = ctx.args
        self.src, self.dst, self.mode = a["from"], a["to"], a["on_conflict"]
        self.bytes = self.done = self.failed = self.skipped = self.conflicts = 0
        self.total = self.count = None
        self.failures, self.conflicted = [], []
        self.subtree = {}   # source folder (relative) -> files under it (counted): what a folder that fails costs

    def show(self, **extra):
        self.ctx.progress(bytes=self.bytes, total=self.total if self.total is not None else unknown("counting"),
                          files={"done": self.done, "failed": self.failed, "skipped": self.skipped,
                                 "total": self.count if self.count is not None else unknown("counting")},
                          conflicts=self.conflicts, **extra)

    # ---- counting (and, for fail, every conflict before anything is written)
    def count_tree(self):
        total = count = 0
        st = os.lstat(self.src)
        if not stat.S_ISDIR(st.st_mode):
            d = lstat_at_path(self.dst)
            if d is not None:
                self.conflicted.append(self.dst)
            self.total, self.count = st.st_size if stat.S_ISREG(st.st_mode) else 0, 1
            return
        stack = [""]
        while stack:
            self.ctx.check()
            rel = stack.pop()
            n_here = 0
            try:
                with os.scandir(os.path.join(self.src, rel) if rel else self.src) as it:
                    entries = list(it)
            except OSError:
                continue   # (copying it will fail, saying why)
            for e in entries:
                r = os.path.join(rel, e.name) if rel else e.name
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    count += 1
                    continue
                if stat.S_ISDIR(s.st_mode):
                    stack.append(r)
                    continue
                count += 1
                n_here += 1
                if stat.S_ISREG(s.st_mode):
                    total += s.st_size
                if lstat_at_path(os.path.join(self.dst, r)) is not None:
                    self.conflicted.append(os.path.join(self.dst, r))
            # every ancestor folder holds these too
            parts = rel.split("/") if rel else []
            for i in range(len(parts) + 1):
                k = "/".join(parts[:i])
                self.subtree[k] = self.subtree.get(k, 0) + n_here
        self.total, self.count = total, count

    # ---- copying
    def run(self):
        self.show()
        self.count_tree()
        self.conflicts = len(self.conflicted)
        self.show()
        if self.mode == "fail" and self.conflicted:
            for p in self.conflicted[:CONFLICTS_SHOWN]:
                self.ctx.log({"path": p, "status": "conflict"})
            raise self.fail(f"{len(self.conflicted)} already at the destination (on_conflict fail: nothing written)")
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
            os.fsync(pfd)
        finally:
            os.close(pfd)
        self.show()
        if self.failed:
            raise self.fail(f"{self.failed} of {self.count} failed (each one is in the log)")
        return None   # (the promise resolves with the final record)

    def fail(self, message):
        return self.ctx.Failed(message, {"failures": self.failures[:FAILED_SHOWN],
                                   "conflicted": self.conflicted[:CONFLICTS_SHOWN]})

    def entry_failed(self, rel, why, n=1):
        self.failed += n
        if len(self.failures) < FAILED_SHOWN:
            self.failures.append({"path": rel, "error": why})
        self.ctx.log({"path": rel, "status": "failed", "error": why, "entries": n})
        self.show()

    def conflict(self, rel):
        """Something is already at rel's destination: skipped (skip), or the transfer stops (fail)."""
        self.conflicts += 1
        if self.mode == "skip":
            self.skipped += 1
            self.ctx.log({"path": rel, "status": "skipped", "error": "already at the destination"})
            self.show()
            return
        self.conflicted.append(os.path.join(self.dst, rel) if rel else self.dst)
        self.ctx.log({"path": rel, "status": "conflict"})
        raise self.fail(f"{rel or self.dst} appeared at the destination while copying (on_conflict fail)")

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
        try:
            dfd = os.open(dname, DIR_FLAGS, dir_fd=dparent)
        except OSError as e:   # a file or a link is in the way: never followed
            return self.entry_failed(rel or ".", f"not a folder at the destination ({e.strerror})",
                                     max(1, self.subtree.get(rel, 1)))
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
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def copy_entry(self, sfd, sname, dfd, dname, rel, dpath):
        """Copy one file or link: sname in folder sfd to dname in folder dfd (whose path is dpath)."""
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
        tmp = f".{dname[:120]}.grovy-{self.ctx.id}.part"
        self.ctx.partial(os.path.join(dpath, tmp))
        try:
            if t == "link":
                os.symlink(os.readlink(sname, dir_fd=sfd), tmp, dir_fd=dfd)
            else:
                self.copy_bytes(sfd, sname, dfd, tmp, rel, s)
        except _Changed as e:
            self._unlink(dfd, tmp)
            return self.entry_failed(rel, str(e))
        except OSError as e:
            self._unlink(dfd, tmp)
            return self.entry_failed(rel, e.strerror or str(e))
        except BaseException:   # cancelled (or the job failing): the partial file goes
            self._unlink(dfd, tmp)
            raise
        try:
            placed = self.place(dfd, tmp, dname)
        except OSError as e:
            self._unlink(dfd, tmp)
            return self.entry_failed(rel, e.strerror or str(e))
        if not placed:
            self._unlink(dfd, tmp)
            return self.conflict(rel)
        if here is not None:
            self.conflicts += 1
        self.done += 1
        self.ctx.log({"path": rel, "status": "done", "bytes": s.st_size if t == "file" else 0,
                      **({"replaced": True} if here is not None else {})})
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

    def copy_bytes(self, sfd, sname, dfd, tmp, rel, s0):
        fi = os.open(sname, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=sfd)
        try:
            s = os.fstat(fi)
            if not stat.S_ISREG(s.st_mode):
                raise _Changed("not a regular file any more")
            fo = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                         0o600, dir_fd=dfd)
            n = 0
            try:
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
                os.fsync(fo)
            except BaseException:   # its bytes aren't placed: not counted
                self.bytes -= n
                self.show()
                raise
            finally:
                os.close(fo)
        finally:
            os.close(fi)


class _Changed(Exception):
    pass


def lstat_at_path(p):
    try:
        return os.lstat(p)
    except OSError:
        return None


def setup(grovy):
    jobs = grovy.jobs("transfer", lambda ctx: Copy(ctx).run())
    PATH = {"$ref": "grovy:path"}
    JOB = {"$ref": "transfer:job"}

    grovy.type("job", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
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
                  read=True, depends=["transfer"], returns={"type": "array", "items": RECORD},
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
