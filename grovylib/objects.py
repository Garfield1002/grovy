"""Objects: data over time, each with a read side to hand around and a write side to change it (docs/commands.md §3).

    Watch / Cell        many values, latest wins: "changed" only, never what changed; a cell is set by its owner, a
                        derived watch is a read command recomputed when what it depends on is invalidated
    Stream / Writer     append-only bytes, offset-addressed: open, then closed or failed; or a file on disk, served
                        as its original bytes or not at all
    Promise / Resolver  one value, later: settled once, by whoever holds the Resolver

Owned by Store as `store.objects`. The read side is a handle: an unguessable id, encoded in JSON as {"$watch": id},
{"$stream": id} or {"$promise": id}. Holding it is not enough: each object records its **origin** (the caller, the
command and the resources that made it) and every access asks `registry.authorize` again whether that origin is still
allowed, so revoking the creator's grant revokes every copy. The write side (a Writer, Resolver or Cell id) is
handed to the creator only and kept here only as a hash.

Versions are (epoch, n), written "EPOCH:N": the epoch is new at every daemon start, n a counter shared by everything
in this daemon, so an old version never matches anything after a restart. `touch(key)` bumps a key's version under
Store.lock, in the same critical section as the change it marks: that is what `if_version` compares against
(`check_version`), so a conditional command is atomic with respect to grovy's state.

Locks. `self.cond` (an RLock's Condition) guards the bookkeeping here, and is only ever held for in-memory work:
Store.lock may be held when taking it (touch, on every page change and hook event), so **no file I/O happens under
it**. Decisions are made under it; writes, unlinks and fsyncs after it is released. A stream's own `io` lock orders
the file work on that stream (appends, its meta file, its removal); `save_lock` orders the promises/cells files.
Order: Store.lock → stream.io / save_lock → cond. Nothing here calls into Store or a command while holding cond.
"""
import base64
import hashlib
import json
import os
import secrets
import stat
import sys
import threading
import time

from . import core, registry
from . import grants as grants_mod
from .registry import CmdError

SEG = 1 << 20                  # a byte stream lives on disk in segments of this size (dropped whole)
STREAM_MAX = 100 << 20         # bytes one stream may hold (today's upload limit)
OPEN_WINDOW = 16 << 20         # an open stream keeps at least its last 16 MB; reading before that is `gone`
DISK_MAX = 1 << 30             # all byte streams together
READ_MAX = 1 << 20             # bytes in one stream.get answer
TTL = 24 * 3600                # default lifetime, after the last activity
TTL_MAX = 30 * 24 * 3600
TTL_MAX_OTHERS = 7 * 24 * 3600     # a stream made by anyone but you (a session, a script, a rule) is kept at most this
VALUE_MAX = 256 * 1024         # JSON bytes in a cell's or a promise's value
VALUES_MAX = 32 << 20          # JSON bytes in all cells' and promises' values together
COUNT_MAX = 10000              # streams, promises, cells: each
STREAMS_PER_CALLER = 500       # streams one caller other than you may keep at once (a rule's count as its creator's)
DISK_PER_CALLER = 256 << 20    # bytes of byte streams one caller other than you may keep
DERIVED_MAX = 512              # distinct derived watches computed at once
SUBS_PER_CALLER = 32           # live watches one caller (other than the user) may hold; the user's: WATCH_PER_CLIENT
LOCAL_SUBS_MAX = 128           # live watches of every session-less socket caller together (each counted per connection)
POOL = 4                       # derived watches recomputed at the same time (a slow one can't starve the rest)
RETRY_AFTER = 1.0              # a recomputation that was unavailable (no plugin slot free) is tried again after this
RECOMPUTE_EVERY = 0.1          # a derived watch is recomputed at most this often (invalidations in between coalesce)
KINDS = ("$watch", "$stream", "$promise")
INTERRUPTED = {"code": "failed", "message": "interrupted: grovyd restarted before it finished"}


_ctx = threading.local()


def current_cause():
    """The causation chain of what this thread is doing (a tuple of rule ids), or None: a rule's actions run with
    their chain set, so the invalidations they make carry it to the watches (and rules) they wake."""
    return getattr(_ctx, "cause", None)


class caused_by:
    """`with caused_by(chain): ...`: what runs inside is caused by `chain` (grovylib/rules.py)."""

    def __init__(self, chain):
        self.chain = tuple(chain) if chain else None

    def __enter__(self):
        self.old, _ctx.cause = current_cause(), self.chain
        return self

    def __exit__(self, *a):
        _ctx.cause = self.old


def _hash(v):
    try:
        text = json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except TypeError:   # keys that can't be sorted together (1 and "a"): stable enough, never an exception
        text = json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode()).hexdigest()


def _change_hash(value, volatile):
    """What a derived watch compares: the command's answer, without the fields it declared volatile (a clock)."""
    r = value.get("result") if isinstance(value, dict) else None
    if volatile and isinstance(r, dict):
        value = dict(value, result={k: v for k, v in r.items() if k not in volatile})
    return _hash(value)


def _secret(s):
    return hashlib.sha256(s.encode()).hexdigest() if isinstance(s, str) else None


def handle_id(v):
    """The id in a handle ({"$stream": ID}, {"$watch": ID}, {"$promise": ID}) or a bare ID; None if it isn't one."""
    if isinstance(v, dict) and len(v) == 1:
        (k, v), = v.items()
        if k not in KINDS:
            return None
    return v if isinstance(v, str) and core.ID_RE.fullmatch(v) else None


def caller_json(c):
    d = {"principal": c.principal, "session": c.session, "cwd": c.cwd}
    if getattr(c, "rule", None) is not None:   # a rule's handle: its creator's authority, and only while it exists
        d["rule"], d["creator"] = c.rule, caller_json(c.creator) if c.creator is not None else None
    return d


def caller_from(d):
    d = d if isinstance(d, dict) else {}
    if d.get("rule") is not None:
        return registry.Caller.for_rule(str(d["rule"]), caller_from(d["creator"]) if d.get("creator") else None)
    return registry.Caller(str(d.get("principal") or "unknown"), d.get("session"), d.get("cwd"))


def _caller_key(c):
    """Who a watch is for: principal and session. Not cwd: a caller's own claim, and the arguments are resolved."""
    return json.dumps([c.principal, c.session])


def _quota_key(caller):
    """Whose share a stream counts against (STREAMS_PER_CALLER, DISK_PER_CALLER): None for you (only the global
    caps), a rule's creator's, else the caller's own (principal and session)."""
    if caller is not None and getattr(caller, "rule", None) is not None and caller.creator is not None:
        return _quota_key(caller.creator)
    return None if caller is None or caller.is_user else _caller_key(caller)


def origin(caller, command, resources=()):
    """Who made an object, with what command, on what: re-checked (registry.authorize) on every access."""
    return {"caller": caller_json(caller), "command": command, "resources": [list(r) for r in resources]}


def _ttl(ttl, default=TTL):
    if ttl is None:
        return default
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 0 < ttl <= TTL_MAX:
        raise CmdError("invalid", f"ttl: seconds, more than 0 and at most {TTL_MAX}")
    return float(ttl)


def _json_value(v, what):
    """(a copy of v nobody else holds, its size in bytes of JSON)."""
    try:
        text = json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        raise CmdError("invalid", f"{what}: not a JSON value")
    size = len(text.encode())
    if size > VALUE_MAX:
        raise CmdError("invalid", f"{what}: too large ({size} bytes of JSON, max {VALUE_MAX})")
    return json.loads(text), size


def _unlink(paths):
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass


