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

Watching. files.list depends on the key `files:PATH`. Nothing in grovy tells a plugin whether a key is watched, so
a poller (one thread, stdlib only: no inotify) keeps the folders listed in the last KEEP seconds and, every POLL
seconds, re-reads each one's fingerprint (the folder's own stat, plus each entry's lstat while it has at most
FULL_MAX entries); a change invalidates the key, and the watch machinery recomputes and tells watchers only if the
listing really changed. A watch keeps its folder tracked because every recompute lists it again; a quiet folder is
re-checked (invalidated, at no cost to watchers: the hash is unchanged) every KEEP/2 seconds so a live watch keeps
it, and one nobody lists any more drops out. Folders over FULL_MAX entries: only entries added, removed or renamed
are noticed, not a file inside growing.
"""
import os
import stat
import threading
import time

POLL = 1.0            # seconds between two checks of the tracked folders
KEEP = 600            # seconds a listed folder stays tracked without being listed again
TRACK_MAX = 64        # folders tracked at once (the least recently listed go first)
FULL_MAX = 2000       # entries a folder may have for its files' own changes to be noticed (lstat each, each poll)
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

_tracked = {}   # folder -> {"at": monotonic of its last listing, "fp": fingerprint, "probe": monotonic}
_lock = threading.Lock()
_wake = threading.Event()
_poller = {"thread": None, "grovy": None}


def kind(mode):
    return ("dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "link" if stat.S_ISLNK(mode)
            else "other")


def entry(path, st):
    t = kind(st.st_mode)
    target = None
    if t == "link":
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


def fingerprint(folder):
    """What changes when the folder's listing does: its own stat, and its entries' lstat while there are few enough.
    None when it can't be read (gone, or refused): a change too, so its watchers re-read and get the error."""
    try:
        st = os.stat(folder)
        fp = [st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode]
        with os.scandir(folder) as it:
            names = []
            for n, e in enumerate(it):
                if n >= FULL_MAX:
                    return tuple(fp)
                try:
                    s = e.stat(follow_symlinks=False)
                    names.append((e.name, s.st_ino, s.st_size, s.st_mtime_ns, s.st_mode))
                except OSError:
                    names.append((e.name,))
        return tuple(fp) + tuple(sorted(names))
    except OSError:
        return None


def track(folder, fp=None):
    now = time.monotonic()
    with _lock:
        t = _tracked.get(folder)
        if t is None:
            t = _tracked[folder] = {"fp": fp if fp is not None else fingerprint(folder), "probe": now}
        t["at"] = now
        while len(_tracked) > TRACK_MAX:
            oldest = min(_tracked, key=lambda k: _tracked[k]["at"])
            _tracked.pop(oldest)
        if _poller["thread"] is None:   # started by the first listing: a grovyd nobody lists files on runs none
            _poller["thread"] = threading.Thread(target=poll, args=(_poller["grovy"],), name="grovy-files-poll",
                                                 daemon=True)
            _poller["thread"].start()
    _wake.set()


def poll(grovy):
    """The poller's loop (a daemon thread): ends when the plugin is unloaded (its Api stops working)."""
    while True:
        with _lock:
            idle = not _tracked
            if idle:
                _wake.clear()
        if idle:
            _wake.wait()   # nothing tracked: wait for a listing
        time.sleep(POLL)
        now = time.monotonic()
        with _lock:
            folders = [(f, dict(t)) for f, t in _tracked.items()]
        for folder, t in folders:
            if now - t["at"] > KEEP:
                with _lock:
                    if _tracked.get(folder, {}).get("at") == t["at"]:
                        _tracked.pop(folder, None)
                continue
            fp = fingerprint(folder)
            changed = fp != t["fp"]
            probe = now - t["probe"] > KEEP / 2 and now - t["at"] > KEEP / 2
            if changed or probe:
                with _lock:
                    cur = _tracked.get(folder)
                    if cur is not None:
                        cur["fp"], cur["probe"] = fp, now
                try:
                    grovy.invalidate("files:" + folder)
                except RuntimeError:   # unloaded
                    return


def setup(grovy):
    _poller["grovy"] = grovy

    def list_(call):
        folder = call.args["path"]
        try:
            st = os.stat(folder)
        except OSError as e:
            raise os_error(grovy, folder, e)
        if not stat.S_ISDIR(st.st_mode):
            raise grovy.Error("invalid", f"{folder}: not a folder (files get {folder})")
        fp = fingerprint(folder)   # before listing: a change between the two is seen by the next poll, never lost
        out = []
        try:
            with os.scandir(folder) as it:
                for e in it:
                    p = os.path.join(folder, e.name)
                    try:
                        s = e.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue   # removed since it was listed: it isn't there
                    except OSError as err:
                        raise os_error(grovy, p, err)
                    out.append(entry(p, s))
        except OSError as e:
            raise os_error(grovy, folder, e)
        track(folder, fp)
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
