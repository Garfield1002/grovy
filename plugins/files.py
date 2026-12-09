"""grovy's built-in files plugin: commands over the file system of the machine it runs on (docs/DESIGN.md, "Files
and the twig shell"). Through the plugin Api only, like any plugin; another machine's files are its own grovyd's
(`--machine pc`, forwarded by the hub like any command).

Commands:
    files.list {path, where?, sort_by?, limit?, after?}   a folder's entries, typed: [{name, path, type, size, mtime,
                                          mode, target}] (read, watchable: a light poller notices changes, see below);
                                          a page with limit, the next one after its last name
    files.find {path, where?, max_depth?, limit?, after?, sort_by?}   a tree, depth first in name order, a page at a
                                          time: {items, next, skipped} (see Find)
    files.get  {path}                     one entry, plus `content`: the file's bytes as a stream handle, made on the
                                          caller's own authority (stream.new {path}), so grants and revocation apply
    files.new {path, dir?, text?, from?, if_absent=true}     a file (written aside, then renamed in place) or a folder
    files.rename {path, to, if_absent=true}                  on one file system (else conflict, data.cross_device)
    files.remove {path, recursive?}                          destructive; a link itself, never its target

The writing commands take `grovy:entry` paths: the folder canonical, the last part as given, so a symlink names the
link (like mv and rm), and grants see exactly that. Each opens the folder once (O_NOFOLLOW, checked to be the
canonical path, as listing does) and acts relative to that descriptor, so a folder swapped for a symlink after the
grants saw the path is a conflict, never a write elsewhere. They invalidate `files:FOLDER` (and the entry's own), so
live listings hear at once.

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
import json
import os
import re
import stat
import sys
import threading
import time

POLL = 1.0            # seconds between two checks of the followed folders
GRACE = 10            # seconds a listed folder nobody watches is still followed (its watch subscribes just after)
UNWATCHED_MAX = 64    # listed-but-unwatched folders kept in that grace at once (the oldest go first; never a watched one)
FULL_MAX = 2000       # entries a folder may have for its files' own changes to be noticed (lstat each, each poll)
ENTRY_BUDGET = 20000  # entries lstat'ed per poll round, all folders together; past it, folders' own stat only
ENTRIES_MAX = 10000   # entries one listing returns (after where): more is an error saying so, never a silent cut
STREAM_TTL = 3600     # seconds a file's content handle lasts after files.get (its stream is a path, not a copy)
NEW_MAX = 100 << 20   # bytes files.new writes from a stream (a stream's own limit); more is a transfer's job
TEXT_MAX = 4 << 20    # characters of files.new's text (from the CLI or the phone: a bigger file is a stream)
REPORT_MAX = 100      # entries a partly failed recursive remove lists (data.more counts the rest)
OPEN_MAX = 32         # descriptors a recursive remove keeps open at once, however deep the tree

TYPE = {"enum": ["file", "dir", "link", "other"]}
ENTRY = {"type": "object", "additionalProperties": False,
         "required": ["name", "path", "type", "size", "mtime", "mode", "target"], "properties": {
             "name": {"type": "string"}, "path": {"type": "string"}, "type": TYPE,
             "size": {"type": "integer", "description": "bytes, as lstat says (a folder's is the system's own)"},
             "mtime": {"type": "number", "description": "last modified, seconds since the epoch"},
             "mode": {"type": "string", "description": "permission bits in octal, e.g. 0644"},
             "target": {"type": ["string", "null"], "description": "a link's target, as written; null otherwise"},
             "raw_path": {"type": "string", "description": "only for a path that isn't UTF-8 (name and path then "
                          "show its odd bytes as \\xNN): its exact bytes, base64"},
             "raw_target": {"type": "string", "description": "only for a link target that isn't UTF-8: its exact "
                            "bytes, base64"}}}
GOT = dict(ENTRY, required=ENTRY["required"] + ["content"], properties=dict(
    ENTRY["properties"], content={"type": ["object", "null"],
                                  "description": "a regular file's bytes: a stream handle ({\"$stream\": id})"}))

_tracked = {}   # folder -> {"at": monotonic of its last listing, "fp": fingerprint}
_lock = threading.Lock()
_poller = {"thread": None, "grovy": None}


def kind(mode):
    return ("dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "link" if stat.S_ISLNK(mode)
            else "other")


def shown(p):
    """Text for JSON from a name the file system gave: a name that isn't UTF-8 (Python's surrogateescape) shows its
    odd bytes as \\xNN, as transfer's log does. Any other text is itself."""
    return p.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace") if _odd(p) else p


def _odd(p):
    if not isinstance(p, str):
        return False
    try:
        p.encode("utf-8")   # (C speed: almost every name is UTF-8)
        return False
    except UnicodeEncodeError:
        return True


def _b64(p):
    import base64
    return base64.b64encode(os.fsencode(p)).decode()


def entry(path, st, target=None):
    """An entry as the commands give it. A path or link target that isn't UTF-8 is shown escaped (shown()), and its
    exact bytes are in raw_path / raw_target (base64), only then."""
    t = kind(st.st_mode)
    if t == "link" and target is None:
        try:
            target = os.readlink(path)
        except OSError:
            target = None   # (gone or unreadable since the lstat: the entry is still a link)
    out = {"name": shown(os.path.basename(path) or path), "path": shown(path), "type": t, "size": st.st_size,
           "mtime": round(st.st_mtime, 3), "mode": format(stat.S_IMODE(st.st_mode), "04o"),
           "target": shown(target) if target is not None else None}
    if _odd(path):
        out["raw_path"] = _b64(path)
    if _odd(target):
        out["raw_target"] = _b64(target)
    return out


def os_error(grovy, path, e):
    """An OSError as grovy's error: missing → not_found, anything else (EACCES, ELOOP, EIO...) failed, saying which."""
    import errno
    path = shown(path)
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


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def open_dir(grovy, folder):
    """A descriptor of canonical `folder`, checked to be that path itself: a part of it swapped for a symlink since it
    was resolved is a conflict (never a descriptor of somewhere else). The caller closes it."""
    try:
        fd = os.open(folder, DIR_FLAGS)
    except OSError as e:
        import errno
        if e.errno == errno.ELOOP or (e.errno == errno.ENOTDIR and os.path.islink(folder)):
            # its last part became a symlink since it was resolved (O_NOFOLLOW: ELOOP, or ENOTDIR with O_DIRECTORY)
            raise grovy.Error("conflict", f"{folder}: changed while being opened (a symlink?): call it again")
        if e.errno == errno.ENOTDIR:
            raise grovy.Error("invalid", f"{folder}: not a folder (files get {folder})")
        raise os_error(grovy, folder, e)
    if not _opened_as(fd, folder):
        os.close(fd)
        raise grovy.Error("conflict", f"{folder}: changed while being opened (a symlink?): call it again")
    return fd


def listing(grovy, folder):
    """The entries of canonical `folder`, read from one descriptor checked to be that path."""
    fd = open_dir(grovy, folder)
    try:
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


# ------------------------------------------------------------------ writing (files.new, files.rename, files.remove)
def _split(grovy, path):
    """(folder, name) of a grovy:entry: its folder canonical, its last part as given."""
    folder, name = os.path.split(path)
    if not name or name in (".", ".."):
        raise grovy.Error("invalid", f"{path}: names no entry of a folder (/ itself?)")
    return folder, name


def _entry_at(fd, name, path):
    """The entry `name` of open folder `fd` (lstat: a link is a link), as files.list gives it."""
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    target = None
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(name, dir_fd=fd)
        except OSError:
            target = None
    return entry(path, st, target)


def _exists(grovy, fd, name, path, why="already exists"):
    """The conflict for an entry that is in the way: data.exists is what is there (null if it went meanwhile)."""
    try:
        there = _entry_at(fd, name, path)
    except OSError:
        there = None
    return grovy.Error("conflict", f"{path}: {why}" + (f" (a {there['type']})" if there else ""), {"exists": there})


def _changed(grovy, path):
    """Invalidate what a write on entry `path` may have changed: its folder's listing, its own (a folder), and that of
    any followed folder inside it (renamed or removed with it)."""
    keys = {"files:" + os.path.dirname(path), "files:" + path}
    with _lock:
        keys.update("files:" + f for f in _tracked if f.startswith(path + "/"))
    grovy.invalidate(*sorted(keys))


_renameat2 = []   # [renameat2 from the C library, or None]: looked up once


def _rename_noreplace(sfd, src, dfd, dst, is_dir):
    """Rename `src` (in folder sfd) to `dst` (in folder dfd), never replacing what is there (FileExistsError).
    Linux: renameat2(RENAME_NOREPLACE), atomic. Elsewhere, or on a file system without it: a file or link is
    hard-linked to its new name (atomic, EEXIST) and its old name unlinked; a folder (or a file system without hard
    links) is checked, then renamed: the only thing a creator racing that gap can lose is an empty folder (rename never
    replaces a non-empty folder, nor a file with a folder)."""
    import errno
    if not _renameat2:
        try:
            import ctypes
            f = ctypes.CDLL(None, use_errno=True).renameat2
            f.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            f.restype = ctypes.c_int
            _renameat2.append(f)
        except (OSError, AttributeError, ImportError):
            _renameat2.append(None)
    unsupported = (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP))
    f = _renameat2[0]
    if f is not None:
        import ctypes
        if f(sfd, os.fsencode(src), dfd, os.fsencode(dst), 1) == 0:   # 1: RENAME_NOREPLACE
            return
        e = ctypes.get_errno()
        if e not in unsupported:   # (EINVAL: the file system can't, or a folder into itself: the fallback says which)
            raise OSError(e, os.strerror(e))
    if not is_dir:
        try:
            os.link(src, dst, src_dir_fd=sfd, dst_dir_fd=dfd, follow_symlinks=False)
        except OSError as e:
            if e.errno not in unsupported + (errno.EPERM, errno.EMLINK):
                raise
        else:
            os.unlink(src, dir_fd=sfd)
            return
    try:
        os.stat(dst, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(src, dst, src_dir_fd=sfd, dst_dir_fd=dfd)
        return
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))


def _pump(grovy, call, sid, wfd):
    """Copy stream `sid` into `wfd`, read on the caller's authority (its grants, the handle's origin), to its end:
    closed (all of it), failed (an error), or not ended before the call's deadline (unavailable). Returns the size."""
    import base64
    off = 0
    while True:
        left = call.deadline - time.monotonic() - 2
        if left <= 0:
            raise grovy.Error("unavailable", f"stream {sid} didn't end in time ({off} bytes so far): finish it "
                                             "first, or copy it with a transfer")
        got = grovy.call("stream.get", {"stream": sid, "from": off, "wait": min(left, 10)}, caller=call.caller)
        data = base64.b64decode(got["data"])
        if off + len(data) > NEW_MAX:
            raise grovy.Error("invalid", f"stream {sid}: over {NEW_MAX} bytes, more than files.new writes "
                                         "(copy it with a transfer)", {"max": NEW_MAX})
        view = memoryview(data)
        while view:
            view = view[os.write(wfd, view):]
        off = got["next"]
        if got.get("state") == "failed":
            err = got.get("error")
            raise grovy.Error("failed", f"stream {sid} failed: "
                                        f"{err.get('message') if isinstance(err, dict) else err}", {"error": err})
        if got.get("eof"):
            return off


def new(grovy, call):
    a = call.args
    p = a["path"]
    folder, name = _split(grovy, p)
    is_dir, if_absent = a.get("dir", False), a.get("if_absent", True)
    if is_dir and ("text" in a or "from" in a):
        raise grovy.Error("invalid", "a folder has no content: dir, or text/from, not both")
    if "text" in a and "from" in a:
        raise grovy.Error("invalid", "the content is text or from (a stream), not both")
    if "link" in a and (is_dir or "text" in a or "from" in a):
        raise grovy.Error("invalid", "a link is only its target: link, or dir/text/from, not both")
    if "link" in a and ("\0" in a["link"] or not a["link"]):
        raise grovy.Error("invalid", "link: a target (a path, as written)")
    fd = open_dir(grovy, folder)
    try:
        if "link" in a:
            _new_link(grovy, fd, name, p, a["link"], if_absent)
        elif is_dir:
            try:
                os.mkdir(name, 0o777, dir_fd=fd)
            except FileExistsError:
                try:
                    there = stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
                except OSError:
                    there = False
                if if_absent or not there:
                    raise _exists(grovy, fd, name, p)
            except OSError as e:
                raise os_error(grovy, p, e)
        else:
            _new_file(grovy, call, fd, folder, name, p, if_absent)
        _changed(grovy, p)
        try:
            return _entry_at(fd, name, p)
        except OSError as e:   # (removed or swapped already: say what is known)
            raise os_error(grovy, p, e)
    finally:
        os.close(fd)


