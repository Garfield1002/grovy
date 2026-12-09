"""grovy's built-in files plugin: read-only commands over the file system of the machine it runs on (docs/DESIGN.md,
"Files"). Through the plugin Api only, like any plugin; another machine's files are its own grovyd's (`--machine pc`,
forwarded by the hub like any command).

Commands:
    files.list {path, where?, sort_by?}   a folder's entries, typed: [{name, path, type, size, mtime, mode, target}]
                                          (read, watchable: a light poller notices changes, see below)
    files.get  {path}                     one entry, plus `content`: the file's bytes as a stream handle, made on the
                                          caller's own authority (stream.new {path}), so grants and revocation apply

Paths are `grovy:path`: ~ expanded, relative to where a CLI call ran, made canonical (realpath) before any grant sees
them; so a symlink given as the path itself is followed (`files list` shows the links inside a folder as links).
Errors: a path that doesn't exist is not_found; one that isn't what the command takes (a file to list) invalid; the
system refusing grovyd (permissions) failed, with data.errno: never a guess at what is there.

Watching. files.list depends on the key `files:PATH`. A poller (one thread, stdlib only: no inotify) follows only
folders someone watches (`grovy.watched`): every POLL seconds it re-reads each one's fingerprint (the folder's own
stat, plus each entry's lstat while it has at most FULL_MAX entries, ENTRY_BUDGET lstats a round in all) and
invalidates the key on a change; the watch machinery recomputes and tells watchers only if the listing really
changed. A folder that is missing or refused is followed too (its fingerprint is None), so recreating it is noticed.
A listed folder nobody watches is kept GRACE seconds (the watch that listed it subscribes just after) and then
dropped; watched folders are never dropped. The thread ends when nothing is followed (or the plugin is unloaded)
and starts again with the next listing. Folders over FULL_MAX entries: only entries added, removed or renamed are
noticed, not a file inside growing.

The folder is opened once (O_DIRECTORY | O_NOFOLLOW) and listed from that descriptor, after checking that the
descriptor is the canonical path the grants saw (Linux /proc/self/fd, macOS F_GETPATH; elsewhere its device and
inode against the path's): a symlink swapped in after the path was resolved is a conflict, never its contents.
"""
import os
import stat
import threading
import time

POLL = 1.0            # seconds between two checks of the followed folders
GRACE = 10            # seconds a listed folder nobody watches is still followed (its watch subscribes just after)
UNWATCHED_MAX = 64    # listed-but-unwatched folders kept in that grace at once (the oldest go first; never a watched one)
FULL_MAX = 2000       # entries a folder may have for its files' own changes to be noticed (lstat each, each poll)
ENTRY_BUDGET = 20000  # entries lstat'ed per poll round, all folders together; past it, folders' own stat only
ENTRIES_MAX = 10000   # entries one listing returns (after where): more is an error saying so, never a silent cut
STREAM_TTL = 3600     # seconds a file's content handle lasts after files.get (its stream is a path, not a copy)

TYPE = {"enum": ["file", "dir", "link", "other"]}
ENTRY = {"type": "object", "additionalProperties": False,
         "required": ["name", "path", "type", "size", "mtime", "mode", "target"], "properties": {
             "name": {"type": "string"}, "path": {"type": "string"}, "type": TYPE,
             "size": {"type": "integer", "description": "bytes, as lstat says (a folder's is the system's own)"},
             "mtime": {"type": "number", "description": "last modified, seconds since the epoch"},
             "mode": {"type": "string", "description": "permission bits in octal, e.g. 0644"},
             "target": {"type": ["string", "null"], "description": "a link's target, as written; null otherwise"}}}
GOT = dict(ENTRY, required=ENTRY["required"] + ["content"], properties=dict(
    ENTRY["properties"], content={"type": ["object", "null"],
                                  "description": "a regular file's bytes: a stream handle ({\"$stream\": id})"}))

_tracked = {}   # folder -> {"at": monotonic of its last listing, "fp": fingerprint}
_lock = threading.Lock()
_poller = {"thread": None, "grovy": None}


def kind(mode):
    return ("dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "link" if stat.S_ISLNK(mode)
            else "other")


