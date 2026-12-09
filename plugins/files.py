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
    fd = open_dir(grovy, folder)
    try:
        if is_dir:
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
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and now - st.st_mtime > STALE:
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

    def __init__(self, grovy, call):
        a = call.args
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
            if raw is None or not raw.startswith(top) or raw == top:
                raise grovy.Error("invalid", f"after: a path under {shown(self.root)} (the `next` of the page before)")
            self.cursor = raw[len(top):].split("/")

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
            if keep:
                self.items.append(e)
                if len(self.items) >= self.limit:
                    return self.page(last)   # (its own entries, if a folder: on the next page)
            self.descend(f, fd, name, st, p, None)
        return self.page(None)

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
        sort_by = self.call.args.get("sort_by")
        if sort_by is not None:
            if nxt is not None:
                raise self.grovy.Error("invalid", "sort_by sorts a whole result, and this one is more than a page "
                                                  f"(limit {self.limit}): narrow it (where, max_depth), raise limit, "
                                                  "or sort the pages yourself", {"next": out["next"]})
            out["items"] = self.grovy.where(_Only(self.call, sort_by=sort_by), self.items,
                                            label=lambda z: z["path"])
        return out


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
    grovy.define("get", get, {"type": "object", "required": ["path"], "additionalProperties": False, "properties": {
                     "path": dict(path, description="a file or folder (a symlink is followed: canonical path)")}},
                 positional=["path"], handles=True, returns=GOT,
                 doc="One file's details, and for a regular file its bytes as a stream handle (content: read it with "
                     "grovy stream get ID; it fails with conflict if the file changes).")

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
                         "if_absent": if_absent}},
                 positional=["path"], returns=ENTRY,
                 doc="Make a file (empty, from text, or from a stream) or, with dir, a folder. A file is written "
                     "aside and renamed in place: nobody sees it half written. Something already there is a "
                     "conflict (if_absent=false replaces a file; a folder already there is kept).")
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
