"""grovy's built-in files plugin: commands over the file system of the machine it runs on (docs/DESIGN.md, "Files
and the twig shell"). Through the plugin Api only, like any plugin; another machine's files are its own grovyd's
(`--machine pc`, forwarded by the hub like any command).

Commands:
    files.list {path, where?, sort_by?}   a folder's entries, typed: [{name, path, type, size, mtime, mode, target}]
                                          (read, watchable: a light poller notices changes, see below)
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
NEW_MAX = 100 << 20   # bytes files.new writes from a stream (a stream's own limit); more is a transfer's job
TEXT_MAX = 4 << 20    # characters of files.new's text (from the CLI or the phone: a bigger file is a stream)
REPORT_MAX = 100      # entries a partly failed recursive remove lists (data.more counts the rest)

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
    tmp = f".grovy-{secrets.token_hex(8)}.tmp"   # short: the file's own name plus a suffix could pass NAME_MAX
    try:
        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                      | getattr(os, "O_CLOEXEC", 0), 0o666, dir_fd=fd)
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
            if old is not None and stat.S_ISREG(old.st_mode):   # a file it replaces keeps its permissions
                os.fchmod(wfd, stat.S_IMODE(old.st_mode))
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

            def cross():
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


def _rmtree(top_fd, path, dev, deadline=None):
    """Remove everything inside open folder `top_fd` (canonical `path`, on device `dev`), not the folder itself:
    (count removed, [what couldn't be: {path, why}]). Never follows a link (each folder is opened O_NOFOLLOW from its
    parent's descriptor and checked to be what was lstat'ed), never crosses into another file system (a folder on
    another device is left, and said). A folder something inside of failed is left without another word. Past
    `deadline` (monotonic) it stops, saying so: the call answers in time rather than going on after it gave up."""
    import errno
    removed, failed = 0, []
    stack = [[top_fd, path, os.listdir(top_fd), False]]   # [fd, path, names left, something inside stays]

    def fail(p, why):
        failed.append({"path": p, "why": why})
        for s in stack:
            s[3] = True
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
                stack.append([cfd, p, inside, False])
                continue
            stack.pop()
            if not stack:
                break   # the top folder: its caller removes it (and closes it)
            os.close(fd)
            if cur[3]:
                continue
            try:
                os.rmdir(os.path.basename(dpath), dir_fd=stack[-1][0])
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                fail(dpath, "something was added to it meanwhile" if e.errno in (errno.ENOTEMPTY, errno.EEXIST)
                     else e.strerror or str(e))
        return removed, failed
    finally:
        for s in stack:
            if s[0] != top_fd:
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
                    raise
                removed = 1
            else:
                if st.st_dev != os.fstat(fd).st_dev:
                    raise grovy.Error("conflict", f"{p}: another file system is mounted there: not removed",
                                      {"mount": True})
                cfd = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    cst = os.fstat(cfd)
                    if (cst.st_dev, cst.st_ino) != (st.st_dev, st.st_ino):
                        raise grovy.Error("conflict", f"{p}: changed while being opened: call it again")
                    removed, failed = _rmtree(cfd, p, st.st_dev, call.deadline - 3)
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