def entry(path, st, target=None):
    t = kind(st.st_mode)
    if t == "link" and target is None:
        try:
            target = os.readlink(path)
        except OSError:
            target = None   # (gone or unreadable since the lstat: the entry is still a link)
    return {"name": os.path.basename(path) or path, "path": path, "type": t, "size": st.st_size,
            "mtime": round(st.st_mtime, 3), "mode": format(stat.S_IMODE(st.st_mode), "04o"), "target": target}


def os_error(grovy, path, e):
    """An OSError as grovy's error: missing → not_found, anything else (EACCES, ELOOP, EIO...) failed, saying which."""
    import errno
    why = f"{path}: {e.strerror or e}"
    if e.errno in (errno.ENOENT,):
        return grovy.Error("not_found", why)
    if e.errno == errno.ENOTDIR:
        return grovy.Error("invalid", f"{path}: not a folder (files get {path})")
    return grovy.Error("failed", why, {"errno": errno.errorcode.get(e.errno, str(e.errno))})


def fingerprint(folder, budget=None):
    """What changes when the folder's listing does: its own stat, and its entries' lstat while there are at most
    FULL_MAX (counted from the names first, which costs no lstat) and `budget` (a one-item list, decremented) allows.
    None when it can't be read (gone, or refused): a change too, so its watchers re-read and get the error."""
    try:
        st = os.stat(folder)
        fp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)
        names = os.listdir(folder)
        if len(names) > FULL_MAX or (budget is not None and budget[0] < len(names)):
            return fp + (len(names),)
        if budget is not None:
            budget[0] -= len(names)
        out = []
        for n in names:
            try:
                s = os.lstat(os.path.join(folder, n))
                out.append((n, s.st_ino, s.st_size, s.st_mtime_ns, s.st_mode))
            except OSError:
                out.append((n,))
        return fp + tuple(sorted(out))
    except OSError:
        return None


def track(folder, fp):
    """Follow `folder` (just listed, or failed to be: fp None)."""
    now = time.monotonic()
    with _lock:
        t = _tracked.setdefault(folder, {"fp": fp})
        t["at"] = now
        if _poller["thread"] is None:   # started by a listing: a grovyd nobody watches files on runs none
            _poller["thread"] = threading.Thread(target=poll, args=(_poller["grovy"],), name="grovy-files-poll",
                                                 daemon=True)
            _poller["thread"].start()


def poll(grovy):
    """The poller's loop (a daemon thread): ends when nothing is followed, or the plugin was unloaded."""
    try:
        while True:
            time.sleep(POLL)
            now = time.monotonic()
            with _lock:
                folders = [(f, dict(t)) for f, t in _tracked.items()]
            if not folders:
                with _lock:
                    if not _tracked:
                        _poller["thread"] = None
                        return
                continue
            unwatched, budget = [], [ENTRY_BUDGET]
            for folder, t in folders:
                key = "files:" + folder
                if not grovy.watched(key):   # (raises RuntimeError once unloaded)
                    if now - t["at"] > GRACE:
                        with _lock:
                            if _tracked.get(folder, {}).get("at") == t["at"]:
                                _tracked.pop(folder, None)
                        continue
                    unwatched.append((t["at"], folder))
                fp = fingerprint(folder, budget)
                if fp != t["fp"]:
                    with _lock:
                        if folder in _tracked:
                            _tracked[folder]["fp"] = fp
                    grovy.invalidate(key)
            if len(unwatched) > UNWATCHED_MAX:   # bounded: only folders nobody watches are ever dropped early
                with _lock:
                    for _, f in sorted(unwatched)[:len(unwatched) - UNWATCHED_MAX]:
                        _tracked.pop(f, None)
    except RuntimeError:   # the plugin was unloaded: its Api is dead
        with _lock:
            _tracked.clear()
            _poller["thread"] = None