def _fd_path(fd):
    """The path the system says fd was opened as, or None where it can't say."""
    if sys.platform == "darwin":
        try:
            import fcntl
            return fcntl.fcntl(fd, 50, b"\0" * 1024).split(b"\0", 1)[0].decode()   # F_GETPATH
        except (OSError, ValueError, ImportError):
            return None
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


class _Obj:
    kind = "?"

    def __init__(self, oid, origin_, ttl):
        self.id, self.origin, self.ttl = oid, origin_, ttl
        self.expires = None if ttl is None else time.time() + ttl
        self.n = 0           # version n of the current value
        self.changes = 0     # bumped on every change a watcher should hear about
        self.gone = None     # a CmdError once removed or expired: watchers get it as their last message
        self.subs = set()
        self.whash = None
        self.vbytes = 0      # JSON bytes of its value (cells, promises), counted against VALUES_MAX

    @property
    def owner(self):
        return self.origin["caller"]["principal"]

    def refresh(self):
        if self.ttl is not None:
            self.expires = time.time() + self.ttl


class Cell(_Obj):
    kind = "$watch"

    def __init__(self, oid, origin_, ttl, value, persistent):
        super().__init__(oid, origin_, ttl)
        self.value, self.persistent = value, persistent
        self.hash = _hash(value)

    def snapshot(self):
        return self.value

    def meta(self):
        return {"id": self.id, "origin": self.origin, "ttl": self.ttl, "expires": self.expires, "value": self.value,
                "whash": self.whash}


class Promise(_Obj):
    kind = "$promise"

    def __init__(self, oid, origin_, ttl):
        super().__init__(oid, origin_, ttl)
        self.state, self.value, self.error = "pending", None, None

    def snapshot(self):
        d = {"state": self.state}
        if self.state == "resolved":
            d["value"] = self.value
        elif self.state == "rejected":
            d["error"] = self.error
        return d

    def meta(self):
        return {"id": self.id, "origin": self.origin, "ttl": self.ttl, "expires": self.expires, "state": self.state,
                "value": self.value, "error": self.error, "whash": self.whash}


class Stream(_Obj):
    kind = "$stream"

    def __init__(self, oid, origin_, ttl, name, ctype):
        super().__init__(oid, origin_, ttl)
        self.name, self.type = name, ctype
        self.state, self.error = "open", None
        self.size = self.earliest = 0
        self.path = None       # a path-backed stream: {path, dev, ino, size, mtime_ns, ctime_ns}
        self.inside = False    # its Writer lives in this daemon (a plugin's): it can't outlive a restart
        self.created = self.updated = time.time()
        self.io = threading.Lock()   # orders this stream's file work: appends, its meta file, its removal
        # whose share it counts against (STREAMS_PER_CALLER, DISK_PER_CALLER; None: yours)
        self.qkey = _quota_key(caller_from(origin_.get("caller") if isinstance(origin_, dict) else None))
        self.lingering = False   # (Objects.linger) kept a while for a reader: out of its owner's share

    def snapshot(self):
        d = {"state": self.state, "size": self.size, "earliest": self.earliest, "name": self.name, "type": self.type}
        if self.error:
            d["error"] = self.error
        return d

    def meta(self):
        return {"id": self.id, "origin": self.origin, "ttl": self.ttl, "expires": self.expires, "name": self.name,
                "type": self.type, "state": self.state, "error": self.error, "earliest": self.earliest,
                "path": self.path, "inside": self.inside, "created": self.created, "updated": self.updated,
                "whash": self.whash, "size": self.size if self.path else None, "lingering": self.lingering}


def _resources_key(resources):
    """A call's resolved resources, comparable: [[type, value], ...] as canonical JSON."""
    try:
        return json.dumps([list(r) for r in resources or []], sort_keys=True)
    except (TypeError, ValueError):
        return "?"


class Derived:
    """One computation of a read command, shared by every watcher with the same command, arguments and principal
    (or by everyone, for a command declared caller_independent)."""
    kind = "derived"

    def __init__(self, key, name, args, deps):
        self.key, self.name, self.args, self.deps = key, name, args, deps
        self.value = self.hash = None
        self.n = self.changes = 0
        self.dirty, self.computing, self.computed, self.gone = False, False, 0.0, None
        self.subs, self.volatile, self.independent = set(), [], False
        self.every = RECOMPUTE_EVERY   # at most this often (a costly read command may ask for less: Command.every)
        self.cause = self.vcause = None   # the causation chain of what dirtied it / of its current value
        self.resources = None   # what its arguments named when it was made: every watcher was authorized on these

    def snapshot(self):
        return self.value


class Subscription:
    """One watcher. next() gives "changed" messages ({"version", "value"} or {"version", "error"}), the first at
    once; changes while nobody read are one message; never more often than `min_interval` seconds."""

    def __init__(self, objs, target, caller, min_interval, check, client=None):
        self.objs, self.target, self.caller, self.check = objs, target, caller, check
        self.min_interval = max(0.0, float(min_interval or 0))
        self.seen, self.last, self.grants = None, 0.0, objs.grants_gen
        self.closed = self.final = False
        self.client, self.opened = client, time.monotonic()
        self.counted = None   # the keys this watch counts against (SUBS_PER_CALLER, LOCAL_SUBS_MAX)
        self.cause = None     # the causation chain of the change last returned (rules' loop bound), if any

    def next(self, timeout=None):
        """The next message, None if nothing changed within `timeout` seconds, or {"end": True} once it is over
        (closed, or after its last message: no longer allowed, or its object removed)."""
        o = self.objs
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            timed_out = False
            with o.cond:
                while True:
                    if self.closed or self.final:
                        return {"end": True}
                    now = time.monotonic()
                    t = self.target
                    regrant = self.grants != o.grants_gen
                    changed = t.changes != self.seen
                    due = self.last + self.min_interval
                    if t.gone is not None or regrant or (changed and now >= due):
                        break
                    if end is not None and now >= end:
                        timed_out = True
                        break
                    waits = [x for x in (None if end is None else end - now, due - now if changed else None)
                             if x is not None]
                    o.cond.wait(min(waits) if waits else None)
                if not timed_out:
                    grants, changes, gone = o.grants_gen, t.changes, t.gone
                    version, value = o.version(t.n), t.snapshot()
            if timed_out:   # quiet: a cheap look at grants.json (an edit ends watches no longer allowed, via on_change)
                try:
                    grants_mod.load_file()
                except Exception:
                    pass
                return None
            try:
                if gone is None:
                    self.check()   # re-checked on every access (outside the lock: authorize may take others)
            except CmdError as e:
                gone = e
            if gone is not None:   # a last "changed": reading it gives the error
                self.final = True
                return {"version": version, "error": gone.to_json()["error"]}
            self.grants = grants
            if changes == self.seen:   # only the grants moved, and this watcher is still allowed: nothing to say
                continue
            self.seen, self.last = changes, time.monotonic()
            if isinstance(t, Derived):
                self.cause = t.vcause
                return dict(value, version=version)   # {"result": ...} or {"error": ...}, as the command answered
            return {"version": version, "value": value}

    def __iter__(self):
        while True:
            m = self.next()
            if m.get("end"):
                return
            yield m

    def close(self):
        o = self.objs
        with o.cond:
            if not self.closed:
                o._uncount(self)
            self.closed = True
            self.target.subs.discard(self)
            if isinstance(self.target, Derived) and not self.target.subs:
                o._drop_derived(self.target)
            o.cond.notify_all()