def _new_link(grovy, fd, name, p, target, if_absent):
    """A symbolic link `name` -> target (as written, never checked nor followed). Replacing: made aside, renamed in
    place (never a moment without one); a folder there is kept (conflict)."""
    import errno
    try:
        if if_absent:
            try:
                os.symlink(target, name, dir_fd=fd)
            except FileExistsError:
                raise _exists(grovy, fd, name, p)
            return
        try:
            old = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            old = None
        if old is not None and stat.S_ISDIR(old.st_mode):
            raise _exists(grovy, fd, name, p, "is a folder")
        import secrets
        _clean_stale(fd)
        tmp = f".grovy-{secrets.token_hex(8)}.tmp"
        os.symlink(target, tmp, dir_fd=fd)
        try:
            os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except OSError as e:
            try:
                os.unlink(tmp, dir_fd=fd)
            except OSError:
                pass
            if e.errno in (errno.EISDIR, errno.ENOTEMPTY, errno.EEXIST):
                raise _exists(grovy, fd, name, p, "is a folder")
            raise
    except OSError as e:
        raise os_error(grovy, p, e)


TMP_RE = re.compile(r"\.grovy-[0-9a-f]{16}\.tmp\Z")
STALE = 600   # seconds after which a temporary file of ours is left from a crash (a write lasts the call's 30 s at most)


def _clean_stale(fd):
    """Remove what a crashed files.new left in this folder: our temporary files (exactly that name, a regular file,
    ours, untouched for STALE seconds). Never anything else."""
    try:
        with os.scandir(fd) as it:
            names = [e.name for e in it if e.name.startswith(".grovy-") and TMP_RE.match(e.name)]
        now = time.time()
        for n in names:
            st = os.stat(n, dir_fd=fd, follow_symlinks=False)
            if (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)) and st.st_uid == os.getuid() \
                    and now - st.st_mtime > STALE:
                os.unlink(n, dir_fd=fd)
    except OSError:
        pass   # (best effort: a folder we can't scan or a file gone meanwhile)


def _umask():
    """The process's umask, read without setting it (os.umask would change it for every thread meanwhile): Linux
    /proc/self/status; elsewhere 077, the safe side (a new file is then private)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o077


def _new_file(grovy, call, fd, folder, name, p, if_absent):
    """Write the file to a temporary name in its folder, then rename it in place: readers see all of it or nothing."""
    a = call.args
    old = None
    try:
        old = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    except OSError as e:
        raise os_error(grovy, p, e)
    if old is not None and (if_absent or stat.S_ISDIR(old.st_mode)):   # before reading anything
        raise _exists(grovy, fd, name, p, "already exists" if if_absent else "is a folder")
    import secrets
    _clean_stale(fd)
    tmp = f".grovy-{secrets.token_hex(8)}.tmp"   # short: the file's own name plus a suffix could pass NAME_MAX
    try:   # private while it is written (it may replace a private file): its final mode is set just before the rename
        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                      | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=fd)
    except OSError as e:
        raise os_error(grovy, folder, e)
    try:
        try:
            if "from" in a:
                _pump(grovy, call, a["from"], wfd)
            elif a.get("text"):
                data = memoryview(a["text"].encode("utf-8", "surrogatepass"))
                while data:
                    data = data[os.write(wfd, data):]
            # a file it replaces keeps its permissions; a new one gets what the umask gives (as open() would)
            os.fchmod(wfd, stat.S_IMODE(old.st_mode) if old is not None and stat.S_ISREG(old.st_mode)
                      else 0o666 & ~_umask())
            os.fsync(wfd)
        finally:
            os.close(wfd)
        try:
            if if_absent:
                _rename_noreplace(fd, tmp, fd, name, False)
            else:
                os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)   # a link there is replaced, never written through
        except FileExistsError:
            raise _exists(grovy, fd, name, p)
        except (IsADirectoryError, NotADirectoryError):
            raise _exists(grovy, fd, name, p, "is a folder")
        tmp = None
    except OSError as e:
        raise os_error(grovy, p, e)
    finally:
        if tmp is not None:   # failed: nothing was replaced, and its temporary file goes
            try:
                os.unlink(tmp, dir_fd=fd)
            except OSError:
                pass


def _guard(grovy, call, path, is_dir, what):
    """Refusals before renaming or removing `path`: grovy's own folders, your home and what holds them; and, for a
    folder, what the grants say about everything below it (a rule on something inside can't be bypassed by acting on
    a folder above it)."""
    for keep, label in _protected(grovy):
        if keep == path or keep.startswith(path.rstrip("/") + "/"):
            raise grovy.Error("denied", f"{path}: holds {label} ({keep}): files.{what} never acts on it")
    if is_dir:
        d, why = grovy.authorize(call, [("grovy:tree", path)])
        if d != "allow":
            raise grovy.Error("denied", f"{path}: a folder, and the grants {'ask about' if d == 'ask' else 'refuse'} "
                                        f"{call.name} on something inside it ({why})"
                              + (": act on that on its own, where you can be asked" if d == "ask" else ""),
                              {"decision": d})


def _home():
    return os.path.realpath(os.path.expanduser("~"))


def _protected(grovy):
    out = [(_home(), "your home folder")]
    try:
        out.append((os.path.realpath(grovy.config_dir()), "grovy's settings"))
        out.append((os.path.realpath(os.path.dirname(os.path.dirname(grovy.data_dir()))), "grovy's state"))
    except (OSError, RuntimeError):
        pass
    return out


def _unescape_mount(field):
    """A mountinfo path field: octal escapes (\\040 for a space...), as bytes then text (as the file system has it)."""
    out, i, b = bytearray(), 0, field.encode("utf-8", "surrogateescape")
    while i < len(b):
        if b[i:i + 1] == b"\\" and len(b) >= i + 4 and b[i + 1:i + 4].isdigit():
            out.append(int(b[i + 1:i + 4], 8) & 0xFF)
            i += 4
        else:
            out.append(b[i])
            i += 1
    return os.fsdecode(bytes(out))


def _mounts_below(path):
    """The mount points at or below canonical `path` ({path}), from /proc/self/mountinfo, which tells every mount
    apart, a bind mount of the same file system included. None where it can't be read (not Linux): then only a change
    of device is seen."""
    try:
        with open("/proc/self/mountinfo", "rb") as f:
            lines = f.read().decode("utf-8", "surrogateescape").splitlines()
    except OSError:
        return None
    pre = path.rstrip("/") + "/"
    out = set()
    for line in lines:
        parts = line.split(" ")
        if len(parts) > 4:
            mp = _unescape_mount(parts[4])
            if mp == path or mp.startswith(pre):
                out.add(mp)
    return out


def rename(grovy, call):
    import errno
    a = call.args
    src, dst = a["path"], a["to"]
    sfolder, sname = _split(grovy, src)
    dfolder, dname = _split(grovy, dst)
    if_absent = a.get("if_absent", True)
    sfd = open_dir(grovy, sfolder)
    try:
        dfd = open_dir(grovy, dfolder)
        try:
            try:
                st = os.stat(sname, dir_fd=sfd, follow_symlinks=False)
            except OSError as e:
                raise os_error(grovy, src, e)
            is_dir = stat.S_ISDIR(st.st_mode)
            _guard(grovy, call, src, is_dir, "rename")
            if is_dir:   # what lands below `to` too
                d, why = grovy.authorize(call, [("grovy:tree", dst)])
                if d != "allow":
                    raise grovy.Error("denied", f"{dst}: the grants {'ask about' if d == 'ask' else 'refuse'} "
                                                f"{call.name} on something below it ({why})", {"decision": d})
            try:
                there = os.stat(dname, dir_fd=dfd, follow_symlinks=False)
            except OSError:
                there = None
            if there is not None and (there.st_dev, there.st_ino) == (st.st_dev, st.st_ino) and (sfolder, sname) != (
                    dfolder, dname):   # two names of one file: rename would do nothing at all (POSIX), and say so
                raise grovy.Error("conflict", f"{src} and {dst} are the same file (hard links): remove {src} instead",
                                  {"exists": _entry_at(dfd, dname, dst), "same_file": True})

            def cross():
                if stat.S_ISLNK(st.st_mode):   # a copy would copy what it points to: make the link again instead
                    try:
                        target = os.readlink(sname, dir_fd=sfd)
                    except OSError:
                        target = None
                    return grovy.Error("conflict", f"{src} and {dst} are on different file systems, which a rename "
                                                   f"can't cross; {src} is a link (to {target}): make it again there "
                                                   "and remove this one",
                                       {"cross_device": True, "link": target, "steps": []})
                steps = [{"cmd": "transfer.new", "args": {"from": src, "to": dst,
                                                          "on_conflict": "fail" if if_absent else "replace"}},
                         {"cmd": "files.remove", "args": {"path": src, "recursive": is_dir}}]
                return grovy.Error("conflict", f"{src} and {dst} are on different file systems, which a rename can't "
                                               "cross: copy it (transfer.new), then remove it",
                                   {"cross_device": True, "steps": steps})
            if os.fstat(sfd).st_dev != os.fstat(dfd).st_dev:
                raise cross()
            try:
                if if_absent:
                    _rename_noreplace(sfd, sname, dfd, dname, is_dir)
                else:
                    os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)
            except OSError as e:
                if e.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    raise _exists(grovy, dfd, dname, dst, "already exists" if if_absent else "is a folder, not empty")
                if e.errno in (errno.EISDIR, errno.ENOTDIR):
                    raise _exists(grovy, dfd, dname, dst, "is a folder" if e.errno == errno.EISDIR
                                  else "isn't a folder, which a folder can't replace")
                if e.errno == errno.EXDEV:   # (a bind mount: the same device, another mount)
                    raise cross()
                if e.errno == errno.EINVAL:
                    raise grovy.Error("invalid", f"{src} can't be moved inside itself ({dst})")
                if e.errno == errno.EBUSY:
                    raise grovy.Error("conflict", f"{src} or {dst} is in use (a mount point?)")
                raise os_error(grovy, src, e)
            _changed(grovy, src)
            _changed(grovy, dst)
            try:
                return _entry_at(dfd, dname, dst)
            except OSError as e:
                raise os_error(grovy, dst, e)
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


class _Stop(Exception):
    """The walk can't go on safely (a folder changed under it): stop, saying so."""