def _opened_as(fd, path):
    """Is open descriptor `fd` the canonical `path` itself (no symlink swapped in since it was resolved)?"""
    try:
        link = f"/proc/self/fd/{fd}"
        if os.path.exists("/proc/self/fd"):
            return os.readlink(link) == path
        import fcntl
        if hasattr(fcntl, "F_GETPATH"):   # macOS
            got = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return got.rstrip(b"\0").decode("utf-8", "surrogateescape") == path
        st, ft = os.stat(path), os.fstat(fd)   # weaker: what the path names now is what we opened
        return (st.st_dev, st.st_ino) == (ft.st_dev, ft.st_ino) and os.path.realpath(path) == path
    except OSError:
        return False


def listing(grovy, folder):
    """The entries of canonical `folder`, read from one descriptor checked to be that path."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as e:
        import errno
        if e.errno == errno.ELOOP or (e.errno == errno.ENOTDIR and os.path.islink(folder)):
            # its last part became a symlink since it was resolved (O_NOFOLLOW: ELOOP, or ENOTDIR with O_DIRECTORY)
            raise grovy.Error("conflict", f"{folder}: changed while being opened (a symlink?): call it again")
        if e.errno == errno.ENOTDIR:
            raise grovy.Error("invalid", f"{folder}: not a folder (files get {folder})")
        raise os_error(grovy, folder, e)
    try:
        if not _opened_as(fd, folder):
            raise grovy.Error("conflict", f"{folder}: changed while being opened (a symlink?): call it again")
        out = []
        with os.scandir(fd) as it:
            for e in it:
                p = os.path.join(folder, e.name)
                try:
                    s = os.stat(e.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue   # removed since it was listed: it isn't there
                except OSError as err:
                    raise os_error(grovy, p, err)
                target = None
                if stat.S_ISLNK(s.st_mode):
                    try:
                        target = os.readlink(e.name, dir_fd=fd)
                    except OSError:
                        target = None   # (gone or unreadable since the lstat: the entry is still a link)
                out.append(entry(p, s, target))
        return out
    except OSError as e:
        raise os_error(grovy, folder, e)
    finally:
        os.close(fd)


def setup(grovy):
    _poller["grovy"] = grovy

    def list_(call):
        folder = call.args["path"]
        fp = fingerprint(folder)   # before listing: a change between the two is seen by the next poll, never lost
        try:
            out = listing(grovy, folder)
        finally:
            track(folder, fp)   # missing or refused too: a watch on it hears when it comes back
        out.sort(key=lambda x: x["name"])
        out = grovy.where(call, out, label=lambda x: x["name"])
        if len(out) > ENTRIES_MAX:
            raise grovy.Error("failed", f"{folder}: {len(out)} entries, more than {ENTRIES_MAX} in one listing: narrow "
                                        "it with --where", {"count": len(out), "max": ENTRIES_MAX})
        return out

    def get(call):
        p = call.args["path"]
        try:
            st = os.lstat(p)
        except OSError as e:
            raise os_error(grovy, p, e)
        e = entry(p, st)
        e["content"] = None
        if e["type"] == "file":
            # The caller's own stream (its grants decide; revoking them revokes every copy), served from disk.
            got = grovy.call("stream.new", {"path": p, "ttl": STREAM_TTL}, caller=call.caller)
            e["content"] = got["stream"]
        return e

    path = {"$ref": "grovy:path", "description": "a folder: absolute, ~, or relative to where the CLI runs"}
    grovy.define("list", list_, {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                     "path": path,
                     "where": grovy.fn(ENTRY, "only the entries for which this twig gives true, e.g. '_.size > 1000'"),
                     "sort_by": grovy.fn(ENTRY, "order by this twig's value (all numbers or all strings), e.g. "
                                                "'-_.mtime'")}},
                 read=True, caller_independent=True, depends=["files:{path}"], positional=["path"],
                 columns=["name", "type", "size", "mtime", "mode"], returns={"type": "array", "items": ENTRY},
                 doc="A folder's entries (name, path, type file|dir|link|other, size, mtime, mode, a link's target), "
                     "sorted by name; watch it to hear of changes.")
    grovy.define("get", get, {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                     "path": dict(path, description="a file or folder (a symlink is followed: canonical path)")}},
                 positional=["path"], handles=True, returns=GOT,
                 doc="One file's details, and for a regular file its bytes as a stream handle (content: read it with "
                     "grovy stream get ID; it fails with conflict if the file changes).")