class Chunks:
    """A stream's bytes, read lazily (stream_chunks). Iterate it, and close() it either way: that is what releases a
    file stream's fd, even when it was never iterated."""

    def __init__(self, gen, fd=-1):
        self._gen, self._fd = gen, fd

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self):
        self._gen.close()
        fd, self._fd = self._fd, -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class Objects:
    def __init__(self, store, sdir):
        self.store, self.dir = store, sdir
        self.sdir = os.path.join(sdir, "streams")
        self.cond = threading.Condition(threading.RLock())
        self.save_lock = threading.Lock()   # orders writes of promises.json / cells.json (outside cond)
        self.epoch = secrets.token_hex(4)   # new at every start: a version from before never matches
        self.n = 0
        self.inval = 0        # bumped by every invalidation: a watch starting sees one it would have missed
        self.keyver = {}      # invalidation key -> n of its last touch (under Store.lock)
        self.derived = {}     # (command, args, principal) -> Derived
        self.by_dep = {}      # invalidation key -> {Derived}
        self.sub_count = {}   # caller key -> live watches (SUBS_PER_CALLER)
        self.streams, self.promises, self.cells = {}, {}, {}
        self.secrets = {}     # hash of a Writer / Resolver / Cell id -> its object
        self.disk = 0         # bytes byte streams keep (or have reserved) on disk
        self.quota = {}       # quota key -> [streams, bytes on disk] (STREAMS_PER_CALLER, DISK_PER_CALLER)
        self.vbytes = 0       # JSON bytes of all cells' and promises' values
        self.dirty_files = set()   # "promises", "cells": to write, after cond is released
        self.grants_gen = 0
        grants_mod.on_change(self.grants_changed)   # grants.json edited: live watches re-check now
        self.worker = None
        self.running = 0      # recomputations in flight (at most POOL)
        self._load()

    # ------------------------------------------------------------ versions
    def _next(self):
        self.n += 1
        return self.n

    def version(self, n):
        return f"{self.epoch}:{n}"

    def parse_version(self, v):
        try:
            e, n = v.split(":")
            return e, int(n)
        except (AttributeError, ValueError):
            return None

    def touch(self, *keys):
        """A change to what `keys` name, made under Store.lock: bumps their versions (for if_version) in the same
        critical section, and invalidates the watches that depend on them. In memory only: never waits on disk."""
        with self.cond:
            n = self._next()
            for k in keys:
                self.keyver[k] = n
            self.invalidate(*keys)

    def version_of(self, *keys):
        """The version a read under Store.lock reports for what `keys` name (pass it back as if_version)."""
        with self.cond:
            return self.version(max([self.keyver.get(k, 0) for k in keys] or [0]))

    def check_version(self, v, *keys):
        """None if nothing `keys` name has changed since version `v`; else why not (a conflict). Call it under
        Store.lock, in the critical section that makes the change."""
        got = self.parse_version(v)
        if got is None:
            return f"if_version: {v!r} isn't a version (EPOCH:N, as a read returned it)"
        if got[0] != self.epoch:
            return "if_version is from before grovyd restarted: read it again"
        with self.cond:
            if any(self.keyver.get(k, 0) > got[1] for k in keys):
                return "it has changed since that version: read it again"
        return None

    # ------------------------------------------------------------ derived watches
    def invalidate(self, *keys):
        """What `keys` name may have changed: recompute the watches depending on them ("*": all of them). Cheap;
        the recomputation happens on worker threads, and watchers hear only if the value really changed."""
        with self.cond:
            self.inval += 1
            if "*" in keys:
                targets = list(self.derived.values())
            else:
                targets = [d for k in keys for d in self.by_dep.get(k, ())]
            cause = current_cause()
            for d in targets:
                d.dirty = True
                if cause and (d.cause is None or len(cause) > len(d.cause)):
                    d.cause = cause
            if targets:
                self.cond.notify_all()

    def watched(self, key):
        """Whether a derived watch someone follows depends on `key` now: a sampler (machine.get's) measures only
        then. ("*" doesn't count: every watch depends on it.)"""
        with self.cond:
            return any(d.subs for d in self.by_dep.get(key, ()))

    def grants_changed(self):
        """Grants changed (phase 2 calls this): every live subscription re-checks its authorization at once; one no
        longer allowed gets a last "changed" whose reading is `denied`. Derived values are recomputed too."""
        with self.cond:
            self.grants_gen += 1
            self.inval += 1
            for d in self.derived.values():
                d.dirty = True
            self.cond.notify_all()

    @staticmethod
    def _deps(cmd, args, caller=None):
        dep = getattr(cmd, "depends", None)
        if callable(dep) and getattr(cmd, "cwd_dependent", False):   # (search.find: its files are below the caller's cwd)
            keys = dep(args, caller)
        else:
            keys = dep(args) if callable(dep) else (dep or [])
        out = {"*"}
        for k in keys:
            try:
                out.add(k.format_map(args))
            except (KeyError, ValueError, IndexError, AttributeError):
                continue   # names an argument this call didn't give
        return out

    def _authorize(self, caller, name, resources):
        try:
            d = self.store.registry.authorize(self.store, caller, name, [tuple(r) for r in resources])
        except Exception:
            d = "deny"
        if d != "allow":
            raise CmdError("denied", f"{name}: no longer allowed for {caller.principal}")

    @staticmethod
    def _count_keys(caller, client):
        """What a watch counts against: a session's (or plugin's) own key; a session-less socket caller (your
        terminal, a script outside grovy: all "local") its connection's, plus one ceiling for all of them, so a
        runaway script can't lock your terminal's watches out."""
        if caller is not None and getattr(caller, "rule", None) is not None:   # a rule's: its creator's caps
            return Objects._count_keys(caller.creator, None) if caller.creator is not None else \
                [(_caller_key(caller), SUBS_PER_CALLER)]
        if caller is None or caller.is_user:
            return []
        if caller.principal == "local":
            return [(json.dumps(["local", None, repr(client)]), SUBS_PER_CALLER), ("local:*", LOCAL_SUBS_MAX)]
        return [(_caller_key(caller), SUBS_PER_CALLER)]

    def _room(self, caller, client):
        for k, cap in self._count_keys(caller, client):
            if self.sub_count.get(k, 0) >= cap:
                raise CmdError("unavailable", f"too many watches open ({cap}): close some first")

    def _uncount(self, sub):
        """Under cond: give back what `sub` counted against (once)."""
        for k in sub.counted or []:
            left = self.sub_count.get(k, 1) - 1
            if left > 0:
                self.sub_count[k] = left
            else:
                self.sub_count.pop(k, None)
        sub.counted = []

    def count_part(self, caller, sub):
        """A watch part that isn't an object here (watches.TimeSub): counted against the caller's caps too."""
        with self.cond:
            self._count(caller, sub)

    def uncount_part(self, sub):
        with self.cond:
            self._uncount(sub)

    def _count(self, caller, sub):
        """Under cond: count `sub` against its caller's caps (the user's are capped per client instead)."""
        self._room(caller, sub.client)
        sub.counted = [k for k, _ in self._count_keys(caller, sub.client)]
        for k in sub.counted:
            self.sub_count[k] = self.sub_count.get(k, 0) + 1

    def watch_command(self, caller, name, args, min_interval=0.0, client=None):
        """Watch read command `name` with `args`, as `caller`. Raises CmdError if it can't be called now."""
        reg = self.store.registry
        cmd = reg.get(name) if isinstance(name, str) else None
        if cmd is None:
            reg.call(self.store, name, args, caller, ask=False)   # its not_found, with near names
            raise CmdError("not_found", f"no command {name!r}")
        if not cmd.read:
            raise CmdError("invalid", f"{name} isn't a read command: only those can be watched")
        if isinstance(args, dict) and args.get("wait"):   # a watch already waits; a recomputation never may
            raise CmdError("invalid", "wait: not in a watch (the watch itself waits for changes)")
        with self.cond:
            self._room(caller, client)
        info = {}
        with self.cond:
            n0, gen0 = self._next(), self.inval
        value = {"result": reg.call(self.store, name, args, caller, info=info, ask=False)}   # raises: nothing to watch
        h = _change_hash(value, cmd.volatile)
        rargs, resources = info.get("args") or {}, info.get("resources") or []
        # A function argument (where, sort_by) is the caller's own work: computed (and charged) as that caller
        independent = bool(getattr(cmd, "caller_independent", False)) and not any(
            isinstance(p, dict) and "fn" in p and rargs.get(k) is not None
            for k, p in ((cmd.args or {}).get("properties") or {}).items())
        who = "*" if independent else _caller_key(caller)
        if getattr(cmd, "cwd_dependent", False):   # its answer depends on where the caller is (search.find's files)
            who = json.dumps([who, caller.cwd])
        key = (name, _hash(rargs), who)
        deps = self._deps(cmd, rargs, caller)   # (a command's depends is its own code: never under cond)

        def check():
            if cmd.user_only and not caller.is_user:
                raise CmdError("denied", f"{name} is yours alone")
            self._authorize(caller, name, resources)
        with self.cond:
            d = self.derived.get(key)
            if d is None:
                if len(self.derived) >= DERIVED_MAX:
                    raise CmdError("unavailable", f"too many different watches ({DERIVED_MAX})")
                d = self.derived[key] = Derived(key, name, rargs, deps)
                d.volatile, d.independent = cmd.volatile, independent
                d.resources = _resources_key(resources)
                d.every = max(RECOMPUTE_EVERY, float(getattr(cmd, "every", 0) or 0))
                d.value, d.hash, d.n, d.changes, d.computed = value, h, n0, 1, time.monotonic()
                for k in d.deps:
                    self.by_dep.setdefault(k, set()).add(d)
            elif h != d.hash and n0 > d.n:   # ours is newer
                d.value, d.hash, d.n = value, h, n0
                d.changes += 1
                self.cond.notify_all()
            if self.inval != gen0:   # something changed while we computed: it may not be in our value
                d.dirty = True
                self.cond.notify_all()
            sub = Subscription(self, d, caller, min_interval, check, client)
            try:
                self._count(caller, sub)
            except CmdError:
                if not d.subs:
                    self._drop_derived(d)
                raise
            d.subs.add(sub)
            self._start_worker()
        return sub

    def _bump(self, o):
        """Under the lock: `o` changed; its watchers (and watches over stream.get on it) hear."""
        o.n, o.changes = self._next(), o.changes + 1
        if isinstance(o, Stream):
            self.invalidate("stream:" + o.id)
        elif isinstance(o, Promise):
            self.invalidate("promise:" + o.id)
        self.cond.notify_all()

    def _redepend(self, d, deps):
        with self.cond:
            if self.derived.get(d.key) is not d or deps == d.deps:
                return
            for k in d.deps - deps:
                s = self.by_dep.get(k)
                if s:
                    s.discard(d)
                    if not s:
                        del self.by_dep[k]
            for k in deps - d.deps:
                self.by_dep.setdefault(k, set()).add(d)
            d.deps = deps

    def _drop_derived(self, d):
        if self.derived.get(d.key) is d:
            del self.derived[d.key]
        for k in d.deps:
            s = self.by_dep.get(k)
            if s:
                s.discard(d)
                if not s:
                    del self.by_dep[k]

    def _start_worker(self):
        if self.worker is None or not self.worker.is_alive():
            self.worker = threading.Thread(target=self._work, daemon=True, name="grovy-watch")
            self.worker.start()

    def _work(self):
        """Hands dirty watches to recomputation threads, at most POOL at once, each watch at most every
        RECOMPUTE_EVERY: one slow read command delays only its own watchers."""
        while True:
            with self.cond:
                while True:
                    if not self.derived:
                        self.worker = None
                        return
                    now = time.monotonic()
                    due = [d for d in self.derived.values() if d.dirty and d.subs and not d.computing]
                    ready = [d for d in due if now - d.computed >= d.every]
                    if ready and self.running < POOL:
                        break
                    wait = None if ready or not due else \
                        min(d.every - (now - d.computed) for d in due)
                    self.cond.wait(wait)
                d = min(ready, key=lambda x: x.computed)   # the one waiting longest: slow ones can't starve the rest
                d.dirty, d.computing, d.computed = False, True, now
                cause, d.cause = d.cause, None
                self.running += 1
                n0 = self._next()
                # A caller_independent command answers the same for everyone: computed as grovy itself, so no one
                # watcher's authority decides it for the others (each is authorized on its own, in next()).
                caller = registry.Caller("grovy") if d.independent else next(iter(d.subs)).caller
            threading.Thread(target=self._recompute, args=(d, n0, caller, cause), daemon=True,
                             name="grovy-watch-compute").start()

    def _recompute(self, d, n0, caller, cause=None):
        value = h = None
        retry = False
        info = {}
        try:
            try:
                value = {"result": self.store.registry.call(self.store, d.name, d.args, caller, ask=False, info=info)}
            except CmdError as e:
                # unavailable (a plugin's slots all taken, a deadline): transient, not the watch's value; tried again
                retry = e.code == "unavailable"
                value = None if retry else e.to_json()
            except Exception as e:   # never the worker's end
                value = CmdError("failed", f"{d.name}: {type(e).__name__}: {e}").to_json()
            # The arguments are resolved again at every recompute (a path's realpath, a session's name): if they now
            # name something else (a symlink swapped in), the result isn't what its watchers were authorized for
            # (each was checked on the first call's resources; a caller-independent recompute runs as grovy, whom
            # grants don't restrict). Never shown: the watch reads conflict until they name the same again.
            if "resources" in info and d.resources is not None and _resources_key(info["resources"]) != d.resources:
                retry = False
                value = CmdError("conflict", f"{d.name}: its arguments name something else now than when it was "
                                             "watched (a symlink changed?): watch it again").to_json()
            h = None if retry else _change_hash(value, d.volatile)
            # What it depends on may change with what it reads (search.find: the providers there are now, a plugin
            # loaded after the watch was made): computed again, so a provider it says is live is one it follows.
            cmd = self.store.registry.get(d.name)
            if cmd is not None and callable(getattr(cmd, "depends", None)):
                try:
                    self._redepend(d, self._deps(cmd, d.args, caller))
                except Exception:
                    pass
        finally:   # whatever happened, this thread's slot and the watch's flag are given back
            with self.cond:
                d.computing = False
                self.running -= 1
                if retry:   # again in RETRY_AFTER s (computed is when it may run next, less its interval)
                    d.dirty = True
                    d.computed = time.monotonic() + RETRY_AFTER - d.every
                if h is not None and n0 > d.n:   # never older than what a watcher may have (watch_command's can be)
                    if h != d.hash:
                        d.value, d.hash, d.vcause = value, h, cause
                        d.changes += 1
                    d.n = n0   # (an unchanged value: a fresher version, silently)
                self.cond.notify_all()

    # ------------------------------------------------------------ handles
    def _detach(self, o, why):
        """Under cond: forget `o` (its watchers get `why` as their last message). Returns the file work to do once
        cond is released: call it then (never under cond)."""
        o.gone = why
        for table in (self.streams, self.promises, self.cells):
            if table.get(o.id) is o:
                del table[o.id]
        if o.whash:
            self.secrets.pop(o.whash, None)
        self.vbytes -= o.vbytes
        if isinstance(o, Stream):
            if not o.path:
                self._disk_add(o, -(o.size - o.earliest))
            self._quota_count(o, -1)
            self.invalidate("stream:" + o.id, "streams")
        elif isinstance(o, Promise):
            self.dirty_files.add("promises")
            self.invalidate("promise:" + o.id)
        elif isinstance(o, Cell) and o.persistent:
            self.dirty_files.add("cells")
        self.cond.notify_all()
        return lambda: self._cleanup(o)

    def _cleanup(self, o):
        if isinstance(o, Stream):
            with o.io:   # after any append in flight: it can't leave a segment behind
                with self.cond:
                    first, last = o.earliest // SEG, (o.size - 1) // SEG if o.size else -1
                _unlink([os.path.join(self.sdir, o.id + ".json")] +
                        ([] if o.path else [self._seg_path(o.id, i) for i in range(first, last + 1)]))
        self._flush()

    def _find(self, oid, kinds=(Stream, Promise, Cell)):
        later = None
        with self.cond:
            found = None
            for table, cls in ((self.streams, Stream), (self.promises, Promise), (self.cells, Cell)):
                o = table.get(oid) if cls in kinds and isinstance(oid, str) else None
                if o is not None and o.expires is not None and o.expires < time.time():
                    later = self._detach(o, CmdError("not_found", "expired"))
                    o = None
                if o is not None:
                    found = o
                    break
        if later:
            later()
        if found is None:
            raise CmdError("not_found", "no such handle (it may have expired or been removed)")
        return found

    def access(self, oid, kinds=(Stream, Promise, Cell)):
        """The object a read handle names, after checking its origin is still allowed. Raises CmdError."""
        o = self._find(handle_id(oid), kinds)
        self._check_origin(o)
        return o

    def _check_origin(self, o):
        org = o.origin
        self._authorize(caller_from(org.get("caller")), org.get("command") or "?", org.get("resources") or [])

    def _by_secret(self, secret, cls, what):
        with self.cond:
            o = self.secrets.get(_secret(secret))
            if o is None or not isinstance(o, cls) or o.gone is not None:
                raise CmdError("not_found", f"no such {what} (it may have expired or been removed)")
            return o

    def subscribe(self, caller, cmd=None, args=None, handle=None, min_interval=0.0, client=None, machine=None):
        """What the transports call: watch read command `cmd` (with `args`) as `caller`, or a `handle`. One on
        another machine (`machine`, arguments naming one, a hub handle of a peer's) is followed there
        (grovylib/peercmds.py)."""
        if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not 0 <= min_interval <= 3600:
            raise CmdError("invalid", "min: seconds between messages, 0 to 3600")
        if machine is not None or getattr(self.store, "peers", None):
            from . import peercmds
            sub = peercmds.watch(self.store, caller, cmd, args if isinstance(args, dict) else None, handle,
                                 min_interval, client, machine)
            if sub is not None:
                return sub
        if handle is not None:
            return self.watch_handle(handle, min_interval, client, caller)
        if not isinstance(cmd, str):
            raise CmdError("invalid", "watch what? a read command (cmd) or a handle")
        if args is not None and not isinstance(args, dict):
            raise CmdError("invalid", "args: one JSON object of named fields")
        return self.watch_command(caller, cmd, args or {}, min_interval, client)

    def watch_handle(self, handle, min_interval=0.0, client=None, caller=None):
        """Watch a cell, stream or promise by its read handle. The origin is re-checked on every message."""
        o = self.access(handle)
        with self.cond:
            sub = Subscription(self, o, caller, min_interval, lambda: self._check_origin(o), client)
            self._count(caller, sub)
            o.subs.add(sub)
        return sub

    def get(self, handle):
        """A handle's current value and version: {"version", "value"}."""
        o = self.access(handle)
        with self.cond:
            return {"version": self.version(o.n), "value": o.snapshot()}

    def revoke(self, handle):
        """Remove an object now (the caretaker's switch): every copy of its handle stops working."""
        o = self._find(handle_id(handle))
        with self.cond:
            later = self._detach(o, CmdError("not_found", "removed")) if o.gone is None else None
        if later:
            later()

    def linger(self, oid, seconds):
        """Let object `oid` live at most `seconds` more: its TTL shortened (never lengthened), so what still reads it
        (a job's output its history pushed out) has time to finish. Gone already: nothing."""
        until = time.time() + float(seconds)
        with self.cond:
            o = self.streams.get(oid) or self.promises.get(oid) or self.cells.get(oid)
            if o is None or o.gone is not None or (o.expires is not None and o.expires <= until):
                return
            o.ttl, o.expires = float(seconds), until
            if isinstance(o, Stream) and o.qkey is not None:   # no longer its owner's: never in the way of new ones
                if not o.path:
                    self.quota.setdefault(o.qkey, [0, 0])[1] -= o.size - o.earliest
                self._quota_count(o, -1)
                self._quota_tidy(o.qkey)
                o.qkey, o.lingering = None, True
            if isinstance(o, Promise):
                self.dirty_files.add("promises")
            elif isinstance(o, Cell) and o.persistent:
                self.dirty_files.add("cells")
        if isinstance(o, Stream):
            with o.io:
                self._save_stream(o)
        else:
            self._flush()

    def sweep(self):
        """Drop what has outlived its TTL (the daemon's loop calls this). Decided under cond, files removed after."""
        t = time.time()
        with self.cond:
            later = [self._detach(o, CmdError("not_found", "expired"))
                     for table in (self.streams, self.promises, self.cells)
                     for o in [o for o in table.values() if o.expires is not None and o.expires < t]]
        for f in later:
            f()
        self._flush()

    # ------------------------------------------------------------ cells and promises
    def _flush(self):
        """Write promises.json / cells.json if they changed: the metas taken under cond, written (and fsynced)
        outside it, in order (save_lock)."""
        with self.save_lock:
            with self.cond:
                todo, self.dirty_files = self.dirty_files, set()
                promises = [p.meta() for p in self.promises.values()] if "promises" in todo else None
                cells = [c.meta() for c in self.cells.values() if c.persistent] if "cells" in todo else None
            if promises is not None:
                core.atomic_write_json(os.path.join(self.dir, "promises.json"), promises)
            if cells is not None:
                core.atomic_write_json(os.path.join(self.dir, "cells.json"), cells)

    def _values_room(self, extra):
        if self.vbytes + extra > VALUES_MAX:
            raise CmdError("unavailable", f"cells and promises hold too much ({VALUES_MAX >> 20} MB of values)")

    def cell_new(self, caller, command, value, resources=(), persistent=False, ttl=None):
        """A cell: (its read handle id, the Cell id that sets it). Persistent cells survive a restart."""
        value, size = _json_value(value, "value")
        c = Cell(secrets.token_hex(16), origin(caller, command, resources), None if persistent and ttl is None
                 else _ttl(ttl), value, bool(persistent))
        w = secrets.token_hex(16)
        c.whash = _secret(w)
        with self.cond:
            if len(self.cells) >= COUNT_MAX:
                raise CmdError("unavailable", f"too many cells ({COUNT_MAX})")
            self._values_room(size)
            c.vbytes = size
            self.vbytes += size
            c.n, c.changes = self._next(), 1
            self.cells[c.id], self.secrets[c.whash] = c, c
            if c.persistent:
                self.dirty_files.add("cells")
        self._flush()
        return c.id, w

    def cell_set(self, cell, value):
        """Set a cell (by its Cell id). Watchers hear only if the value changed. Returns its version."""
        value, size = _json_value(value, "value")
        c = self._by_secret(cell, Cell, "cell")
        self._check_origin(c)
        h = _hash(value)
        with self.cond:
            c.refresh()
            if h != c.hash:
                self._values_room(size - c.vbytes)
                self.vbytes += size - c.vbytes
                c.value, c.hash, c.vbytes = value, h, size
                self._bump(c)
                if c.persistent:
                    self.dirty_files.add("cells")
            v = self.version(c.n)
        self._flush()
        return v

    def promise_new(self, caller, command, resources=(), ttl=None):
        """A promise: (its read handle id, the Resolver id that settles it)."""
        p = Promise(secrets.token_hex(16), origin(caller, command, resources), _ttl(ttl))
        r = secrets.token_hex(16)
        p.whash = _secret(r)
        with self.cond:
            if len(self.promises) >= COUNT_MAX:
                raise CmdError("unavailable", f"too many promises ({COUNT_MAX})")
            p.n, p.changes = self._next(), 1
            self.promises[p.id], self.secrets[p.whash] = p, p
            self.dirty_files.add("promises")
        self._flush()
        return p.id, r

    def promise_settle(self, resolver, value=None, error=None, check=True):
        """Resolve (value) or reject (error: {"code", "message"}) once. A second time is a conflict. check=False:
        on the Resolver's authority alone (a plugin settling what it holds: its readers' access is re-checked anyway,
        and a grant revoked meanwhile must not leave it pending for ever)."""
        p = self._by_secret(resolver, Promise, "resolver")
        if check:
            self._check_origin(p)
        size = 0
        if error is not None:
            if not isinstance(error, dict) or error.get("code") not in registry.ERRORS:
                raise CmdError("invalid", "error: {code, message}, code one of " + ", ".join(registry.ERRORS))
            error = {"code": error["code"], "message": str(error.get("message") or "")[:2000]}
        else:
            value, size = _json_value(value, "value")
        with self.cond:
            if p.state != "pending":
                raise CmdError("conflict", f"already {p.state}", p.snapshot())
            self._values_room(size)
            p.vbytes = size
            self.vbytes += size
            p.state, p.value, p.error = ("rejected", None, error) if error is not None else ("resolved", value, None)
            self._bump(p)
            p.refresh()
            self.dirty_files.add("promises")
            snap = p.snapshot()
        self._flush()
        return snap

    def promise_get(self, pid, wait=0.0):
        """A promise's state ({state, value | error}, as its watch gives it): after its origin is checked, and, with
        `wait` (seconds), once it has settled or the wait is over (then still pending: never a guess)."""
        p = self.access(pid, (Promise,))
        end = time.monotonic() + max(0.0, float(wait or 0))
        with self.cond:
            while p.state == "pending" and p.gone is None:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            if p.gone is not None:
                raise p.gone
            return p.snapshot()

    # ------------------------------------------------------------ streams
    def _seg_path(self, sid, i):
        return os.path.join(self.sdir, f"{sid}.{i:06d}")

    def _stream_files(self, sid):
        """Every file of stream `sid` on disk (for tests and the start-up scan; never per removal)."""
        try:
            names = os.listdir(self.sdir)
        except OSError:
            return []
        return [os.path.join(self.sdir, n) for n in names if n.split(".")[0] == sid]

    def _save_stream(self, s):
        """Write `s`'s meta file: call with s.io held, never cond (taken here only to copy the meta)."""
        with self.cond:
            m = s.meta()
            if s.gone is not None:
                return
        core.atomic_write_json(os.path.join(self.sdir, s.id + ".json"), m)

    def _write(self, s, start, data):
        """Write `data` at offset `start` of byte stream `s` (s.io held, cond not). Returns the bytes written;
        raises CmdError (with how many in .data["written"]) when the disk refuses."""
        view, off, done = memoryview(data), start, 0
        while view:
            i, o = divmod(off, SEG)
            chunk = view[:SEG - o]
            try:
                fd = os.open(self._seg_path(s.id, i), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    while chunk:
                        k = os.write(fd, chunk)
                        off, done, chunk, view = off + k, done + k, chunk[k:], view[k:]
                finally:
                    os.close(fd)
            except OSError as e:
                raise CmdError("failed", f"writing the stream failed: {e.strerror or e}", {"written": done})
        return done

    def _verified_open(self, p):
        """An fd on path stream `p`'s file if it is still that file (same path once opened: no symlink swapped in,
        same device, inode, size, mtime and ctime), else a conflict. The caller closes it."""
        changed = CmdError("conflict", f"{p['path']} has changed since the stream was made (a file stream is its "
                                       "original bytes or nothing)", {"path": p["path"]})
        try:
            fd = os.open(p["path"], os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            raise changed
        if not (self._same(fd, p) and self._opened_as(fd, p["path"])):
            os.close(fd)
            raise changed
        return fd, changed

    @staticmethod
    def _opened_as(fd, path):
        """Whether fd is the file at `path` itself, reached without a symlink swapped in along the way. Where the
        system says which path an fd has (Linux: /proc/self/fd; macOS: F_GETPATH), that path must be `path`.
        Elsewhere (or without /proc), a weaker check: `path` is still canonical and names the same file (device
        and inode) as the fd."""
        got = _fd_path(fd)
        if got is not None:
            return got == path
        try:
            st, fst = os.stat(path), os.fstat(fd)
        except OSError:
            return False
        return os.path.realpath(path) == path and (st.st_dev, st.st_ino) == (fst.st_dev, fst.st_ino)

    @staticmethod
    def _same(fd, p):
        try:
            st = os.fstat(fd)
        except OSError:
            return False
        # ctime too: mtime can be set back by anyone who can write the file (utime); ctime can't
        return stat.S_ISREG(st.st_mode) and "ctime_ns" in p and \
            (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) == \
            (p["dev"], p["ino"], p["size"], p["mtime_ns"], p["ctime_ns"])

    def stream_new(self, caller, command="stream.new", resources=(), name=None, ctype=None, data=b"", open_=False,
                   path=None, ttl=None, inside=False, span=None, identity=None):
        """A stream: (its read handle id, its Writer id). From bytes (`data`, then closed unless `open_`), or from
        `path` (an absolute, canonical path to a regular file: served from disk, its original bytes or nothing).
        `span`: (offset, length) of that file only (a part of it: its bytes there, read from disk; the whole file
        must still be as it was, as for the whole). Past the end: cut at it.
        `identity`: (dev, ino, size, mtime_ns, ctime_ns) of the file as the caller saw it (the stat a span was
        computed from): another file there now, or this one changed since, is a conflict, never a part of it.
        `inside`: the Writer is this daemon's own (a plugin's), so an open stream fails when the daemon restarts."""
        name = core.safe_filename(name or (os.path.basename(path) if path else "stream"))
        ctype = ctype if isinstance(ctype, str) and ctype.strip() else "application/octet-stream"
        s = Stream(secrets.token_hex(16), origin(caller, command, resources), _ttl(ttl), name, ctype[:100])
        if s.qkey is not None and s.ttl > TTL_MAX_OTHERS:
            raise CmdError("invalid", f"ttl: at most {TTL_MAX_OTHERS} seconds ({TTL_MAX_OTHERS // 86400} days) for a "
                                      "stream not made by you")
        s.inside = bool(inside)
        w = secrets.token_hex(16)
        s.whash = _secret(w)
        data = b"" if path is not None else data
        if path is not None:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)   # a fifo must not block us
            except OSError as e:
                raise CmdError("not_found", f"{path}: {e.strerror or e}")
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise CmdError("invalid", f"{path}: not a regular file")
                if not self._opened_as(fd, path):   # what the grant saw (its realpath) is what we opened
                    raise CmdError("invalid", f"{path}: changed while being opened (a symlink?)")
            finally:
                os.close(fd)
            if identity is not None and tuple(identity) != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                                                            st.st_ctime_ns):
                raise CmdError("conflict", f"{path}: changed since it was read (replaced, or written to): call it "
                                           "again")
            s.path = {"path": path, "dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
                      "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}
            s.size = st.st_size
            if span is not None:
                off, length = span
                if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (off, length)):
                    raise CmdError("invalid", "offset and length: 0 or more")
                off = min(off, st.st_size)
                s.path["offset"], s.path["length"] = off, min(length, st.st_size - off)
                s.size = s.path["length"]
        elif not isinstance(data, (bytes, bytearray)):
            raise CmdError("invalid", "data: bytes")
        # Its state before any byte is written: a closed stream never drops the start of what it was given.
        s.state = "open" if open_ and path is None else "closed"
        data = bytes(data)
        with self.cond:
            if len(self.streams) >= COUNT_MAX:
                raise CmdError("unavailable", f"too many streams ({COUNT_MAX}): remove some, or wait for them to expire")
            if s.qkey is not None and self.quota.get(s.qkey, (0, 0))[0] >= STREAMS_PER_CALLER:
                raise CmdError("unavailable", f"too many streams of yours ({STREAMS_PER_CALLER}): remove some "
                                              "(stream.remove), or wait for them to expire")
            self._disk_room(s, len(data))
            self._disk_add(s, len(data))   # reserved now, written below (outside cond)
            self._quota_count(s, 1)        # (counted now: two at once can't both take the last place)
        try:
            os.makedirs(self.sdir, mode=0o700, exist_ok=True)
            with s.io:
                if data:
                    s.size = self._write(s, 0, data)
                    self._drop_window(s)
                core.atomic_write_json(os.path.join(self.sdir, s.id + ".json"), s.meta())
        except (CmdError, OSError) as e:   # nothing of it may stay: not its bytes, nor their count
            with self.cond:
                self._disk_add(s, -(len(data) - s.earliest))   # (what the window dropped was given back already)
                self._quota_count(s, -1)
            _unlink(self._stream_files(s.id))
            raise e if isinstance(e, CmdError) else CmdError("failed", f"writing the stream failed: {e.strerror or e}")
        with self.cond:
            s.n, s.changes = self._next(), 1
            self.streams[s.id], self.secrets[s.whash] = s, s
            self.invalidate("streams")
        return s.id, w

    def _disk_add(self, s, n):
        """Under cond: byte stream `s` keeps `n` more bytes on disk (less, if negative): the total, and its owner's."""
        self.disk += n
        if s.qkey is not None:
            self.quota.setdefault(s.qkey, [0, 0])[1] += n
            self._quota_tidy(s.qkey)

    def _quota_count(self, s, n):
        """Under cond: one stream more (or less) for its owner's share."""
        if s.qkey is not None:
            self.quota.setdefault(s.qkey, [0, 0])[0] += n
            self._quota_tidy(s.qkey)

    def _quota_tidy(self, k):
        if self.quota.get(k) == [0, 0]:
            del self.quota[k]

    def _disk_room(self, s, n):
        """Under cond: whether `n` more bytes fit in stream `s` and on the disk budget."""
        if s.size + n > STREAM_MAX:
            raise CmdError("invalid", f"stream too large (max {STREAM_MAX >> 20} MB)", {"size": s.size})
        if s.qkey is not None and self.quota.get(s.qkey, (0, 0))[1] + n > DISK_PER_CALLER:
            raise CmdError("unavailable", f"your streams hold too much ({DISK_PER_CALLER >> 20} MB): remove streams "
                                          "you're done with, or wait for them to expire")
        if self.disk + n > DISK_MAX:
            raise CmdError("unavailable", f"grovy's stream storage is full ({DISK_MAX >> 30} GB): remove streams "
                                          "you're done with, or wait for them to expire")

    def _drop_window(self, s):
        """s.io held: drop whole segments an open stream no longer keeps. Returns whether any were dropped."""
        with self.cond:
            drop = []
            # A removed stream's bytes were all given back by _detach; its removal unlinks them.
            while s.gone is None and s.state == "open" and s.size - (s.earliest + SEG) >= OPEN_WINDOW:
                drop.append(self._seg_path(s.id, s.earliest // SEG))
                s.earliest += SEG
                self._disk_add(s, -SEG)
        _unlink(drop)
        return bool(drop)

    def stream_send(self, writer, data, at=None):
        """Append `data` (bytes) with the stream's Writer. `at`: the offset you think it ends at (a reconnecting
        writer resuming): a mismatch is a conflict whose data says the real size."""
        s = self._by_secret(writer, Stream, "writer")
        self._check_origin(s)
        data = bytes(data or b"")
        with s.io:   # one append at a time on this stream; other streams and Store never wait for it
            with self.cond:
                if s.gone is not None:
                    raise s.gone
                if s.state != "open":
                    raise CmdError("conflict", f"the stream is {s.state}", s.snapshot())
                if at is not None and at != s.size:
                    raise CmdError("conflict", f"the stream is at {s.size}, not {at}", {"size": s.size})
                if not data:
                    return {"size": s.size}
                self._disk_room(s, len(data))
                self._disk_add(s, len(data))
                start = s.size
            err, written = None, 0
            try:
                written = self._write(s, start, data)
            except CmdError as e:
                err, written = e, e.data["written"]
            with self.cond:
                self._disk_add(s, -(len(data) - written))   # what wasn't written isn't kept
                if s.gone is not None:   # removed meanwhile: _detach counted only what it saw
                    self._disk_add(s, -written)
                s.size = start + written   # (what is on disk, also for the removal waiting on s.io)
                s.updated = time.time()
                s.refresh()
                self._bump(s)
                size = s.size
            if self._drop_window(s):
                self._save_stream(s)
        if err:
            raise CmdError(err.code, err.message, {"size": size})
        return {"size": size}

    def stream_finish(self, writer, error=None, check=True):
        """End the stream: closed, or failed with `error` (text) when the producer failed."""
        s = self._by_secret(writer, Stream, "writer")
        if check:   # (check=False: on the Writer's authority alone, as promise_settle)
            self._check_origin(s)
        with s.io:
            with self.cond:
                if s.state != "open":
                    raise CmdError("conflict", f"the stream is already {s.state}", s.snapshot())
                if error:
                    s.state, s.error = "failed", {"code": "failed", "message": str(error)[:2000]}
                else:
                    s.state = "closed"
                s.updated = time.time()
                s.refresh()
                self._bump(s)
                snap = s.snapshot()
            self._save_stream(s)
        return snap

    def stream_remove(self, writer):
        s = self._by_secret(writer, Stream, "writer")
        with self.cond:
            later = self._detach(s, CmdError("not_found", "the stream was removed")) if s.gone is None else None
        if later:
            later()

    def stream_list(self):
        """Every stream, oldest first: who made it, its state, size and bytes kept on disk (stream.list: yours)."""
        with self.cond:
            ss = sorted(self.streams.values(), key=lambda x: x.created)
            out = [dict(s.snapshot(), id=s.id, stream={"$stream": s.id}, created=s.created, expires=s.expires,
                        disk=0 if s.path else s.size - s.earliest, origin=s.origin) for s in ss]
        for d in out:
            d["who"] = caller_from(d.pop("origin").get("caller")).describe()
        return out

    def stream_remove_id(self, sid):
        """Remove stream `sid` now, by its id (stream.remove: yours alone, any stream)."""
        o = self._find(handle_id(sid), (Stream,))
        with self.cond:
            later = self._detach(o, CmdError("not_found", "the stream was removed")) if o.gone is None else None
        if later:
            later()

    def _gone(self, s, earliest):
        return CmdError("gone", f"bytes before offset {earliest} are no longer kept (an open stream keeps its last "
                                f"{OPEN_WINDOW >> 20} MB): read from {earliest}", {"earliest": earliest})

    def stream_chunks(self, sid, start=0, length=None, wait=0.0):
        """Read stream `sid` from offset `start`: (state, length, Chunks: the bytes, lazily, up to `length` of what
        is there now). `wait`: seconds to wait for more when an open stream has nothing past `start` yet.
        Raises CmdError: not_found, denied (origin), gone (before what is kept), conflict (a changed file), invalid.
        Iterating raises CmdError too, if the bytes go away or change while being read: stop there, the reader must
        never take what it got as the whole. Always close() the Chunks."""
        s = self.access(sid, (Stream,))
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise CmdError("invalid", "from: an offset, 0 or more")
        end_wait = time.monotonic() + max(0.0, float(wait or 0))
        with self.cond:
            while s.state == "open" and s.size <= start and s.gone is None:
                left = end_wait - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            if s.gone is not None:
                raise s.gone
            snap = s.snapshot()
            size, earliest, path = s.size, s.earliest, s.path
        if start < earliest:
            raise self._gone(s, earliest)
        if start > size:
            raise CmdError("invalid", f"from: past the end (the stream holds {size} bytes)", {"size": size})
        n = size - start if length is None else max(0, min(length, size - start))
        if path:
            fd, changed = self._verified_open(path)

            base = int(path.get("offset") or 0)   # (a part of the file: its bytes from there)

            def gen():
                off, left = start + base, n
                while left > 0:
                    b = os.pread(fd, min(left, 1 << 16), off)
                    if not b or not self._same(fd, path):
                        raise changed
                    yield b
                    off, left = off + len(b), left - len(b)
                if not self._same(fd, path):
                    raise changed
            return snap, n, Chunks(gen(), fd)

        def gen():
            off, left = start, n
            while left > 0:
                i, o = divmod(off, SEG)
                try:
                    with open(self._seg_path(s.id, i), "rb") as f:
                        f.seek(o)
                        b = f.read(min(left, SEG - o, 1 << 16))
                except OSError:
                    b = b""
                if not b:   # dropped from the window (or removed) while we read
                    with self.cond:
                        if s.gone is not None:
                            raise s.gone
                        raise self._gone(s, s.earliest)
                yield b
                off, left = off + len(b), left - len(b)
        return snap, n, Chunks(gen())

    def stream_read(self, sid, start=0, length=READ_MAX, wait=0.0):
        """stream_chunks, gathered: {"data": bytes, "from", "next", "eof", and the stream's state}."""
        length = max(0, min(int(length), READ_MAX))
        snap, n, chunks = self.stream_chunks(sid, start, length, wait)
        with chunks:
            data = b"".join(chunks)
        return dict(snap, data=data, next=start + len(data), eof=snap["state"] != "open" and start + len(data) >= snap["size"],
                    **{"from": start})

    # ------------------------------------------------------------ persistence (at start, before anyone else)
    def _load(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        t = time.time()
        for m in self._read_list("promises.json"):
            try:
                p = Promise(m["id"], m["origin"], m.get("ttl"))
                p.expires, p.whash = m.get("expires"), m["whash"]
                p.state, p.value, p.error = m["state"], m.get("value"), m.get("error")
                p.vbytes = len(json.dumps(p.value, ensure_ascii=False).encode()) if p.value is not None else 0
            except (KeyError, TypeError, ValueError):
                continue
            if not core.ID_RE.fullmatch(str(p.id)) or (p.expires is not None and p.expires < t):
                continue
            if p.state == "pending":   # never resurrected: whoever waited asks again
                p.state, p.error = "rejected", dict(INTERRUPTED)
            p.n, p.changes = self._next(), 1
            self.promises[p.id] = p
            self.secrets[p.whash] = p
            self.vbytes += p.vbytes
        for m in self._read_list("cells.json"):
            try:
                c = Cell(m["id"], m["origin"], m.get("ttl"), m.get("value"), True)
                c.expires, c.whash = m.get("expires"), m["whash"]
                c.vbytes = len(json.dumps(c.value, ensure_ascii=False).encode())
            except (KeyError, TypeError, ValueError):
                continue
            if core.ID_RE.fullmatch(str(c.id)) and (c.expires is None or c.expires >= t):
                c.n, c.changes = self._next(), 1
                self.cells[c.id] = c
                self.secrets[c.whash] = c
                self.vbytes += c.vbytes
        try:
            names = os.listdir(self.sdir)
        except OSError:
            names = []
        segs = {}
        for n in names:
            sid, _, rest = n.partition(".")
            if rest.isdigit():
                segs.setdefault(sid, []).append(int(rest))
        for n in names:
            sid = n[:-5]
            if not (n.endswith(".json") and core.ID_RE.fullmatch(sid)):
                continue
            m = core.read_json(os.path.join(self.sdir, n), None)
            try:
                s = Stream(sid, m["origin"], m.get("ttl"), m["name"], m["type"])
                s.expires, s.whash, s.state, s.error = m.get("expires"), m["whash"], m["state"], m.get("error")
                s.earliest, s.path, s.inside = int(m.get("earliest") or 0), m.get("path"), bool(m.get("inside"))
                s.created, s.updated = m.get("created") or t, m.get("updated") or t
                if m.get("lingering") is True:
                    s.qkey, s.lingering = None, True
            except (KeyError, TypeError, ValueError):
                s = None
            mine = sorted(segs.get(sid, []))
            if s is not None and not s.path:
                if mine:   # the window unlinks segments before rewriting the meta: a crash in between left it behind
                    s.earliest = max(s.earliest, mine[0] * SEG)
                stale = [i for i in mine if i * SEG < s.earliest]   # before what it keeps: not kept, nor counted
                _unlink([self._seg_path(sid, i) for i in stale])
                mine = [i for i in mine if i * SEG >= s.earliest]
                s.size = s.earliest
                if mine:   # what is on disk is what was written (a torn last append included)
                    try:
                        last = self._seg_path(sid, mine[-1])
                        s.size = mine[-1] * SEG + os.path.getsize(last)
                        if s.ttl is not None:   # appends refresh its TTL without rewriting the meta: their time
                            s.expires = max(s.expires or 0, os.path.getmtime(last) + s.ttl)   # is the last segment's
                    except OSError:
                        pass
            if s is None or (s.expires is not None and s.expires < t):
                _unlink([os.path.join(self.sdir, n)] + [self._seg_path(sid, i) for i in mine])
                continue
            if s.path:
                s.size = int(s.path.get("length", s.path.get("size")) or 0)
            else:
                self._disk_add(s, s.size - s.earliest)
            self._quota_count(s, 1)
            if s.state == "open" and s.inside:   # its Writer was the old daemon: readers keep what was written
                s.state, s.error = "failed", dict(INTERRUPTED)
                core.atomic_write_json(os.path.join(self.sdir, n), s.meta())
            s.n, s.changes = self._next(), 1
            self.streams[sid] = s
            self.secrets[s.whash] = s
        for n in names:   # segments without a stream (a crash between unlinks)
            if n.split(".")[0] not in self.streams and not n.endswith(".json"):
                _unlink([os.path.join(self.sdir, n)])
        if self.promises:
            self.dirty_files.add("promises")
            self._flush()

    def _read_list(self, name):
        got = core.read_json(os.path.join(self.dir, name), [])
        return [m for m in got if isinstance(m, dict)] if isinstance(got, list) else []


def b64(data):
    return base64.b64encode(data).decode()


def unb64(text, what="data"):
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        raise CmdError("invalid", f"{what}: not base64")
