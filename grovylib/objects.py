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

Locks: `self.cond` (an RLock's Condition) guards everything here. Store.lock may be held when taking it (touch),
never the other way round: nothing here calls into Store or a command while holding it.
"""
import base64
import hashlib
import json
import os
import secrets
import stat
import threading
import time

from . import core, registry
from .registry import CmdError

SEG = 1 << 20                  # a byte stream lives on disk in segments of this size (dropped whole)
STREAM_MAX = 100 << 20         # bytes one stream may hold (today's upload limit)
OPEN_WINDOW = 16 << 20         # an open stream keeps at least its last 16 MB; reading before that is `gone`
DISK_MAX = 1 << 30             # all byte streams together
READ_MAX = 1 << 20             # bytes in one stream.get answer
TTL = 24 * 3600                # default lifetime, after the last activity
TTL_MAX = 30 * 24 * 3600
VALUE_MAX = 256 * 1024         # JSON bytes in a cell's or a promise's value
COUNT_MAX = 10000              # streams, promises, cells: each
RECOMPUTE_EVERY = 0.1          # a derived watch is recomputed at most this often (invalidations in between coalesce)
KINDS = ("$watch", "$stream", "$promise")
INTERRUPTED = {"code": "failed", "message": "interrupted: grovyd restarted before it finished"}


def _hash(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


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
    return {"principal": c.principal, "session": c.session, "cwd": c.cwd}


def caller_from(d):
    d = d if isinstance(d, dict) else {}
    return registry.Caller(str(d.get("principal") or "unknown"), d.get("session"), d.get("cwd"))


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
    try:
        size = len(json.dumps(v, ensure_ascii=False).encode())
    except (TypeError, ValueError):
        raise CmdError("invalid", f"{what}: not a JSON value")
    if size > VALUE_MAX:
        raise CmdError("invalid", f"{what}: too large ({size} bytes of JSON, max {VALUE_MAX})")
    return json.loads(json.dumps(v))   # a copy nobody else holds


class _Obj:
    kind = "?"

    def __init__(self, oid, origin_, ttl):
        self.id, self.origin, self.ttl = oid, origin_, ttl
        self.expires = None if ttl is None else time.time() + ttl
        self.n = 0           # version n of the current value
        self.changes = 0     # bumped on every change a watcher should hear about
        self.gone = None     # a CmdError once removed or expired: watchers get it as their last message
        self.subs = set()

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
        self.path = None       # a path-backed stream: {path, dev, ino, size, mtime_ns}
        self.inside = False    # its Writer lives in this daemon (a plugin's): it can't outlive a restart
        self.created = self.updated = time.time()

    def snapshot(self):
        d = {"state": self.state, "size": self.size, "earliest": self.earliest, "name": self.name, "type": self.type}
        if self.error:
            d["error"] = self.error
        return d

    def meta(self):
        return {"id": self.id, "origin": self.origin, "ttl": self.ttl, "expires": self.expires, "name": self.name,
                "type": self.type, "state": self.state, "error": self.error, "earliest": self.earliest,
                "path": self.path, "inside": self.inside, "created": self.created, "updated": self.updated,
                "whash": self.whash, "size": self.size if self.path else None}


class Derived:
    """One computation of a read command, shared by every watcher with the same command, arguments and principal
    (or by everyone, for a command declared caller_independent)."""
    kind = "derived"

    def __init__(self, key, name, args, deps):
        self.key, self.name, self.args, self.deps = key, name, args, deps
        self.value = self.hash = None
        self.n = self.changes = 0
        self.dirty, self.computed, self.gone = False, 0.0, None
        self.subs, self.volatile = set(), []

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

    def next(self, timeout=None):
        """The next message, None if nothing changed within `timeout` seconds, or {"end": True} once it is over
        (closed, or after its last message: no longer allowed, or its object removed)."""
        o = self.objs
        end = None if timeout is None else time.monotonic() + timeout
        while True:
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
                        return None
                    waits = [x for x in (None if end is None else end - now, due - now if changed else None)
                             if x is not None]
                    o.cond.wait(min(waits) if waits else None)
                grants, changes, gone = o.grants_gen, t.changes, t.gone
                version, value = o.version(t.n), t.snapshot()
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
            self.closed = True
            self.target.subs.discard(self)
            if isinstance(self.target, Derived) and not self.target.subs:
                o._drop_derived(self.target)
            o.cond.notify_all()


class Objects:
    def __init__(self, store, sdir):
        self.store, self.dir = store, sdir
        self.sdir = os.path.join(sdir, "streams")
        self.cond = threading.Condition(threading.RLock())
        self.epoch = secrets.token_hex(4)   # new at every start: a version from before never matches
        self.n = 0
        self.keyver = {}      # invalidation key -> n of its last touch (under Store.lock)
        self.derived = {}     # (command, args, principal) -> Derived
        self.by_dep = {}      # invalidation key -> {Derived}
        self.streams, self.promises, self.cells = {}, {}, {}
        self.secrets = {}     # hash of a Writer / Resolver / Cell id -> its object
        self.disk = 0         # bytes byte streams keep on disk
        self.grants_gen = 0
        self.worker = None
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
        critical section, and invalidates the watches that depend on them."""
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
        the recomputation happens on the worker thread, and watchers hear only if the value really changed."""
        with self.cond:
            if "*" in keys:
                targets = list(self.derived.values())
            else:
                targets = [d for k in keys for d in self.by_dep.get(k, ())]
            for d in targets:
                d.dirty = True
            if targets:
                self.cond.notify_all()

    def grants_changed(self):
        """Grants changed (phase 2 calls this): every live subscription re-checks its authorization at once; one no
        longer allowed gets a last "changed" whose reading is `denied`. Derived values are recomputed too."""
        with self.cond:
            self.grants_gen += 1
            for d in self.derived.values():
                d.dirty = True
            self.cond.notify_all()

    @staticmethod
    def _deps(cmd, args):
        dep = getattr(cmd, "depends", None)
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

    def watch_command(self, caller, name, args, min_interval=0.0, client=None):
        """Watch read command `name` with `args`, as `caller`. Raises CmdError if it can't be called now."""
        reg = self.store.registry
        cmd = reg.get(name) if isinstance(name, str) else None
        if cmd is None:
            reg.call(self.store, name, args, caller)   # its not_found, with near names
            raise CmdError("not_found", f"no command {name!r}")
        if not cmd.read:
            raise CmdError("invalid", f"{name} isn't a read command: only those can be watched")
        info = {}
        with self.cond:
            n0 = self._next()
        value = {"result": reg.call(self.store, name, args, caller, info=info)}   # raises: nothing to watch
        rargs, resources = info.get("args") or {}, info.get("resources") or []
        principal = "*" if getattr(cmd, "caller_independent", False) else json.dumps(caller_json(caller), sort_keys=True)
        key = (name, json.dumps(rargs, sort_keys=True), principal)
        with self.cond:
            d = self.derived.get(key)
            h = _change_hash(value, cmd.volatile)
            if d is None:
                d = self.derived[key] = Derived(key, name, rargs, self._deps(cmd, rargs))
                d.volatile = cmd.volatile
                d.value, d.hash, d.n, d.changes, d.computed = value, h, n0, 1, time.monotonic()
                for k in d.deps:
                    self.by_dep.setdefault(k, set()).add(d)
            elif h != d.hash and n0 > d.n:   # ours is newer
                d.value, d.hash, d.n = value, h, n0
                d.changes += 1
                self.cond.notify_all()

            def check():
                if cmd.user_only and not caller.is_user:
                    raise CmdError("denied", f"{name} is yours alone")
                self._authorize(caller, name, resources)
            sub = Subscription(self, d, caller, min_interval, check, client)
            d.subs.add(sub)
            self._start_worker()
        return sub

    def _bump(self, o):
        """Under the lock: `o` changed; its watchers (and watches over stream.get on it) hear."""
        o.n, o.changes = self._next(), o.changes + 1
        if isinstance(o, Stream):
            self.invalidate("stream:" + o.id)
        self.cond.notify_all()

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
        reg = self.store.registry
        while True:
            with self.cond:
                while True:
                    now = time.monotonic()
                    due = [d for d in self.derived.values() if d.dirty and d.subs]
                    ready = [d for d in due if now - d.computed >= RECOMPUTE_EVERY]
                    if ready:
                        break
                    if not self.derived:
                        self.worker = None
                        return
                    self.cond.wait(min((RECOMPUTE_EVERY - (now - d.computed) for d in due), default=None))
                d = ready[0]
                d.dirty, d.computed = False, now
                n0 = self._next()
                caller = next(iter(d.subs)).caller
            try:
                value = {"result": reg.call(self.store, d.name, d.args, caller)}
            except CmdError as e:
                value = e.to_json()
            except Exception as e:   # never the worker's end
                value = CmdError("failed", f"{d.name}: {type(e).__name__}: {e}").to_json()
            h = _change_hash(value, d.volatile)
            with self.cond:
                if h != d.hash:
                    d.value, d.hash = value, h
                    d.changes += 1
                    self.cond.notify_all()
                d.n = n0   # (unchanged value: a fresher version, silently)

    # ------------------------------------------------------------ handles
    def _find(self, oid, kinds=(Stream, Promise, Cell)):
        with self.cond:
            for table, cls in ((self.streams, Stream), (self.promises, Promise), (self.cells, Cell)):
                o = table.get(oid) if cls in kinds and isinstance(oid, str) else None
                if o is not None and o.expires is not None and o.expires < time.time():
                    self._remove(o, CmdError("not_found", "expired"))
                    o = None
                if o is not None:
                    return o
        raise CmdError("not_found", "no such handle (it may have expired or been removed)")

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

    def subscribe(self, caller, cmd=None, args=None, handle=None, min_interval=0.0, client=None):
        """What the transports call: watch read command `cmd` (with `args`) as `caller`, or a `handle`."""
        if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not 0 <= min_interval <= 3600:
            raise CmdError("invalid", "min: seconds between messages, 0 to 3600")
        if handle is not None:
            return self.watch_handle(handle, min_interval, client)
        if not isinstance(cmd, str):
            raise CmdError("invalid", "watch what? a read command (cmd) or a handle")
        if args is not None and not isinstance(args, dict):
            raise CmdError("invalid", "args: one JSON object of named fields")
        return self.watch_command(caller, cmd, args or {}, min_interval, client)

    def watch_handle(self, handle, min_interval=0.0, client=None):
        """Watch a cell, stream or promise by its read handle. The origin is re-checked on every message."""
        o = self.access(handle)
        with self.cond:
            sub = Subscription(self, o, None, min_interval, lambda: self._check_origin(o), client)
            o.subs.add(sub)
        return sub

    def get(self, handle):
        """A handle's current value and version: {"version", "value"}."""
        o = self.access(handle)
        with self.cond:
            return {"version": self.version(o.n), "value": o.snapshot()}

    def _remove(self, o, why):
        """Under the lock: forget `o` (and its files); its watchers get `why` as their last message."""
        o.gone = why
        for table in (self.streams, self.promises, self.cells):
            if table.get(o.id) is o:
                del table[o.id]
        if getattr(o, "whash", None):
            self.secrets.pop(o.whash, None)
        if isinstance(o, Stream):
            if not o.path:
                self.disk -= o.size - o.earliest
            for f in self._stream_files(o.id):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        elif isinstance(o, Promise):
            self._save_promises()
        elif isinstance(o, Cell) and o.persistent:
            self._save_cells()
        if isinstance(o, Stream):
            self.invalidate("stream:" + o.id)
        self.cond.notify_all()

    def revoke(self, handle):
        """Remove an object now (the caretaker's switch): every copy of its handle stops working."""
        o = self._find(handle_id(handle))
        with self.cond:
            self._remove(o, CmdError("not_found", "removed"))

    def sweep(self):
        """Drop what has outlived its TTL (the daemon's loop calls this)."""
        t = time.time()
        with self.cond:
            for table in (self.streams, self.promises, self.cells):
                for o in [o for o in table.values() if o.expires is not None and o.expires < t]:
                    self._remove(o, CmdError("not_found", "expired"))

    # ------------------------------------------------------------ cells
    def cell_new(self, caller, command, value, resources=(), persistent=False, ttl=None):
        """A cell: (its read handle id, the Cell id that sets it). Persistent cells survive a restart."""
        value = _json_value(value, "value")
        c = Cell(secrets.token_hex(16), origin(caller, command, resources), None if persistent and ttl is None
                 else _ttl(ttl), value, bool(persistent))
        w = secrets.token_hex(16)
        c.whash = _secret(w)
        with self.cond:
            if len(self.cells) >= COUNT_MAX:
                raise CmdError("unavailable", f"too many cells ({COUNT_MAX})")
            c.n, c.changes = self._next(), 1
            self.cells[c.id], self.secrets[c.whash] = c, c
            if c.persistent:
                self._save_cells()
        return c.id, w

    def cell_set(self, cell, value):
        """Set a cell (by its Cell id). Watchers hear only if the value changed. Returns its version."""
        value = _json_value(value, "value")
        c = self._by_secret(cell, Cell, "cell")
        self._check_origin(c)
        h = _hash(value)
        with self.cond:
            c.refresh()
            if h != c.hash:
                c.value, c.hash = value, h
                self._bump(c)
                if c.persistent:
                    self._save_cells()
            return self.version(c.n)

    # ------------------------------------------------------------ promises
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
            self._save_promises()
        return p.id, r

    def promise_settle(self, resolver, value=None, error=None):
        """Resolve (value) or reject (error: {"code", "message"}) once. A second time is a conflict."""
        p = self._by_secret(resolver, Promise, "resolver")
        self._check_origin(p)
        if error is not None:
            if not isinstance(error, dict) or error.get("code") not in registry.ERRORS:
                raise CmdError("invalid", "error: {code, message}, code one of " + ", ".join(registry.ERRORS))
            error = {"code": error["code"], "message": str(error.get("message") or "")[:2000]}
        else:
            value = _json_value(value, "value")
        with self.cond:
            if p.state != "pending":
                raise CmdError("conflict", f"already {p.state}", p.snapshot())
            p.state, p.value, p.error = ("rejected", None, error) if error is not None else ("resolved", value, None)
            self._bump(p)
            p.refresh()
            self._save_promises()
            return p.snapshot()

    def _save_promises(self):
        core.atomic_write_json(os.path.join(self.dir, "promises.json"), [p.meta() for p in self.promises.values()])

    def _save_cells(self):
        core.atomic_write_json(os.path.join(self.dir, "cells.json"),
                               [c.meta() for c in self.cells.values() if c.persistent])

    # ------------------------------------------------------------ streams
    def _seg_path(self, sid, i):
        return os.path.join(self.sdir, f"{sid}.{i:06d}")

    def _stream_files(self, sid):
        try:
            names = os.listdir(self.sdir)
        except OSError:
            return []
        return [os.path.join(self.sdir, n) for n in names if n.split(".")[0] == sid]

    def _save_stream(self, s):
        core.atomic_write_json(os.path.join(self.sdir, s.id + ".json"), s.meta())

    def stream_new(self, caller, command="stream.new", resources=(), name=None, ctype=None, data=b"", open_=False,
                   path=None, ttl=None, inside=False):
        """A stream: (its read handle id, its Writer id). From bytes (`data`, then closed unless `open_`), or from
        `path` (an absolute, canonical path to a regular file: served from disk, its original bytes or nothing).
        `inside`: the Writer is this daemon's own (a plugin's), so an open stream fails when the daemon restarts."""
        name = core.safe_filename(name or (os.path.basename(path) if path else "stream"))
        ctype = ctype if isinstance(ctype, str) and ctype.strip() else "application/octet-stream"
        s = Stream(secrets.token_hex(16), origin(caller, command, resources), _ttl(ttl), name, ctype[:100])
        s.inside = bool(inside)
        w = secrets.token_hex(16)
        s.whash = _secret(w)
        if path is not None:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)   # a fifo must not block us
            except OSError as e:
                raise CmdError("not_found", f"{path}: {e.strerror or e}")
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
            if not stat.S_ISREG(st.st_mode):
                raise CmdError("invalid", f"{path}: not a regular file")
            s.path = {"path": path, "dev": st.st_dev, "ino": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
            s.size, s.state = st.st_size, "closed"
        elif not isinstance(data, (bytes, bytearray)):
            raise CmdError("invalid", "data: bytes")
        with self.cond:
            if len(self.streams) >= COUNT_MAX:
                raise CmdError("unavailable", f"too many streams ({COUNT_MAX}): remove some, or wait for them to expire")
            os.makedirs(self.sdir, mode=0o700, exist_ok=True)
            if data:
                self._append(s, bytes(data))
            if path is None and not open_:
                s.state = "closed"
            s.n, s.changes = self._next(), 1
            self._save_stream(s)
            self.streams[s.id], self.secrets[s.whash] = s, s
        return s.id, w

    def _append(self, s, data):
        """Under the lock: write `data` at the end of byte stream `s`; drop what falls out of an open one's window."""
        if s.size + len(data) > STREAM_MAX:
            raise CmdError("invalid", f"stream too large (max {STREAM_MAX >> 20} MB)", {"size": s.size})
        if self.disk + len(data) > DISK_MAX:
            raise CmdError("unavailable", f"grovy's stream storage is full ({DISK_MAX >> 30} GB): remove streams "
                                          "you're done with, or wait for them to expire")
        view = memoryview(data)
        while view:
            i, off = divmod(s.size, SEG)
            chunk = view[:SEG - off]
            fd = os.open(self._seg_path(s.id, i), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                while chunk:
                    k = os.write(fd, chunk)
                    s.size += k
                    self.disk += k
                    chunk, view = chunk[k:], view[k:]
            except OSError as e:
                raise CmdError("failed", f"writing the stream failed: {e.strerror or e}", {"size": s.size})
            finally:
                os.close(fd)
        dropped = False
        while s.state == "open" and s.size - (s.earliest + SEG) >= OPEN_WINDOW:
            try:
                os.unlink(self._seg_path(s.id, s.earliest // SEG))
            except OSError:
                pass
            s.earliest += SEG
            self.disk -= SEG
            dropped = True
        if dropped:
            self._save_stream(s)

    def stream_send(self, writer, data, at=None):
        """Append `data` (bytes) with the stream's Writer. `at`: the offset you think it ends at (a reconnecting
        writer resuming): a mismatch is a conflict whose data says the real size."""
        s = self._by_secret(writer, Stream, "writer")
        self._check_origin(s)
        with self.cond:
            if s.state != "open":
                raise CmdError("conflict", f"the stream is {s.state}", s.snapshot())
            if at is not None and at != s.size:
                raise CmdError("conflict", f"the stream is at {s.size}, not {at}", {"size": s.size})
            if data:
                try:
                    self._append(s, bytes(data))
                finally:
                    s.updated = time.time()
                    s.refresh()
                    self._bump(s)
            return {"size": s.size}

    def stream_finish(self, writer, error=None):
        """End the stream: closed, or failed with `error` (text) when the producer failed."""
        s = self._by_secret(writer, Stream, "writer")
        self._check_origin(s)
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
            self._save_stream(s)
            return s.snapshot()

    def stream_remove(self, writer):
        s = self._by_secret(writer, Stream, "writer")
        with self.cond:
            self._remove(s, CmdError("not_found", "the stream was removed"))

    def _gone(self, s, earliest):
        return CmdError("gone", f"bytes before offset {earliest} are no longer kept (an open stream keeps its last "
                                f"{OPEN_WINDOW >> 20} MB): read from {earliest}", {"earliest": earliest})

    def _path_fd(self, p):
        """An open fd on a path stream's file, if it still holds the original bytes; else a conflict."""
        changed = CmdError("conflict", f"{p['path']} has changed since the stream was made (a file stream is its "
                                       "original bytes or nothing)", {"path": p["path"]})
        try:
            fd = os.open(p["path"], os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            raise changed
        if not self._same(fd, p):
            os.close(fd)
            raise changed
        return fd, changed

    @staticmethod
    def _same(fd, p):
        try:
            st = os.fstat(fd)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == \
            (p["dev"], p["ino"], p["size"], p["mtime_ns"])

    def stream_chunks(self, sid, start=0, length=None, wait=0.0):
        """Read stream `sid` from offset `start`: (state, a generator of byte chunks for up to `length` bytes of
        what is there now). `wait`: seconds to wait for more when an open stream has nothing past `start` yet.
        Raises CmdError: not_found, denied (origin), gone (before what is kept), conflict (a changed file), invalid.
        The generator raises CmdError too, if the bytes go away or change while being read: stop there, the
        reader must never take what it got as the whole."""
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
            fd, changed = self._path_fd(path)

            def gen():
                try:
                    off, left = start, n
                    while left > 0:
                        b = os.pread(fd, min(left, 1 << 16), off)
                        if not b or not self._same(fd, path):
                            raise changed
                        yield b
                        off, left = off + len(b), left - len(b)
                    if not self._same(fd, path):
                        raise changed
                finally:
                    os.close(fd)
        else:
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
        return snap, n, gen()

    def stream_read(self, sid, start=0, length=READ_MAX, wait=0.0):
        """stream_chunks, gathered: {"data": bytes, "from", "next", "eof", and the stream's state}."""
        length = max(0, min(int(length), READ_MAX))
        snap, n, chunks = self.stream_chunks(sid, start, length, wait)
        data = b"".join(chunks)
        return dict(snap, data=data, next=start + len(data), eof=snap["state"] != "open" and start + len(data) >= snap["size"],
                    **{"from": start})

    # ------------------------------------------------------------ persistence
    def _load(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        t = time.time()
        for m in self._read_list("promises.json"):
            try:
                p = Promise(m["id"], m["origin"], m.get("ttl"))
                p.expires, p.whash = m.get("expires"), m["whash"]
                p.state, p.value, p.error = m["state"], m.get("value"), m.get("error")
            except (KeyError, TypeError):
                continue
            if not core.ID_RE.fullmatch(str(p.id)) or (p.expires is not None and p.expires < t):
                continue
            if p.state == "pending":   # never resurrected: whoever waited asks again
                p.state, p.error = "rejected", dict(INTERRUPTED)
            p.n, p.changes = self._next(), 1
            self.promises[p.id] = p
            self.secrets[p.whash] = p
        for m in self._read_list("cells.json"):
            try:
                c = Cell(m["id"], m["origin"], m.get("ttl"), m.get("value"), True)
                c.expires, c.whash = m.get("expires"), m["whash"]
            except (KeyError, TypeError):
                continue
            if core.ID_RE.fullmatch(str(c.id)) and (c.expires is None or c.expires >= t):
                c.n, c.changes = self._next(), 1
                self.cells[c.id] = c
                self.secrets[c.whash] = c
        try:
            names = os.listdir(self.sdir)
        except OSError:
            names = []
        metas = {n[:-5] for n in names if n.endswith(".json") and core.ID_RE.fullmatch(n[:-5])}
        for sid in metas:
            m = core.read_json(os.path.join(self.sdir, sid + ".json"), None)
            try:
                s = Stream(sid, m["origin"], m.get("ttl"), m["name"], m["type"])
                s.expires, s.whash, s.state, s.error = m.get("expires"), m["whash"], m["state"], m.get("error")
                s.earliest, s.path, s.inside = int(m.get("earliest") or 0), m.get("path"), bool(m.get("inside"))
                s.created, s.updated = m.get("created") or t, m.get("updated") or t
            except (KeyError, TypeError, ValueError):
                s = None
            if s is None or (s.expires is not None and s.expires < t):
                for f in self._stream_files(sid):
                    try:
                        os.unlink(f)
                    except OSError:
                        pass
                continue
            if s.path:
                s.size = int(s.path.get("size") or 0)
            else:   # what is on disk is what was written (a torn last append included)
                segs = sorted(int(n.split(".")[1]) for n in names if n.startswith(sid + ".")
                              and n.split(".")[1].isdigit())
                s.size = s.earliest
                if segs:
                    try:
                        s.size = segs[-1] * SEG + os.path.getsize(self._seg_path(sid, segs[-1]))
                    except OSError:
                        pass
                self.disk += s.size - s.earliest
            if s.state == "open" and s.inside:   # its Writer was the old daemon: readers keep what was written
                s.state, s.error = "failed", dict(INTERRUPTED)
                self._save_stream(s)
            s.n, s.changes = self._next(), 1
            self.streams[sid] = s
            self.secrets[s.whash] = s
        for n in names:   # segments without a stream (a crash between unlinks)
            if n.split(".")[0] not in self.streams and not n.endswith(".json"):
                try:
                    os.unlink(os.path.join(self.sdir, n))
                except OSError:
                    pass
        if self.promises:
            self._save_promises()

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