def _rmtree(top_fd, path, dev, deadline=None, mounts=frozenset()):
    """Remove everything inside open folder `top_fd` (canonical `path`, on device `dev`), not the folder itself:
    (count removed, [what couldn't be: {path, why}]). Never follows a link (each folder is opened O_NOFOLLOW from its
    parent's descriptor and checked to be what was lstat'ed); never goes into a mount point (`mounts`: their paths and
    (dev, ino), from /proc/self/mountinfo) nor another device: left, and said. A folder something inside of failed is
    left without another word. Past `deadline` (monotonic) it stops, saying so: the call answers in time rather than
    going on after it gave up. It keeps at most OPEN_MAX descriptors open, however deep the tree: an ancestor's is
    closed and opened again through `..` (checked to be the same folder) when the walk comes back to it."""
    import errno
    removed, failed = 0, []
    mount_paths = {m for m in mounts if isinstance(m, str)}
    mount_ids = {m for m in mounts if isinstance(m, tuple)}
    tst = os.fstat(top_fd)
    # [fd or None (closed to stay under OPEN_MAX), path, names left, something inside stays, (dev, ino)]
    stack = [[top_fd, path, os.listdir(top_fd), False, (tst.st_dev, tst.st_ino)]]

    def fail(p, why):
        failed.append({"path": shown(p), "why": why})
        for s in stack:
            s[3] = True

    def opened():
        return sum(1 for s in stack[1:] if s[0] is not None)
    try:
        while stack:
            cur = stack[-1]
            fd, dpath, names = cur[0], cur[1], cur[2]
            if names:
                if deadline is not None and time.monotonic() > deadline:
                    fail(dpath, f"not finished: out of time ({len(names)} entries here not reached); call it again")
                    names.clear()
                    continue
                n = names.pop()
                p = os.path.join(dpath, n)
                try:
                    st = os.stat(n, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as e:
                    fail(p, e.strerror or str(e))
                    continue
                if p in mount_paths or (st.st_dev, st.st_ino) in mount_ids:
                    fail(p, "a mount point: not crossed")
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    try:
                        os.unlink(n, dir_fd=fd)
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        fail(p, e.strerror or str(e))
                    continue
                if st.st_dev != dev:
                    fail(p, "another file system is mounted there: not crossed")
                    continue
                try:
                    cfd = os.open(n, DIR_FLAGS, dir_fd=fd)
                except OSError as e:
                    fail(p, e.strerror or str(e))
                    continue
                cst = os.fstat(cfd)
                if (cst.st_dev, cst.st_ino) != (st.st_dev, st.st_ino):
                    os.close(cfd)
                    fail(p, "changed while being removed")
                    continue
                try:
                    inside = os.listdir(cfd)
                except OSError as e:
                    os.close(cfd)
                    fail(p, e.strerror or str(e))
                    continue
                stack.append([cfd, p, inside, False, (st.st_dev, st.st_ino)])
                if opened() > OPEN_MAX:   # close the shallowest one open (never the caller's top_fd)
                    s = next(s for s in stack[1:] if s[0] is not None)
                    os.close(s[0])
                    s[0] = None
                continue
            stack.pop()
            if not stack:
                break   # the top folder: its caller removes it (and closes it)
            parent = stack[-1]
            if parent[0] is None:   # closed on the way down: open it again from here, and check it is the same
                try:
                    pfd = os.open("..", DIR_FLAGS, dir_fd=fd)
                except OSError as e:
                    raise _Stop(f"{parent[1]}: can't be opened again ({e.strerror or e})")
                pst = os.fstat(pfd)
                if (pst.st_dev, pst.st_ino) != parent[4]:
                    os.close(pfd)
                    raise _Stop(f"{parent[1]}: changed while being removed (moved?)")
                parent[0] = pfd
            os.close(fd)
            cur[0] = None
            if cur[3]:
                continue
            try:
                there = os.stat(os.path.basename(dpath), dir_fd=parent[0], follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (there.st_dev, there.st_ino) != cur[4]:   # another folder took its name meanwhile: not that one
                fail(dpath, "changed while being removed (another folder is there now)")
                continue
            try:
                os.rmdir(os.path.basename(dpath), dir_fd=parent[0])
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                fail(dpath, "something was added to it meanwhile" if e.errno in (errno.ENOTEMPTY, errno.EEXIST)
                     else e.strerror or str(e))
        return removed, failed
    except _Stop as e:
        fail(path, f"stopped: {e}")
        return removed, failed
    finally:
        for s in stack[1:]:
            if s[0] is not None:
                os.close(s[0])


def remove(grovy, call):
    import errno
    a = call.args
    p = a["path"]
    folder, name = _split(grovy, p)
    fd = open_dir(grovy, folder)
    try:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as e:
            raise os_error(grovy, p, e)
        t = kind(st.st_mode)
        _guard(grovy, call, p, t == "dir" and a.get("recursive"), "remove")
        removed, failed = 0, []
        try:
            if t != "dir":
                os.unlink(name, dir_fd=fd)   # a link is removed itself, never what it points to
                removed = 1
            elif not a.get("recursive"):
                try:
                    os.rmdir(name, dir_fd=fd)
                except OSError as e:
                    if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        raise grovy.Error("conflict", f"{p}: a folder that isn't empty (recursive removes what is "
                                                      "in it too)", {"empty": False})
                    if e.errno == errno.EBUSY:
                        raise grovy.Error("conflict", f"{p}: a mount point: not removed", {"mount": True})
                    raise
                removed = 1
            else:
                mounts = _mounts_below(p)
                if mounts is None and sys.platform.startswith("linux"):
                    raise grovy.Error("failed", f"{p}: /proc/self/mountinfo can't be read, so where file systems are "
                                                "mounted inside it isn't known: not removed")
                if st.st_dev != os.fstat(fd).st_dev or p in (mounts or ()):
                    raise grovy.Error("conflict", f"{p}: a mount point: not removed", {"mount": True})
                ids = set()
                for m in mounts or ():
                    try:
                        ms = os.stat(m)
                        ids.add((ms.st_dev, ms.st_ino))
                    except OSError:
                        pass
                cfd = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    cst = os.fstat(cfd)
                    if (cst.st_dev, cst.st_ino) != (st.st_dev, st.st_ino):
                        raise grovy.Error("conflict", f"{p}: changed while being opened: call it again")
                    removed, failed = _rmtree(cfd, p, st.st_dev, call.deadline - 3, (mounts or set()) | ids)
                finally:
                    os.close(cfd)
                if not failed:
                    try:
                        os.rmdir(name, dir_fd=fd)
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        failed = [{"path": p, "why": "something was added to it meanwhile"
                                   if e.errno in (errno.ENOTEMPTY, errno.EEXIST) else e.strerror or str(e)}]
        except FileNotFoundError:
            pass   # gone meanwhile: what was asked for is true
        except OSError as e:
            raise os_error(grovy, p, e)
        finally:
            _changed(grovy, p)
        if failed:
            raise grovy.Error("failed", f"{p}: {removed} removed, but {len(failed)} could not be (those, and the "
                                        f"folders holding them, are still there): {failed[0]['path']}: "
                                        f"{failed[0]['why']}",
                              {"removed": removed, "remaining": failed[:REPORT_MAX],
                               "more": max(0, len(failed) - REPORT_MAX)})
        return {"path": p, "type": t, "removed": removed}
    finally:
        os.close(fd)


# ------------------------------------------------------------------ files.find: a tree, a page at a time
FIND_LIMIT = 1000        # entries a page holds by default (at most ENTRIES_MAX)
FIND_SCAN = 200000       # entries one call looks at, at most (a narrow `where` over a huge tree): then it pages
FIND_SLACK = 5.0         # seconds before the call's deadline at which a page ends, whatever it holds
FIND_ASK = 10            # what one grants decision costs against FIND_SCAN (about ten lstats' time)
FIND_AHEAD = 64          # entries of a folder read (lstat, grants, where in one twig call) together, as they are reached


class _Only:
    """A call as grovy.where sees it, with only some of its twig arguments (a filter per folder, a sort per page)."""

    def __init__(self, call, **args):
        self.args, self.caller, self.name = args, call.caller, call.name


class _Frame:
    __slots__ = ("fd", "path", "names", "idx", "checked", "depth", "id", "name", "resume", "ahead")

    def __init__(self, fd, path, names, checked, depth, ident, name):
        self.fd, self.path, self.names, self.idx, self.ahead = fd, path, names, 0, {}
        self.checked, self.depth, self.id, self.name = checked, depth, ident, name
        self.resume = None   # (index, the cursor's components left below that entry): where the page before stopped


def cursor_of(path):
    """A path as `next`: itself when it is UTF-8 text, else "b64:" and its bytes in base64 (a path is absolute, so
    the two never meet): never the escaped form, which another file can have as its real name."""
    import base64
    return path if not _odd(path) else "b64:" + base64.b64encode(os.fsencode(path)).decode()


def path_of_cursor(text):
    import base64
    import binascii
    if text.startswith("b64:"):
        try:
            return os.fsdecode(base64.b64decode(text[4:], validate=True))
        except (binascii.Error, ValueError):
            return None
    return text


class Find:
    """One files.find call: a depth-first walk, each folder's entries in the order of their names' bytes (a
    folder's own entries right after it), from descriptors (no link followed), never into another file system.
    Each page reads the names of the folders on the way down to where the page before stopped (cheap: no lstat),
    and lstats, authorizes and filters only the entries it reaches, each counted against FIND_SCAN and the
    deadline: a page's cost is bounded whatever a folder holds."""

    def __init__(self, grovy, call, args=None):
        a = self.args = call.args if args is None else args
        self.grovy, self.call = grovy, call
        self.root = a["path"]
        self.max_depth = a.get("max_depth")
        self.limit = a.get("limit", FIND_LIMIT)
        self.where = a.get("where")
        self.items, self.skipped, self.more_skipped = [], [], 0
        self.user = call.caller.is_user
        self.own = set() if self.user else set(grovy.own_folders())
        self.end = call.deadline - FIND_SLACK
        self.stack = []
        self.seen = 0
        after = a.get("after")
        self.cursor = None
        if after is not None:
            raw = path_of_cursor(after)
            top = self.root.rstrip("/") + "/"
            parts = raw[len(top):].split("/") if raw is not None and raw.startswith(top) else []
            if not parts or any(x in ("", ".", "..") for x in parts) or "\0" in raw:   # (a .. would leave the tree)
                raise grovy.Error("invalid", f"after: a path under {shown(self.root)} (the `next` of the page before)")
            self.cursor = parts

    def skip(self, path, why):
        if len(self.skipped) < REPORT_MAX:
            self.skipped.append({"path": shown(path), "why": why})
        else:
            self.more_skipped += 1

    def allowed(self, ref, path):
        """(decision, why) of the grants for the caller running files.find on `path`."""
        if self.user:
            return "allow", ""
        self.seen += FIND_ASK
        return self.grovy.authorize(self.call, [(ref, path)])

    @staticmethod
    def names(fd):
        """The names in open folder fd, in the order of their bytes (each a distinct key: no ties)."""
        with os.scandir(fd) as it:
            out = [e.name for e in it]
        out.sort(key=os.fsencode)
        return out

    def open(self, parent, name, path, st, checked, depth):
        """A frame for folder `name` in open folder `parent` (the one lstat'ed as st): None if it can't be."""
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
        except OSError as e:
            self.skip(path, e.strerror or str(e))
            return None
        try:
            ft = os.fstat(fd)
            if (ft.st_dev, ft.st_ino) != (st.st_dev, st.st_ino):
                raise OSError(0, "changed while being read")
            names = self.names(fd)
        except OSError as e:
            os.close(fd)
            self.skip(path, e.strerror or str(e))
            return None
        return _Frame(fd, path, names, checked, depth, (st.st_dev, st.st_ino), name)

    def reopen(self, i):
        """Frame i's descriptor, opened again from the nearest open ancestor without following a link, and checked
        to be the same folder (its fd was closed to keep at most OPEN_MAX open)."""
        j = i
        while self.stack[j].fd is None:
            j -= 1
        fd = self.stack[j].fd
        opened = []
        try:
            for k in range(j + 1, i + 1):
                f = self.stack[k]
                nfd = os.open(f.name, DIR_FLAGS, dir_fd=fd)
                opened.append(nfd)
                st = os.fstat(nfd)
                if (st.st_dev, st.st_ino) != f.id:
                    raise OSError(0, "changed while being read (moved?)")
                fd = nfd
        except OSError:
            for x in opened:
                os.close(x)
            raise
        for x in opened[:-1]:
            os.close(x)
        self.stack[i].fd = fd
        return fd

    def push(self, frame):
        self.stack.append(frame)
        open_ = [f for f in self.stack[1:] if f.fd is not None]
        if len(open_) > OPEN_MAX:
            os.close(open_[0].fd)
            open_[0].fd = None

    def run(self):
        grovy, root = self.grovy, self.root
        fd = open_dir(grovy, root)
        try:
            rst = os.fstat(fd)
            self.dev = rst.st_dev
            mounts = _mounts_below(root)
            self.mounts = set(mounts or ()) - {root}
            d, _ = self.allowed("grovy:tree", root)
            names = self.names(fd)
            self.stack = [_Frame(fd, root, names, d != "allow", 1, (rst.st_dev, rst.st_ino), None)]
            fd = None   # (the frame's now)
            self.seek(self.stack[0], self.cursor)
            return self.walk()
        except OSError as e:
            raise os_error(grovy, root, e)
        finally:
            if fd is not None:
                os.close(fd)
            for f in self.stack:
                if f.fd is not None:
                    os.close(f.fd)
            self.stack = []

    @staticmethod
    def seek(frame, cursor):
        """Resume after `cursor` (the components left of the `after` path, below this frame): skip what is before
        it here, and mark the entry it names (shown already: only its own entries are still to come)."""
        if not cursor:
            return
        import bisect
        keys = [os.fsencode(n) for n in frame.names]
        c = os.fsencode(cursor[0])
        i = bisect.bisect_left(keys, c)
        frame.idx = i
        if i < len(keys) and keys[i] == c:
            frame.resume = (i, cursor[1:])

    def spent(self):
        return self.seen >= FIND_SCAN or time.monotonic() > self.end

    def walk(self):
        last, moved = None, False
        while self.stack:
            f = self.stack[-1]
            if f.idx >= len(f.names):
                if f.fd is not None:
                    os.close(f.fd)
                    f.fd = None
                self.stack.pop()
                continue
            if moved and self.spent():   # (never before one new entry: every page moves on)
                return self.page(last)
            i = f.idx
            name = f.names[i]
            f.idx += 1
            resume = f.resume[1] if f.resume is not None and f.resume[0] == i else None
            if resume is None:   # (going back down to where the page before stopped costs no budget: it must end)
                self.seen += 1
                moved = True
            p = os.path.join(f.path, name)
            last = p
            fd = f.fd if f.fd is not None else self.reopen(len(self.stack) - 1)
            if resume is not None:   # (on the page before: only the way back down to where it stopped)
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if f.checked and self.allowed("grovy:path", p)[0] != "allow":
                    continue
                self.descend(f, fd, name, st, p, resume)
                continue
            if i not in f.ahead:
                self.read_ahead(f, fd, i)
            st, e, keep = f.ahead.pop(i)
            if st is None:
                continue
            if keep and self.take(e, st, fd, name, p):
                return self.page(last)   # (its own entries, if a folder: on the next page)
            self.descend(f, fd, name, st, p, None)
        return self.page(None)

    def take(self, e, st, fd, name, p):
        """An entry `where` kept (lstat'ed as st, `name` in open folder fd, real path p): True ends the page after
        it. files.find lists it; a subclass may do something else with it (search it, count it)."""
        self.items.append(e)
        return len(self.items) >= self.limit

    def read_ahead(self, f, fd, i):
        """Entries i.. of frame f, up to FIND_AHEAD (never the resumed one): each lstat'ed, asked of the grants in a
        folder that holds a rule (refused: left out, and said), and the rest given to `where` in one twig call, on
        the caller's budget. f.ahead[j] = (stat or None, entry, kept)."""
        todo = []
        for j in range(i, min(len(f.names), i + FIND_AHEAD)):
            if f.resume is not None and f.resume[0] == j:
                break
            name = f.names[j]
            p = os.path.join(f.path, name)
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                f.ahead[j] = (None, None, False)
                continue
            except OSError as e:
                self.skip(p, e.strerror or str(e))
                f.ahead[j] = (None, None, False)
                continue
            if f.checked:   # a folder the grants say something about below: each entry asked on its own
                d, why = self.allowed("grovy:path", p)
                if d != "allow":
                    self.skip(p, f"the grants {'ask about' if d == 'ask' else 'refuse'} it ({why})"
                                 + (": list it on its own (files list), where you can be asked" if d == "ask" else ""))
                    f.ahead[j] = (None, None, False)
                    continue
            target = None
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.readlink(name, dir_fd=fd)
                except OSError:
                    target = None
            e = entry(p, st, target)
            f.ahead[j] = (st, e, True)
            todo.append((j, e))
        if self.where is not None and todo:
            kept = {id(z) for z in self.grovy.where(_Only(self.call, where=self.where), [e for _, e in todo],
                                                    label=lambda z: z["path"])}
            for j, e in todo:
                if id(e) not in kept:
                    f.ahead[j] = (f.ahead[j][0], e, False)
        if i not in f.ahead:
            f.ahead[i] = (None, None, False)

    def descend(self, f, fd, name, st, p, resume):
        """Go into entry `name` (a folder, lstat'ed as st) of frame f, unless it is too deep, another file system,
        grovy's own, or the grants say something about it as a whole and it isn't allowed: each said (but too
        deep)."""
        if not stat.S_ISDIR(st.st_mode):
            return False
        if self.max_depth is not None and f.depth >= self.max_depth:
            return False
        if st.st_dev != self.dev or p in self.mounts:
            if resume is None:
                self.skip(p, "a mount point: not crossed")
            return False
        if (st.st_dev, st.st_ino) in self.own:
            if resume is None:
                self.skip(p, "grovy's own folder: not read for anyone but you")
            return False
        checked = False
        if f.checked:
            d, _ = self.allowed("grovy:tree", p)
            checked = d != "allow"
        child = self.open(fd, name, p, st, checked, f.depth + 1)
        if child is None:
            return False
        self.push(child)
        if resume:
            self.seek(child, resume)
        return True

    def page(self, nxt):
        out = {"items": self.items, "next": cursor_of(nxt) if nxt is not None else None, "skipped": self.skipped}
        if self.more_skipped:
            out["skipped_more"] = self.more_skipped
        sort_by = self.args.get("sort_by")
        if sort_by is not None:
            if nxt is not None:
                raise self.grovy.Error("invalid", "sort_by sorts a whole result, and this one is more than a page "
                                                  f"(limit {self.limit}): narrow it (where, max_depth), raise limit, "
                                                  "or sort the pages yourself", {"next": out["next"]})
            out["items"] = self.grovy.where(_Only(self.call, sort_by=sort_by), self.items,
                                            label=lambda z: z["path"])
        return out


# ------------------------------------------------------------------ reading files: the utilities below share these
READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
SNIFF = 8000          # bytes looked at for a NUL: a file with one there is binary (as grep and diff tell)
BLOCK = 1 << 20       # bytes read at once


def open_file(grovy, path, dir_fd=None, name=None, st=None):
    """(descriptor, fstat) of regular file `path`: canonical, or `name` in open folder dir_fd (lstat'ed as st), checked
    to be that very file (no symlink swapped in since). Not a regular file: invalid, never opened (a device or a fifo
    could block, or act on being opened). The caller closes it."""
    import errno
    if st is None:
        try:
            st = os.stat(path) if dir_fd is None else os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as e:
            raise os_error(grovy, path, e)
    if not stat.S_ISREG(st.st_mode):
        raise grovy.Error("invalid", f"{shown(path)}: not a regular file (a {kind(st.st_mode)})")
    try:
        fd = os.open(path if dir_fd is None else name, READ_FLAGS, dir_fd=dir_fd)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise grovy.Error("conflict", f"{shown(path)}: changed while being opened (a symlink?): call it again")
        raise os_error(grovy, path, e)
    ft = os.fstat(fd)
    if (ft.st_dev, ft.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(ft.st_mode) or (
            dir_fd is None and not _opened_as(fd, path)):
        os.close(fd)
        raise grovy.Error("conflict", f"{shown(path)}: changed while being opened: call it again")
    return fd, ft


def read_all(fd, limit):
    """At most limit + 1 bytes of open file fd, from its start (one more than limit: it is bigger), as a bytearray
    sized from the file's size and read into in place: a big file is held once, never as blocks joined."""
    want = limit + 1
    out = bytearray(min(want, os.fstat(fd).st_size + 1))
    n = 0
    while n < want:
        if n == len(out):   # (it grew since)
            out.extend(bytes(min(BLOCK, want - n)))
        if hasattr(os, "preadv"):
            with memoryview(out) as mv, mv[n:n + BLOCK] as part:
                k = os.preadv(fd, [part], n)
        else:
            b = os.pread(fd, min(BLOCK, len(out) - n), n)
            out[n:n + len(b)] = b
            k = len(b)
        if not k:
            break
        n += k
    del out[n:]
    return out


def _child(mode, payload, timeout):
    """Run this file as a child process (`python3 -I files.py --MODE`), give it `payload` (bytes) and return what it
    prints, or None if it isn't done in `timeout` seconds (it is killed: work Python can't interrupt, a regular
    expression that backtracks or a diff of very different files, never outlives the call)."""
    import subprocess
    try:
        r = subprocess.run([sys.executable, "-I", "-S", os.path.abspath(__file__), "--" + mode], input=payload,
                           capture_output=True, timeout=max(0.1, timeout))
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        last = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
        raise RuntimeError(last[0] if last else "it failed")
    return r.stdout


# ------------------------------------------------------------------ files.line.find: lines that match, a page at a time
SEARCH_LIMIT = 200          # matching lines a page holds by default
SEARCH_SIZE = 16 << 20      # bytes a file may have to be searched (max_size's default)
SEARCH_SIZE_MAX = 256 << 20
LINE_MAX = 65536            # characters of one line a regular expression is tried on (long_lines counts the others)
SHOW = 400                  # characters of a matching line given, around the match
FILE_TIME = 10.0            # seconds a regular expression may take on one file: past it the file is skipped, said
PATTERN_MAX = 1000


def _excerpt(text, ls, le, i):
    """Line text[ls:le] for a person, around position i: at most SHOW characters (… where it is cut), its odd bytes
    as \\xNN."""
    if le > ls and text[le - 1] == "\r":
        le -= 1
    if le - ls <= SHOW:
        return shown(text[ls:le])
    a = max(ls, min(i - SHOW // 4, le - SHOW))
    b = min(le, a + SHOW)
    return ("…" if a > ls else "") + shown(text[a:b]) + ("…" if b < le else "")


def scan(rx, data, start, want):
    """Lines of `data` (bytes) after line `start` that compiled regular expression `rx` matches, each tried on its
    own (its first LINE_MAX characters): ([(line, column, text)], at most want; how many lines were longer)."""
    text = data.decode("utf-8", "surrogateescape")
    out, longs = [], 0
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for n in range(start, len(lines)):
        s = lines[n]
        if len(s) > LINE_MAX:
            longs += 1
            s = s[:LINE_MAX]
        m = rx.search(s)
        if m is not None:
            out.append((n + 1, m.start() + 1, _excerpt(lines[n], 0, len(lines[n]), m.start())))
            if len(out) >= want:
                break
    return out, longs


def scan_literal(rx, plen, blocks, start, want):
    """Lines after line `start` holding literal `rx` (compiled; plen characters, no newline) in the text of `blocks`
    (bytes, in order): [(line, column, text)], at most want, the first match of a line only. The blocks are decoded
    and searched as they come, and only a window of the text is kept (what is still undecided, and up to SHOW
    characters before it for an excerpt): memory is a block's, whatever the file or its longest line holds."""
    import codecs
    dec = codecs.getincrementaldecoder("utf-8")("surrogateescape")
    out, it = [], iter(blocks)
    buf, pos = "", 0          # the window, and where in it the search goes on
    line, col0 = 1, 0         # the line buf[0] is on, and the characters of that line before buf[0]
    skipping = False          # dropping the rest of a line that had a match, as it comes
    while len(out) < want:
        b = next(it, None)
        eof = b is None
        buf += dec.decode(b"" if eof else b, final=eof)
        if skipping:
            nl = buf.find("\n")
            if nl < 0:
                buf = ""
                if eof:
                    break
                continue
            buf, pos, line, col0, skipping = buf[nl + 1:], 0, line + 1, 0, False
        # A match that starts before limit is whole, with the context its excerpt shows: decided now.
        limit = len(buf) if eof else len(buf) - plen - SHOW   # (and a \r its excerpt may drop)
        at, line_at = 0, line
        while len(out) < want and pos < limit:
            m = rx.search(buf, pos)
            if m is None or m.start() >= limit:
                pos = max(pos, limit) if m is None else m.start()
                break
            i = m.start()
            line_at += buf.count("\n", at, i)
            at = i
            ls = buf.rfind("\n", 0, i) + 1
            le = buf.find("\n", i)
            if line_at > start:
                out.append((line_at, i - ls + 1 + (col0 if ls == 0 else 0),
                            _excerpt(buf, ls, len(buf) if le < 0 else le, i)))
            if le < 0:
                skipping = True
                break
            pos = le + 1
        if eof or len(out) >= want:
            break
        if skipping:
            buf, pos, line = "", 0, line_at
            continue
        ls = buf.rfind("\n", 0, pos) + 1   # keep from pos's line start, or SHOW characters of a long line
        cut = ls if pos - ls <= SHOW else pos - SHOW
        col0 = cut - ls if ls > 0 else col0 + cut
        line += buf.count("\n", 0, cut)
        buf, pos = buf[cut:], pos - cut
    return out


def _search_worker():
    """The child that runs a regular expression (`files.py --search`): a header line {pattern, flags}, then files,
    each 24 bytes (start, want, length) and its bytes; one JSON line back for each."""
    import json
    import struct
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    hdr = json.loads(inp.readline())
    rx = re.compile(hdr["pattern"], hdr["flags"])
    while True:
        h = inp.read(24)
        if len(h) < 24:
            return
        start, want, n = struct.unpack("<QQQ", h)
        got, longs = scan(rx, inp.read(n), start, want)
        out.write(json.dumps({"m": got, "long": longs}).encode() + b"\n")
        out.flush()


class Search(Find):
    """One files.line.find call: the walk of files.find (same order, grants, mounts, budget, where on entries), each
    regular file it keeps searched. A literal is searched here (linear); a regular expression in a child process
    (Python's re backtracks, and nothing in-process can stop it), killed past FILE_TIME on one file."""

    def __init__(self, grovy, call):
        a = dict(call.args)
        self.partial = None   # (path, line): the page before stopped inside this file, after this line
        after = a.get("after")
        m = re.fullmatch(r"(\d{1,12}):(.+)", after, re.S) if isinstance(after, str) else None
        if m:
            raw = path_of_cursor(m.group(2))
            if raw is None:
                raise grovy.Error("invalid", "after: the `next` of the page before")
            self.partial = (raw, int(m.group(1)))
            a["after"] = m.group(2)
            if raw == a["path"]:
                a.pop("after")
        super().__init__(grovy, call, a)
        self.limit = a.get("limit", SEARCH_LIMIT)
        self.max_size = a.get("max_size", SEARCH_SIZE)
        self.pattern, self.regex = a["query"], a.get("regex", False)
        self.flags = re.IGNORECASE if a.get("ignore_case") else 0
        if not self.regex and "\n" in self.pattern:
            raise grovy.Error("invalid", "query: one line (a match is within a line)")
        try:
            self.rx = re.compile(self.pattern if self.regex else re.escape(self.pattern), self.flags)
        except (re.error, RecursionError, OverflowError) as e:
            raise grovy.Error("invalid", f"query: not a regular expression Python reads ({e})")
        self.stop = None      # the `next` of a page that ends inside a file
        self.binary, self.long_lines, self.files = 0, 0, 0
        self.worker = None

    def run(self):
        try:
            try:
                st = os.stat(self.root)
            except OSError as e:
                raise os_error(self.grovy, self.root, e)
            if not stat.S_ISDIR(st.st_mode):
                return self.one(st)
            if self.partial is not None and self.resume():
                return self.page(None)
            return super().run()
        finally:
            self.close()

    def one(self, st):
        """The path is a file: that file alone (if `where` keeps it)."""
        start = 0
        if self.partial is not None:
            if self.partial[0] != self.root:
                raise self.grovy.Error("invalid", f"after: the `next` of a page of {shown(self.root)}")
            start = self.partial[1]
        if not stat.S_ISREG(st.st_mode):
            raise self.grovy.Error("invalid", f"{shown(self.root)}: not a file or a folder")
        if self.where is not None and not self.grovy.where(_Only(self.call, where=self.where),
                                                           [entry(self.root, os.lstat(self.root))]):
            return self.page(None)
        fd, _ = open_file(self.grovy, self.root)
        self.search(fd, self.root, start)
        return self.page(None)

    def resume(self):
        """The rest of the file the page before stopped in (after its line), reached from the root without following
        a link, as the walk would (grants, grovy's own folders, one file system). True if the page is full."""
        g, (_, line) = self.grovy, self.partial
        rel = self.cursor   # (checked by Find: the components below the root, none of them "", "." or "..")
        if not rel:
            raise g.Error("invalid", f"after: a file under {shown(self.root)} (the `next` of the page before)")
        top = self.root.rstrip("/")
        path = top + "/" + "/".join(rel)   # (canonical: the root is, and so is every component)
        if self.max_depth is not None and len(rel) > self.max_depth:
            raise g.Error("invalid", "after: not a page of this search (deeper than max_depth)")
        if not self.user:   # every folder on the way and the file, as the walk would have asked of them
            ways = [top + "/" + "/".join(rel[:k]) for k in range(1, len(rel) + 1)]
            d, why = g.authorize(self.call, [("grovy:path", p) for p in ways])
            if d != "allow" or any(g.protected(p) for p in ways):
                raise g.Error("denied", f"{shown(path)}: the grants don't allow {self.call.name} on it")
        mounts = set(_mounts_below(self.root) or ()) - {self.root}
        fd = open_dir(g, self.root)
        dev = os.fstat(fd).st_dev
        try:
            for k, part in enumerate(rel[:-1]):
                nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
                ft = os.fstat(fd)
                if ft.st_dev != dev or top + "/" + "/".join(rel[:k + 1]) in mounts or (
                        not self.user and (ft.st_dev, ft.st_ino) in self.own):
                    raise g.Error("invalid", "after: not a page of this search (another file system?)")
            st = os.stat(rel[-1], dir_fd=fd, follow_symlinks=False)
            if self.where is not None and not g.where(_Only(self.call, where=self.where), [entry(path, st)]):
                return False   # (not a file this search keeps: the walk goes on after it)
            ffd, _ = open_file(g, path, fd, rel[-1], st)
        except OSError as e:
            raise os_error(g, path, e)
        finally:
            os.close(fd)
        return self.search(ffd, path, line)

    def take(self, e, st, fd, name, p):
        if not stat.S_ISREG(st.st_mode):
            return False
        try:
            ffd, _ = open_file(self.grovy, p, fd, name, st)
        except self.grovy.Error as err:
            self.skip(p, err.message)
            return False
        return self.search(ffd, p, 0)

    def search(self, fd, p, start):
        """Search open file fd (closed here) after line `start`: True when the page is full."""
        try:
            return self._search(fd, p, start)
        except OSError as e:
            self.skip(p, e.strerror or str(e))
            return False
        finally:
            os.close(fd)

    def _search(self, fd, p, start):
        size = os.fstat(fd).st_size
        if size > self.max_size:
            self.skip(p, f"{size} bytes, over max_size ({self.max_size}): not searched")
            return False
        head = os.pread(fd, min(BLOCK, self.max_size), 0)
        if b"\0" in head[:SNIFF]:
            self.seen += len(head) >> 12
            self.binary += 1
            return False
        want = self.limit - len(self.items) + 1   # one more than the page holds: is there more in this file?
        if self.regex:   # (the child needs it all at once: held once here, at most max_size)
            data = read_all(fd, self.max_size - 1)
            self.seen += len(data) >> 12   # (4 KB read costs what an entry does)
            self.files += 1
            left = self.end - time.monotonic()
            got = self.ask_worker(data, start, want, min(FILE_TIME, max(0.1, left)))
            if got is None:
                if left < FILE_TIME and self.partial != (p, start):
                    # The page's time ran out, not the file's: this file again, on the next page. Unless this page
                    # began right there (it made no progress): then the call never has the time, and the file is
                    # skipped, said, rather than a `next` that never moves on.
                    self.files -= 1
                    self.stop = f"{start}:{cursor_of(p)}"
                    return True
                took = FILE_TIME if left >= FILE_TIME else max(0.1, left)
                self.skip(p, f"the pattern took over {took:.3g} s on it (one that backtracks, such as (a+)+$?"
                             + (", or the call's time was short" if took < FILE_TIME else "") + "): not searched"
                             + (" past line " + str(start) if start else ""))
                return False
            matches, longs = got
        else:   # a literal: read and searched a block at a time, never the whole file held (memory: a block's)
            got = [0]

            def blocks():
                b, n = head, 0
                while b:
                    n += len(b)
                    got[0] = n
                    yield b
                    if n >= self.max_size:
                        return
                    b = os.pread(fd, min(BLOCK, self.max_size - n), n)
            matches, longs = scan_literal(self.rx, len(self.pattern), blocks(), start, want), 0
            self.seen += got[0] >> 12
            self.files += 1
        self.long_lines += longs
        extra = {"raw_path": _b64(p)} if _odd(p) else {}
        for line, col, text in matches[:want - 1]:
            self.items.append({"kind": "line", "path": shown(p), "line": line, "column": col, "text": text, **extra,
                               "open": {"cmd": "files.get", "args": {"path": p}}})
        if len(matches) >= want:   # more in this file than the page holds: the next page goes on after the last
            self.stop = f"{matches[want - 2][0]}:{cursor_of(p)}"
            return True
        return len(self.items) >= self.limit

    def ask_worker(self, data, start, want, timeout):
        """([(line, column, text)], long lines) from the child, or None if it took more than timeout (killed)."""
        import json
        import select
        import struct
        import subprocess
        if self.worker is None:
            self.worker = subprocess.Popen([sys.executable, "-I", "-S", os.path.abspath(__file__), "--search"],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, bufsize=0)
            self.worker.stdin.write(json.dumps({"pattern": self.pattern, "flags": int(self.flags)}).encode() + b"\n")
        w = self.worker
        end = time.monotonic() + timeout
        try:
            for part in (struct.pack("<QQQ", start, want, len(data)), data):   # (never joined: a copy)
                with memoryview(part) as view:
                    while view:   # (a raw pipe may take part of it at once)
                        view = view[w.stdin.write(view):]
            buf, fd = b"", w.stdout.fileno()
            while not buf.endswith(b"\n"):
                left = end - time.monotonic()
                if left <= 0:
                    self.close(kill=True)
                    return None
                if select.select([fd], [], [], left)[0]:
                    chunk = os.read(fd, 1 << 16)
                    if not chunk:
                        raise OSError("the search process ended")
                    buf += chunk
            got = json.loads(buf)
            return [tuple(m) for m in got["m"]], got["long"]
        except (OSError, ValueError) as e:
            self.close(kill=True)
            raise self.grovy.Error("failed", f"searching {shown(self.root)} failed: {e}")

    def close(self, kill=False):
        w, self.worker = self.worker, None
        if w is None:
            return
        try:
            if not kill:
                w.stdin.close()   # (it ends on its own)
                w.wait(timeout=1)
        except Exception:
            kill = True
        if kill:
            w.kill()
            w.wait()
        for f in (w.stdin, w.stdout):
            try:
                f.close()
            except OSError:
                pass

    def page(self, nxt):
        out = {"items": self.items,
               "next": self.stop if self.stop is not None else cursor_of(nxt) if nxt is not None else None,
               "skipped": self.skipped, "files": self.files, "binary": self.binary, "long_lines": self.long_lines}
        if self.more_skipped:
            out["skipped_more"] = self.more_skipped
        return out


# ------------------------------------------------------------------ files.hash: a file's digest
GRANT_EVERY = 1.0   # seconds between two checks, in a hash or usage job, that its caller's authority still holds
ALGORITHMS = ("sha256", "sha1", "sha512", "md5", "blake2b")
HASH_SYNC = 1 << 30   # bytes files.hash.get reads within its call; more is files.hash.new's (a job)


def hash_file(grovy, path, algorithm, tick=None):
    """(hex digest, size) of regular file `path`; tick(bytes so far, size) after each block (it may raise, to stop).
    The file changing while it is read is a conflict, never a digest of bytes it never held at once."""
    import hashlib
    fd, st = open_file(grovy, path)
    try:
        h = hashlib.new(algorithm, usedforsecurity=False)
        n = 0
        while True:
            b = os.read(fd, BLOCK)
            if not b:
                break
            h.update(b)
            n += len(b)
            if tick is not None:
                tick(n, st.st_size)
        ft = os.fstat(fd)
    finally:
        os.close(fd)
    if (ft.st_size, ft.st_mtime_ns, ft.st_ctime_ns) != (st.st_size, st.st_mtime_ns, st.st_ctime_ns) or n != st.st_size:
        raise grovy.Error("conflict", f"{shown(path)} changed while it was read: hash it again")
    return h.hexdigest(), n


def check_expect(grovy, a):
    """The expected digest, lowercase, checked to be one of this algorithm (or None)."""
    import hashlib
    e = a.get("expect")
    if e is None:
        return None
    e = e.strip().lower()
    n = hashlib.new(a["algorithm"], usedforsecurity=False).digest_size * 2
    if not re.fullmatch(r"[0-9a-f]+", e) or len(e) != n:
        raise grovy.Error("invalid", f"expect: a {a['algorithm']} digest is {n} hexadecimal digits")
    return e


def hash_result(path, algorithm, digest, size, expect):
    out = {"path": shown(path), "algorithm": algorithm, "digest": digest, "size": size}
    if expect is not None:
        out["expected"], out["match"] = expect, digest == expect
    return out


# ------------------------------------------------------------------ files.usage: what a tree holds (du)
CHILDREN_MAX = 1000   # children a usage lists (the biggest); children_more counts the rest


def _blocks(st):
    return st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size


class Usage(Find):
    """One page of a usage walk: the walk of files.find (no link followed, one file system, grovy's own folders
    skipped for anyone but you), every entry counted in `acc` instead of listed. trusted: the grants were asked about
    the whole tree up front (a job's: its call is gone), so not again for each folder."""

    def __init__(self, grovy, call, acc, after=None, trusted=False, end=None):
        super().__init__(grovy, call, {"path": acc["root"], **({"after": after} if after else {})})
        self.acc, self.trusted = acc, trusted
        if end is not None:
            self.end = end

    def allowed(self, ref, path):
        if self.trusted:
            return "allow", ""
        return super().allowed(ref, path)

    def take(self, e, st, fd, name, p):
        a = self.acc
        t = kind(st.st_mode)
        a[t + "s" if t != "other" else "other"] += 1
        top = p[len(a["root"].rstrip("/")) + 1:].split("/", 1)[0]
        c = a["children"].get(top)
        if c is None:   # (depth first: a child comes before what is inside it)
            c = a["children"][top] = {"name": shown(top), "path": shown(os.path.join(a["root"], top)), "type": t,
                                      "bytes": 0, "disk": 0, "entries": 0}
        c["entries"] += 1
        a["n"] += 1
        if a["n"] % 4096 == 0 and a.get("tick"):
            a["tick"](a)
        if t != "dir" and st.st_nlink > 1:   # a file with several names: counted once (as du does)
            if (st.st_dev, st.st_ino) in a["seen"]:
                return False
            a["seen"].add((st.st_dev, st.st_ino))
        size, disk = (st.st_size if t != "dir" else 0), _blocks(st)
        a["bytes"] += size
        a["disk"] += disk
        c["bytes"] += size
        c["disk"] += disk
        return False


def usage(grovy, call, root, until, trusted=False, tick=None):
    """The usage of `root` (a file or a folder), or None if `until` (monotonic) passed first."""
    try:
        st = os.lstat(root)
    except OSError as e:
        raise os_error(grovy, root, e)
    acc = {"root": root, "bytes": 0, "disk": 0, "files": 0, "dirs": 0, "links": 0, "other": 0, "children": {},
           "seen": set(), "skipped": [], "skipped_more": 0, "n": 0, "tick": tick}
    t = kind(st.st_mode)
    acc["disk"] = _blocks(st)
    if t != "dir":
        acc["bytes"] = st.st_size
        acc[t + "s" if t != "other" else "other"] = 1
    else:
        after = None
        while True:
            w = Usage(grovy, call, acc, after, trusted, until if tick is None else min(until, time.monotonic() + 5))
            got = w.run()
            for s in got["skipped"]:
                if len(acc["skipped"]) < REPORT_MAX:
                    acc["skipped"].append(s)
                else:
                    acc["skipped_more"] += 1
            acc["skipped_more"] += got.get("skipped_more", 0)
            if got["next"] is None:
                break
            after = got["next"]
            if tick is not None:
                tick(acc)
            if time.monotonic() >= until:
                return None
    kids = sorted(acc["children"].values(), key=lambda c: (-c["disk"], c["name"]))
    out = {"path": shown(root), "type": t, "bytes": acc["bytes"], "disk": acc["disk"], "files": acc["files"],
           "dirs": acc["dirs"], "links": acc["links"], "other": acc["other"], "children": kids[:CHILDREN_MAX],
           "skipped": acc["skipped"]}
    if len(kids) > CHILDREN_MAX:
        out["children_more"] = len(kids) - CHILDREN_MAX
    if acc["skipped_more"]:
        out["skipped_more"] = acc["skipped_more"]
    return out


class _JobCaller:
    def __init__(self, is_user):
        self.is_user = is_user


class _JobCall:
    """What the walk needs of a call, in a job (its call is gone; the grants were asked when it was made)."""

    def __init__(self, owner, name, args):
        self.caller, self.name, self.args, self.deadline = _JobCaller(owner == "user"), name, args, float("inf")


# ------------------------------------------------------------------ files.diff.get: two text files, unified
DIFF_MAX = 8 << 20    # bytes each file may have
DIFF_OUT = 1 << 20    # characters of diff given (truncated past it: the counts are whole)


def _lines(data):
    """Text lines, each with its newline (a last line without one says so, as diff does)."""
    text = data.decode("utf-8", "surrogateescape")
    out = [x + "\n" for x in text.split("\n")]
    if out[-1] == "\n":
        out.pop()
    else:
        out[-1] = out[-1][:-1] + "\n\\ No newline at end of file\n"
    return out


def _diff_worker():
    """The child that runs difflib (`files.py --diff`): JSON {a, b, from, to, context} in, JSON out."""
    import difflib
    import json
    a = json.loads(sys.stdin.buffer.read())
    parts, n, added, removed, cut = [], 0, 0, 0, False
    for k, line in enumerate(difflib.unified_diff(a["a"], a["b"], a["from"], a["to"], n=a["context"])):
        if k < 2:   # (the --- and +++ header: a changed line can begin with ++ or -- too)
            pass
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
        if not line.endswith("\n"):
            line += "\n"
        if n + len(line) <= DIFF_OUT:
            parts.append(line)
            n += len(line)
        else:
            cut = True
    text = "".join(parts).encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    sys.stdout.write(json.dumps({"diff": text, "added": added, "removed": removed, "truncated": cut}))


# ------------------------------------------------------------------ files.set: permissions and times
def parse_mode(grovy, spec, cur, is_dir):
    """chmod's MODE, as GNU chmod reads it: octal (644, 0755) or symbolic (+x, u+x,go-w, a=r, g+s, g=u), applied in
    order to the entry's mode now (X looks at the mode as the changes before it left it). With no who (+x, =r), the
    umask's bits are left out of what is set. A folder keeps its set-user/group-ID bits unless the mode names them
    (s, or octal of 5 digits, 00755), as GNU chmod."""
    def bad():
        return grovy.Error("invalid", f"mode: {spec!r} is neither octal (644) nor symbolic (u+x,go-w)")
    changes = []   # (op, affected, value, mentioned, flag), as gnulib's modechange.c
    if re.fullmatch(r"[0-7]{1,5}", spec):
        v = int(spec, 8)
        if v > 0o7777:
            raise bad()
        changes.append(("=", 0o7777, v, (v & 0o6000) | 0o1777 if len(spec) < 5 else 0o7777, None))
    else:
        affects = {"u": 0o4700, "g": 0o2070, "o": 0o1007, "a": 0o7777}
        perm = {"r": 0o444, "w": 0o222, "x": 0o111, "X": 0, "s": 0o6000, "t": 0o1000}
        for clause in spec.split(","):
            m = re.fullmatch(r"([ugoa]*)((?:[-+=](?:[ugo]|[rwxXst]*))+)", clause)
            if not m:
                raise bad()
            affected = 0
            for w in m.group(1):
                affected |= affects[w]
            for op, perms in re.findall(r"([-+=])([ugo]|[rwxXst]*)", m.group(2)):
                if perms in ("u", "g", "o"):   # g=u: the bits another has now
                    value, flag = {"u": 0o700, "g": 0o070, "o": 0o007}[perms], "copy"
                else:
                    value, flag = 0, ("X" if "X" in perms else None)
                    for c in perms:
                        value |= perm[c]
                changes.append((op, affected, value, affected & value if affected else value, flag))
    umask = _umask()
    mode = cur & 0o7777
    for op, affected, value, mentioned, flag in changes:
        omit = (0o6000 if is_dir else 0) & ~mentioned   # a folder's set-id bits the mode doesn't name: kept
        if flag == "copy":
            value &= mode
            value |= ((0o444 if value & 0o444 else 0) | (0o222 if value & 0o222 else 0)
                      | (0o111 if value & 0o111 else 0))
        elif flag == "X" and (mode & 0o111 or is_dir):
            value |= 0o111
        value &= (affected if affected else ~umask & 0o7777) & ~omit
        if op == "=":
            kept = (~affected & 0o7777 if affected else 0) | omit
            mode = (mode & kept) | value
        elif op == "+":
            mode |= value
        else:
            mode &= ~value
    return mode & 0o7777


def set_(grovy, call):
    import errno
    a = call.args
    p = a["path"]
    if not any(k in a for k in ("mode", "mtime", "atime")):
        raise grovy.Error("invalid", "nothing to set: mode, mtime or atime")
    folder, name = _split(grovy, p)
    fd = open_dir(grovy, folder)
    try:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as e:
            raise os_error(grovy, p, e)
        if "mode" in a:
            if stat.S_ISLNK(st.st_mode):
                raise grovy.Error("invalid", f"{shown(p)}: a link has no permissions of its own: set its target's")
            new = parse_mode(grovy, a["mode"], stat.S_IMODE(st.st_mode), stat.S_ISDIR(st.st_mode))
            try:
                try:
                    os.chmod(name, new, dir_fd=fd, follow_symlinks=False)
                except (NotImplementedError, ValueError):   # no fchmodat(AT_SYMLINK_NOFOLLOW): through the file itself
                    try:
                        efd = os.open(name, READ_FLAGS, dir_fd=fd)
                    except OSError as e:
                        if e.errno == errno.ELOOP:
                            raise grovy.Error("conflict", f"{shown(p)}: changed meanwhile (a link now?): call it again")
                        raise
                    try:
                        ft = os.fstat(efd)
                        if (ft.st_dev, ft.st_ino) != (st.st_dev, st.st_ino):
                            raise grovy.Error("conflict", f"{shown(p)}: changed meanwhile: call it again")
                        os.fchmod(efd, new)
                    finally:
                        os.close(efd)
            except OSError as e:
                raise os_error(grovy, p, e)
        if "mtime" in a or "atime" in a:
            now = time.time_ns()

            def ns(v, old):
                return old if v is None else now if v == "now" else int(round(v * 1e9))
            try:
                os.utime(name, ns=(ns(a.get("atime"), st.st_atime_ns), ns(a.get("mtime"), st.st_mtime_ns)),
                         dir_fd=fd, follow_symlinks=False)
            except OSError as e:
                raise os_error(grovy, p, e)
        _changed(grovy, p)
        try:
            return _entry_at(fd, name, p)
        except OSError as e:
            raise os_error(grovy, p, e)
    finally:
        os.close(fd)


# ------------------------------------------------------------------ part of a file (files.get head, tail, offset)
def span(grovy, call, path, deadline):
    """(offset, length, identity) of the part of file `path` files.get was asked for, or None for all of it.
    identity: (dev, ino, size, mtime_ns, ctime_ns) of the file head/tail counted lines in (stream.new serves that
    file only, unchanged: never the range of one applied to another put there since), else None."""
    a = call.args
    lines = [k for k in ("head", "tail") if k in a]
    if len(lines) > 1 or (lines and ("offset" in a or "length" in a)):
        raise grovy.Error("invalid", "one of head, tail, or offset/length")
    if not lines:
        if "offset" not in a and "length" not in a:
            return None
        return a.get("offset", 0), a.get("length", 1 << 62), None
    n = a[lines[0]]
    fd, st = open_file(grovy, path)
    ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    try:
        return _span(grovy, fd, st, path, lines[0], n, deadline) + (ident,)
    except OSError as e:
        raise os_error(grovy, path, e)
    finally:
        os.close(fd)


def _span(grovy, fd, st, path, which, n, deadline):
    """(offset, length) of the last (tail) or first (head) n lines of open file fd (fstat'ed as st)."""
    size = st.st_size
    if n == 0:
        return (0, 0) if which == "head" else (size, 0)
    if which == "head":
        pos, count = 0, 0
        while True:
            if time.monotonic() > deadline:
                raise grovy.Error("unavailable", f"{shown(path)}: {n} lines not found in time ({pos} bytes "
                                                 "read): ask for bytes (offset, length)")
            b = os.pread(fd, BLOCK, pos)
            if not b:
                return 0, pos
            c = b.count(b"\n")
            if count + c < n:
                count, pos = count + c, pos + len(b)
                continue
            i = -1
            for _ in range(n - count):
                i = b.index(b"\n", i + 1)
            return 0, pos + i + 1
    end = size - 1 if size and os.pread(fd, 1, size - 1) == b"\n" else size   # (a last newline ends a line)
    pos, found = end, 0
    while pos > 0:
        if time.monotonic() > deadline:
            raise grovy.Error("unavailable", f"{shown(path)}: {n} lines not found in time ({size - pos} bytes "
                                             "read): ask for bytes (offset, length)")
        start = max(0, pos - BLOCK)
        b = os.pread(fd, pos - start, start)
        i = len(b)
        while True:
            i = b.rfind(b"\n", 0, i)
            if i < 0:
                break
            found += 1
            if found == n:
                return start + i + 1, size - (start + i + 1)
        pos = start
    return 0, size


SEARCH_DEPTH = 5   # how deep search.find looks for files by name (files.find's max_depth)


def search_args(q):
    """search.find's files by name (docs/DESIGN.md, "Search"): every word of the query in the name, below q.path,
    else where the CLI runs, else (you, on the phone) your home folder; else nothing to ask."""
    root = q.path or q.cwd or (os.path.expanduser("~") if q.is_user else None)
    if root is None:
        return None
    where = " && ".join("_.name.lower().contains(%s)" % json.dumps(w) for w in q.words) or "true"
    return {"path": root, "where": where, "limit": max(1, min(q.want, ENTRIES_MAX)), "max_depth": SEARCH_DEPTH}


def search_hits(result, q):
    hits = []
    for e in result.get("items") or []:
        folder = e.get("type") == "dir"
        hits.append({"kind": "file", "title": e["name"], "id": "file:" + e["path"],
                     "score": q.match(e["name"]) * (0.95 if folder else 1.0),
                     "snippet": e["path"] + (" (folder)" if folder else ""),
                     "data": {"path": e["path"], "type": e.get("type")},
                     "actions": [{"label": "list" if folder else "get", "cmd": "files.list" if folder else "files.get",
                                  "args": {"path": e["path"]}}]})
    return {"hits": hits, "more": result.get("next") is not None}


def text_search_args(q):
    """search.find's file contents (files.line.find): the query as literal text, case-insensitive, below q.path or
    where the CLI runs, never a guessed folder (no home-wide grep for the phone: give path), SEARCH_DEPTH deep."""
    root = q.path or q.cwd
    if root is None or not q.text.strip():
        return None
    return {"query": q.text.strip(), "path": root, "ignore_case": True, "max_depth": SEARCH_DEPTH,
            "limit": max(1, min(q.want, ENTRIES_MAX))}


def text_search_hits(result, q):
    hits = []
    for m in result.get("items") or []:
        hits.append({"kind": "text", "title": f"{os.path.basename(m['path'])}:{m['line']}", "id": f"text:{m['path']}:{m['line']}",
                     "score": 0.8 * (q.match(m["text"]) or 0.5), "snippet": q.snippet(m["text"]),
                     "data": {"path": m["path"], "line": m["line"], "column": m.get("column")},
                     "actions": [dict(m["open"], label="get")] if isinstance(m.get("open"), dict)
                     else [{"label": "get", "cmd": "files.get", "args": {"path": m["path"]}}]})
    return {"hits": hits, "more": result.get("next") is not None}


TEXT_SEARCH = {"kinds": ["text"], "args": text_search_args, "hits": text_search_hits, "budget": 8}


SEARCH = {"kinds": ["file"], "args": search_args, "hits": search_hits,
          "budget": 8}   # (files.find ends its page FIND_SLACK = 5 s before: 3 s of walking)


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
        a = call.args
        after, limit = a.get("after"), a.get("limit")
        if after is not None:
            if a.get("sort_by") is not None:
                raise grovy.Error("invalid", "after pages in name order: not with sort_by")
            out = [x for x in out if x["name"] > after]
        out = grovy.where(call, out, label=lambda x: x["name"])
        if limit is not None:
            return out[:limit]
        if len(out) > ENTRIES_MAX:
            raise grovy.Error("failed", f"{shown(folder)}: {len(out)} entries, more than {ENTRIES_MAX} in one listing: "
                                        f"page it (--limit {ENTRIES_MAX}, then --after the last name), narrow it "
                                        "with --where, or files find it", {
                                            "count": len(out), "max": ENTRIES_MAX,
                                            "next": {"limit": ENTRIES_MAX, "after": out[ENTRIES_MAX - 1]["name"]}})
        return out

    def get(call):
        p = call.args["path"]
        try:
            st = os.lstat(p)
        except OSError as e:
            raise os_error(grovy, p, e)
        e = entry(p, st)
        e["content"] = None
        part = any(k in call.args for k in ("head", "tail", "offset", "length"))
        if part and e["type"] != "file":
            raise grovy.Error("invalid", f"{shown(p)}: head, tail, offset and length are parts of a file, not of a "
                                         f"{e['type']}")
        if e["type"] == "file":
            # The caller's own stream (its grants decide; revoking them revokes every copy), served from disk: all
            # of it, or the part asked for (the whole file must still be as it was, as for all of it).
            sp = span(grovy, call, p, call.deadline - 3) if part else None
            args = {"path": p, "ttl": STREAM_TTL}
            if sp is not None:
                args.update(offset=sp[0], length=sp[1])
                if sp[2] is not None:   # (the file head/tail counted lines in, never another put there since)
                    args["identity"] = dict(zip(("dev", "ino", "size", "mtime_ns", "ctime_ns"), sp[2]))
            got = grovy.call("stream.new", args, caller=call.caller)
            e["content"] = got["stream"]
            if sp is not None:
                e["range"] = {"offset": min(sp[0], st.st_size), "length": got["size"]}
        return e

    path = {"$ref": "grovy:path", "description": "a folder: absolute, ~, or relative to where the CLI runs"}
    grovy.define("list", list_, {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                     "path": path,
                     "where": grovy.fn(ENTRY, "only the entries for which this twig gives true, e.g. '_.size > 1000'"),
                     "sort_by": grovy.fn(ENTRY, "order by this twig's value (all numbers or all strings), e.g. "
                                                "'-_.mtime'"),
                     "limit": {"type": "integer", "minimum": 1, "maximum": ENTRIES_MAX,
                               "description": "at most this many (a page): ask again with after = the last name"},
                     "after": {"type": "string", "maxLength": 4096,
                               "description": "only the entries whose name sorts after this one (the last name of "
                                              "the page before; name order, not with sort_by)"}}},
                 read=True, caller_independent=True, depends=["files:{path}"], positional=["path"],
                 columns=["name", "type", "size", "mtime", "mode"], returns={"type": "array", "items": ENTRY},
                 doc="A folder's entries (name, path, type file|dir|link|other, size, mtime, mode, a link's target), "
                     f"sorted by name; watch it to hear of changes. Over {ENTRIES_MAX}: page it with limit and "
                     "after.")
    find_ret = {"type": "object", "required": ["items", "next", "skipped"], "properties": {
        "items": {"type": "array", "items": ENTRY},
        "next": {"type": ["string", "null"], "description": "null: that was all; else pass it as after for the "
                                                            "next page (a path: where the walk stopped)"},
        "skipped": {"type": "array", "description": "what wasn't looked into on this page, and why (the first 100): "
                                                    "refused by the grants, unreadable, a mount point, grovy's own"},
        "skipped_more": {"type": "integer"}}}
    grovy.define("find", lambda call: Find(grovy, call).run(), {
                     "type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                         "path": path,
                         "where": grovy.fn(ENTRY, "only the entries for which this twig gives true, e.g. "
                                                  "'_.name.ends_with(\".py\")' (folders it drops are still walked)"),
                         "max_depth": {"type": "integer", "minimum": 1,
                                       "description": "1: the folder's own entries; 2: theirs too; ... (default: all)"},
                         "limit": {"type": "integer", "minimum": 1, "maximum": ENTRIES_MAX, "default": FIND_LIMIT,
                                   "description": "entries a page holds at most (it can hold fewer: the call has a "
                                                  "time and a scan budget)"},
                         "after": {"type": "string", "maxLength": 65536,
                                   "description": "the next of the page before: go on from there"},
                         "sort_by": grovy.fn(ENTRY, "order by this twig's value: only for a result that fits in "
                                                    "one page (else invalid)")}},
                 positional=["path"], returns=find_ret, search=SEARCH,
                 doc="Every file, folder and link below a folder, depth first in name order, a page at a time "
                     "({items, next, skipped}: call again with after=next until next is null). Never follows a link "
                     "nor goes into another file system; what the grants refuse inside is skipped, and said. A "
                     "snapshot, not watchable (watch files list on one folder).")
    lines_n = {"type": "integer", "minimum": 0, "maximum": 1 << 30}
    grovy.define("get", get, {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                     "path": dict(path, description="a file or folder (a symlink is followed: canonical path)"),
                     "head": dict(lines_n, description="content: only the first N lines (head -n N)"),
                     "tail": dict(lines_n, description="content: only the last N lines (tail -n N)"),
                     "offset": {"type": "integer", "minimum": 0, "description": "content: only the bytes from this "
                                "offset (cut at the end)"},
                     "length": {"type": "integer", "minimum": 0, "description": "content: at most this many bytes"}}},
                 positional=["path"], handles=True, returns=dict(GOT, properties=dict(GOT["properties"], range={
                     "type": "object", "description": "with head, tail, offset or length: the part content holds",
                     "properties": {"offset": {"type": "integer"}, "length": {"type": "integer", "format": "bytes"}}})),
                 doc="One file's details, and for a regular file its bytes as a stream handle (content: read it with "
                     "grovy stream get ID, or follow it in the REPL; it fails with conflict if the file changes). "
                     "head/tail N lines, or offset/length bytes: content is that part only (range says where).")

    entry_ = {"$ref": "grovy:entry", "description": "absolute, ~, or relative to where the CLI runs; a symlink is the "
                                                    "link itself"}
    if_absent = {"type": "boolean", "default": True,
                 "description": "only if nothing is there (else conflict, saying what is); false replaces it"}
    grovy.define("new", lambda call: new(grovy, call), {
                     "type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                         "path": dict(entry_, description="the new file or folder"),
                         "dir": {"type": "boolean", "default": False, "description": "a folder (else a file)"},
                         "text": {"type": "string", "maxLength": TEXT_MAX, "description": "the file's content, "
                                  "as UTF-8 (none: empty)"},
                         "from": {"$ref": "grovy:stream", "description": "the file's content: a stream you can "
                                  "read (its id), read to its end (at most 100 MB)"},
                         "link": {"type": "string", "minLength": 1, "maxLength": 4096,
                                  "description": "a symbolic link to this target (ln -s), as written: relative to the "
                                                 "link's folder or absolute; never checked nor followed"},
                         "if_absent": if_absent}},
                 positional=["path"], returns=ENTRY,
                 doc="Make a file (empty, from text, or from a stream), with dir a folder, or with link a symbolic "
                     "link. A file is written aside and renamed in place: nobody sees it half written. Something "
                     "already there is a conflict (if_absent=false replaces a file or link; a folder is kept).")
    grovy.define("rename", lambda call: rename(grovy, call), {
                     "type": "object", "required": ["path", "to"], "additionalProperties": False, "properties": {
                         "path": dict(entry_, description="what to rename or move (a link is moved itself)"),
                         "to": dict(entry_, description="its new path (a full path, not a folder to put it in)"),
                         "if_absent": if_absent}},
                 positional=["path", "to"], returns=ENTRY,
                 doc="Rename or move a file, folder or link on one file system. Another file system is a conflict "
                     "whose data gives the steps to copy then remove instead (transfer.new, files.remove).")
    grovy.define("remove", lambda call: remove(grovy, call), {
                     "type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                         "path": dict(entry_, description="what to remove (a link: the link, never its target)"),
                         "recursive": {"type": "boolean", "default": False,
                                       "description": "a folder and everything in it (else only an empty folder)"}}},
                 positional=["path"], destructive=True, returns={
                     "type": "object", "required": ["path", "type", "removed"], "properties": {
                         "path": {"type": "string"}, "type": TYPE,
                         "removed": {"type": "integer", "description": "entries removed, the folder's own included"}}},
                 doc="Remove a file, a link (itself) or an empty folder; with recursive, a folder and what is in "
                     "it, never following a link nor crossing into another file system. What couldn't be removed "
                     "is listed (failed, data.remaining).")

    grovy.define("set", lambda call: set_(grovy, call), {
                     "type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                         "path": dict(entry_, description="the file, folder or link (a link: itself; it has times "
                                                          "but no permissions of its own)"),
                         "mode": {"type": "string", "maxLength": 64, "description": "permissions, as chmod takes them: "
                                  "octal (644, 0755) or symbolic (+x, u+x,go-w, a=r)"},
                         "mtime": {"type": ["number", "string"], "description": "last modified: seconds since the "
                                   "epoch, or \"now\" (touch)"},
                         "atime": {"type": ["number", "string"], "description": "last read: seconds since the epoch, "
                                   "or \"now\""}}},
                 positional=["path"], returns=ENTRY,
                 doc="Change an entry's permissions (chmod) or times (touch -m / -a: \"now\" or a time). Makes "
                     "nothing (files new does).")

    # ---- the utilities a shell user misses: grep, sha256sum, diff, du (docs/DESIGN.md, "File utilities")
    def still(call, a):
        """The job's caller may still run it: its command on its path (and, a usage, on everything below it)."""
        try:
            if not grovy.authorized(call):
                return False
            return a["kind"] != "usage" or call.caller.is_user or \
                grovy.authorize(call, [("grovy:tree", a["path"])])[0] == "allow"
        except RuntimeError:   # (unloaded: grovyd is going)
            return False

    def jobs_run(ctx):
        a = ctx.args
        call = ctx.context   # (its call, kept in memory: its authority is checked again as it goes)
        if call is None:
            raise ctx.Failed("its call is gone")
        checked = [float("-inf")]

        def check():
            ctx.check()
            if time.monotonic() - checked[0] >= GRANT_EVERY:
                checked[0] = time.monotonic()
                if not still(call, a):
                    raise ctx.Failed("no longer allowed: the grant was revoked", code="denied")
        check()   # (it may have waited, queued)
        try:
            if a["kind"] == "hash":
                last = [0.0]

                def tick(n, size):
                    check()
                    if time.monotonic() - last[0] > 0.5:
                        last[0] = time.monotonic()
                        ctx.progress(bytes=n)
                digest, n = hash_file(grovy, a["path"], a["algorithm"], tick)
                ctx.progress(bytes=n)
                return hash_result(a["path"], a["algorithm"], digest, n, a.get("expect"))

            def tick_(acc):
                check()
                ctx.progress(entries=acc["n"], bytes=acc["bytes"], disk=acc["disk"])
            out = usage(grovy, _JobCall(ctx.owner, "files.usage.new", {"path": a["path"]}), a["path"],
                        float("inf"), trusted=True, tick=tick_)
            ctx.progress(entries=out["files"] + out["dirs"] + out["links"] + out["other"], bytes=out["bytes"],
                         disk=out["disk"])
            return out
        except grovy.Error as e:
            raise ctx.Failed(e.message, e.data, e.code)

    jobs = grovy.jobs("job", jobs_run, prefix="files.job")
    JOB = {"$ref": "files:job"}
    grovy.type("job", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="job.list", doc="a files job's id (files job list): a hash or a usage too big for one call")
    RECORD = {"type": "object", "additionalProperties": True, "properties": {
        "job": {"type": "string"}, "kind": {"enum": ["hash", "usage"]}, "state": {"type": "string"},
        "path": {"type": "string"}, "bytes": {"type": "integer", "format": "bytes"},
        "total": {"type": "integer", "format": "bytes"}, "disk": {"type": "integer", "format": "bytes"},
        "created": {"type": ["number", "null"], "format": "time"},
        "started": {"type": ["number", "null"], "format": "time"},
        "ended": {"type": ["number", "null"], "format": "time"}}}
    grovy.define("job.get", lambda call: jobs.get(call, call.args["job"]), {"job": JOB}, read=True,
                 depends=["files.job:{job}"], positional=["job"], returns=RECORD,
                 doc="One files job (a hash or a usage): state, bytes so far, its result (a promise). Watch it.")
    grovy.define("job.list", lambda call: grovy.where(call, jobs.list(call), label=lambda j: j.get("job")),
                 {"type": "object", "properties": {"where": grovy.fn(RECORD, "only those for which this gives true"),
                                                   "sort_by": grovy.fn(RECORD, "order by this twig's value")}},
                 read=True, depends=["files.job"], columns=["job", "kind", "state", "path", "bytes"],
                 returns={"type": "array", "items": RECORD}, doc="Your files jobs (all of them, for you).")
    grovy.define("job.cancel", lambda call: jobs.cancel(call, call.args["job"]), {"job": JOB},
                 positional=["job"], returns=RECORD, doc="Stop a files job.")
    grovy.define("job.remove", lambda call: jobs.remove(call, call.args["job"]), {"job": JOB},
                 positional=["job"], destructive=True, doc="Forget a finished files job.")

    any_path = {"$ref": "grovy:path", "description": "a file or a folder: absolute, ~, or relative to where the "
                                                     "CLI runs"}
    grovy.define("line.find", lambda call: Search(grovy, call).run(), {
                     "type": "object", "required": ["query", "path"], "additionalProperties": False, "properties": {
                         "query": {"type": "string", "minLength": 1, "maxLength": PATTERN_MAX,
                                   "description": "the text to find in a line (with regex: a Python regular "
                                                  "expression)"},
                         "path": dict(any_path, description="a file, or a folder to search everything below "
                                                            "(as files find walks it)"),
                         "regex": {"type": "boolean", "default": False,
                                   "description": "query is a regular expression (grep -E, Python's syntax)"},
                         "ignore_case": {"type": "boolean", "default": False, "description": "grep -i"},
                         "where": grovy.fn(ENTRY, "only the files for which this gives true, e.g. "
                                                  "'_.name.glob(\"*.py\")' (folders it drops are still walked)"),
                         "max_depth": {"type": "integer", "minimum": 1, "description": "as files find's"},
                         "max_size": {"type": "integer", "minimum": 1, "maximum": SEARCH_SIZE_MAX,
                                      "default": SEARCH_SIZE, "description": "bytes a file may have to be searched "
                                                                             "(bigger: skipped, and said)"},
                         "limit": {"type": "integer", "minimum": 1, "maximum": ENTRIES_MAX, "default": SEARCH_LIMIT,
                                   "description": "matching lines a page holds at most"},
                         "after": {"type": "string", "maxLength": 65600,
                                   "description": "the next of the page before: go on from there"}}},
                 positional=["query", "path"], columns=["path", "line", "text"], search=TEXT_SEARCH, returns={
                     "type": "object", "required": ["items", "next", "skipped"], "properties": {
                         "items": {"type": "array", "items": {"type": "object", "additionalProperties": True, "properties": {
                             "kind": {"const": "line"}, "path": {"type": "string"}, "line": {"type": "integer"},
                             "column": {"type": "integer"}, "text": {"type": "string"},
                             "open": {"type": "object", "description": "a Callable that opens the file"}}}},
                         "next": {"type": ["string", "null"], "description": "null: that was all; else after"},
                         "skipped": {"type": "array"}, "skipped_more": {"type": "integer"},
                         "files": {"type": "integer", "description": "files searched on this page"},
                         "binary": {"type": "integer", "description": "files not searched: binary (a NUL early on)"},
                         "long_lines": {"type": "integer", "description": f"lines over {LINE_MAX} characters, of "
                                        "which only the start was tried (a regex only)"}}},
                 doc="grep -rn: the lines holding query in a file, or in every text file below a folder (walked as "
                     "files find walks: no link followed, one file system, grants), a page at a time ({items: "
                     "[{kind, path, line, column, text, open}], next, skipped}: call again with after=next). "
                     "Binary files and files over max_size are skipped and counted; a regex that takes over "
                     f"{FILE_TIME:g} s on one file skips that file.")

    hash_args = {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
        "path": dict(any_path, description="a file"),
        "algorithm": {"enum": list(ALGORITHMS), "default": "sha256"},
        "expect": {"type": "string", "maxLength": 200,
                   "description": "the digest it should have (hex): match says whether it does (sha256sum -c)"}}}
    hash_ret = {"type": "object", "required": ["path", "algorithm", "digest", "size"], "properties": {
        "path": {"type": "string"}, "algorithm": {"type": "string"}, "digest": {"type": "string"},
        "size": {"type": "integer", "format": "bytes"}, "expected": {"type": "string"},
        "match": {"type": "boolean"}}}

    def hash_get(call):
        a = call.args
        p, algo, expect = a["path"], a["algorithm"], check_expect(grovy, a)
        steps = [{"cmd": "files.hash.new", "args": {k: v for k, v in a.items()}}]
        try:
            size = os.stat(p).st_size
        except OSError as e:
            raise os_error(grovy, p, e)
        if size > HASH_SYNC:
            raise grovy.Error("unavailable", f"{shown(p)}: {size} bytes, more than one call reads: hash it as a job "
                                             "(files hash new)", {"size": size, "steps": steps})
        end = call.deadline - 3

        def tick(n, total):
            if time.monotonic() > end:
                raise grovy.Error("unavailable", f"{shown(p)}: {n} of {total} bytes read in time: hash it as a job "
                                                 "(files hash new)", {"size": total, "read": n, "steps": steps})
        digest, n = hash_file(grovy, p, algo, tick)
        return hash_result(p, algo, digest, n, expect)
    grovy.define("hash.get", hash_get, hash_args, positional=["path"], returns=hash_ret,
                 columns=["digest", "path"],
                 doc="sha256sum (or sha1, sha512, md5, blake2b) of a file, answered in the call; expect checks it. "
                     f"A file over {HASH_SYNC >> 20} MB, or one not read in time, is unavailable with the step to "
                     "run it as a job (files hash new).")

    def hash_new(call):
        a = call.args
        expect = check_expect(grovy, a)
        try:
            fd, st = open_file(grovy, a["path"])
            os.close(fd)
        except OSError as e:
            raise os_error(grovy, a["path"], e)
        return jobs.new(call, {"kind": "hash", "path": a["path"], "algorithm": a["algorithm"],
                               **({"expect": expect} if expect else {})},
                        progress={"bytes": 0, "total": st.st_size}, context=call)
    grovy.define("hash.new", hash_new, hash_args, positional=["path"], handles=True,
                 doc="files hash get, as a job, for a file of any size: answers at once (its id, state, result: a "
                     "promise of what files hash get gives; --wait waits for it).")

    def diff_get(call):
        a = call.args
        p, q = a["path"], a["to"]
        data = []
        for x in (p, q):
            fd, st = open_file(grovy, x)
            try:
                if st.st_size > DIFF_MAX:
                    raise grovy.Error("invalid", f"{shown(x)}: {st.st_size} bytes, over {DIFF_MAX >> 20} MB: too big "
                                                 "to diff here (compare their hashes: files hash get)")
                data.append(read_all(fd, DIFF_MAX))
            except OSError as e:
                raise os_error(grovy, x, e)
            finally:
                os.close(fd)
        out = {"path": shown(p), "to": shown(q), "same": data[0] == data[1], "binary": False, "diff": "",
               "added": 0, "removed": 0, "truncated": False}
        if out["same"]:
            return out
        if b"\0" in data[0][:SNIFF] or b"\0" in data[1][:SNIFF]:
            return dict(out, binary=True, diff=None)
        import json
        payload = json.dumps({"a": _lines(data[0]), "b": _lines(data[1]), "from": shown(p), "to": shown(q),
                              "context": a["context"]}).encode()
        try:
            got = _child("diff", payload, call.deadline - time.monotonic() - 2)
        except RuntimeError as e:
            raise grovy.Error("failed", f"diff failed: {e}")
        if got is None:
            raise grovy.Error("unavailable", f"{shown(p)} and {shown(q)} differ too much to diff in time")
        return dict(out, **json.loads(got))
    grovy.define("diff.get", diff_get, {
                     "type": "object", "required": ["path", "to"], "additionalProperties": False, "properties": {
                         "path": dict(any_path, description="the old file"),
                         "to": dict(any_path, description="the new file"),
                         "context": {"type": "integer", "minimum": 0, "maximum": 1000, "default": 3,
                                     "description": "lines of context (diff -U N)"}}},
                 positional=["path", "to"], returns={"type": "object", "additionalProperties": True, "properties": {
                     "same": {"type": "boolean"}, "binary": {"type": "boolean"},
                     "diff": {"type": ["string", "null"], "description": "unified diff text (null: binary)"},
                     "added": {"type": "integer"}, "removed": {"type": "integer"},
                     "truncated": {"type": "boolean", "description": f"the diff text was cut at {DIFF_OUT} "
                                                                     "characters (the counts are whole)"}}},
                 doc=f"diff -u of two text files (each at most {DIFF_MAX >> 20} MB): same, the diff text, lines "
                     "added and removed. Binary files (a NUL early on) say only whether they are the same.")

    usage_args = {"type": "object", "required": ["path"], "additionalProperties": False,
                  "properties": {"path": dict(any_path, description="a folder (or a file)")}}
    usage_ret = {"type": "object", "additionalProperties": True, "properties": {
        "bytes": {"type": "integer", "format": "bytes", "description": "files' and links' sizes (du -sb)"},
        "disk": {"type": "integer", "format": "bytes", "description": "blocks used, folders included (du -s)"},
        "files": {"type": "integer"}, "dirs": {"type": "integer"}, "links": {"type": "integer"},
        "children": {"type": "array", "items": {"type": "object", "additionalProperties": True, "properties": {
            "bytes": {"type": "integer", "format": "bytes"}, "disk": {"type": "integer", "format": "bytes"}}}}}}

    def usage_get(call):
        p = call.args["path"]
        out = usage(grovy, call, p, call.deadline - FIND_SLACK)
        if out is None:
            raise grovy.Error("unavailable", f"{shown(p)}: too big to count in one call: count it as a job "
                                             "(files usage new)", {"steps": [{"cmd": "files.usage.new",
                                                                              "args": {"path": p}}]})
        return out
    grovy.define("usage.get", usage_get, usage_args, positional=["path"], returns=usage_ret,
                 doc="du: what a folder holds (bytes, disk blocks, files, folders, links) and each child's share, "
                     "biggest first. Walked as files find walks (no link followed, one file system, grants; a file "
                     "with several names once). Too big for one call: unavailable, with the step to run it as a job.")

    def usage_new(call):
        p = call.args["path"]
        if not call.caller.is_user:   # the job can't ask the grants on its way: the whole tree now
            d, why = grovy.authorize(call, [("grovy:tree", p)])
            if d != "allow":
                raise grovy.Error("denied", f"{shown(p)}: the grants {'ask about' if d == 'ask' else 'refuse'} "
                                            f"something inside it ({why}): files usage get counts what you may see",
                                  {"decision": d})
        try:
            os.lstat(p)
        except OSError as e:
            raise os_error(grovy, p, e)
        return jobs.new(call, {"kind": "usage", "path": p}, progress={"entries": 0, "bytes": 0, "disk": 0},
                        context=call)
    grovy.define("usage.new", usage_new, usage_args, positional=["path"], handles=True,
                 doc="files usage get, as a job, for a tree of any size (its result: a promise; --wait waits).")


if __name__ == "__main__":   # the child processes of files.line.find (a regex) and files.diff.get
    if sys.argv[1:] == ["--search"]:
        _search_worker()
    elif sys.argv[1:] == ["--diff"]:
        _diff_worker()
