"""Watches that compose (docs/commands.md §3 "Watches compose", §5 "What first-class functions give").

A watch **spec** says what to follow, on the server:

    {"cmd": "session.get", "args": {"session": "t1"}}     a read command (objects.py's derived watch)
    {"handle": ID}                                        a cell, stream or promise
    {"every": "5m"}                                       time: a Watch<Time> (seconds since the epoch), every 5 min
    {"zip": [SPEC, SPEC, ...]}                            [a, b, ...]: changes when any part does (2 to 8 parts)

and any of them may add `"filter": FN` (Fn<T, Bool>: only values it gives true for) and `"map": FN` (Fn<T, U>), in
that order: twig functions (source or core, compiled and checked at the boundary, grovylib/fns.py), run here, in the
daemon, with FUEL_WATCH each, outside every lock. A mapped watch says "changed" only when the function's **output**
changes, which is what makes edges free for rules. A part that fails gives its function an Err value
({"$err": ...}) rather than ending the watch; a part no longer allowed ends it (its last message is the error).

Messages are {"version", "result"} ({"version", "error"} for a part that can't be read, unmapped); the transports
(socket `watch` with `spec`, `GET /api/watch?spec=`, `grovy watch --spec / --map / --filter / --every`,
`grovy.watch(spec=...)`) pass them on as they do any watch. Rules (grovylib/rules.py) follow the same specs.
"""
import hashlib
import json
import threading
import time

from . import fns, twig
from .registry import CmdError

ZIP_MAX = 8
PARTS_MAX = 16   # leaves (commands, handles, times) in one spec, nested zips included: each is a subscription
DEPTH_MAX = 4
EVERY_MIN, EVERY_MAX = 1.0, 7 * 86400
KEYS = {"cmd", "args", "handle", "every", "zip", "map", "filter", "machine"}   # (machine: where cmd runs)
_UNSET = object()


def _h(v):
    return hashlib.sha256(twig.dumps(v).encode()).hexdigest()


def seconds(v):
    """An interval: seconds (a number) or a duration ("5m", "1h30m")."""
    if isinstance(v, str):
        got = twig.run(["twig", 1, ["call", "duration", ["lit", v]]])
        if fns.is_err(got):
            raise CmdError("invalid", f"every: {got['$err']['message']}")
        v = got
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not EVERY_MIN <= v <= EVERY_MAX:
        raise CmdError("invalid", f"every: an interval from {EVERY_MIN:g} s to a week, e.g. \"5m\"")
    return float(v)


def value_of(m):
    """What a message says, as a twig value: the result (or a handle's value), or an Err."""
    if "error" in m:
        e = m["error"] if isinstance(m["error"], dict) else {}
        return {"$err": {"code": str(e.get("code") or "failed"), "message": str(e.get("message") or "")}}
    return m.get("result", m.get("value"))


class TimeSub:
    """Watch<Time>: the time now, at once and then every `every` seconds."""

    def __init__(self, objs, every, client=None, caller=None):
        self.objs, self.every, self.client = objs, every, client
        self.opened, self.cause, self.final = time.monotonic(), None, False
        self.due = time.monotonic()
        self.closed = threading.Event()
        self.counted = None
        objs.count_part(caller, self)   # against the caller's watch caps, like any part

    def next(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.closed.is_set():
                return {"end": True}
            now = time.monotonic()
            if now >= self.due:
                self.due = max(self.due + self.every, now + self.every / 2)
                with self.objs.cond:
                    v = self.objs.version(self.objs._next())
                return {"version": v, "result": round(time.time(), 3)}
            wait = self.due - now
            if end is not None:
                if now >= end:
                    return None
                wait = min(wait, end - now)
            self.closed.wait(wait)

    def close(self):
        if not self.closed.is_set():
            self.closed.set()
            self.objs.uncount_part(self)


class MapSub:
    """`filter` then `map` over another watch: says "changed" only when the output changes."""

    def __init__(self, inner, map_core=None, filter_core=None, env=None, who=None):
        self.inner, self.map, self.filter, self.env, self.who = inner, map_core, filter_core, env, who
        self.client, self.opened = getattr(inner, "client", None), time.monotonic()
        self.last, self.cause = None, None

    @property
    def final(self):
        return getattr(self.inner, "final", False)

    def next(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if end is None else max(0.0, end - time.monotonic())
            m = self.inner.next(left)
            if m is None or m.get("end"):
                return m
            if "error" in m and self.final:   # no longer allowed / removed: the end, whatever the function says
                return m
            v, failed = value_of(m), False
            if self.filter is not None:
                ok = fns.run(self.filter, v, self.env, fns.FUEL_WATCH, self.who)
                if ok is False:
                    if end is not None and time.monotonic() >= end:
                        return None
                    continue
                if ok is not True:   # never a guess: the condition's failure is what the watch says
                    v, failed = {"$err": {"code": "invalid", "message": "filter: " + fns.describe(ok)}}, True
            if self.map is not None and not failed:
                v = fns.run(self.map, v, self.env, fns.FUEL_WATCH, self.who)
            h = _h(v)
            if h == self.last:
                if end is not None and time.monotonic() >= end:
                    return None
                continue
            self.last, self.cause = h, getattr(self.inner, "cause", None)
            return {"version": m.get("version"), "result": v}

    def close(self):
        self.inner.close()


class ZipSub:
    """[a, b, ...] of several watches: the first once every part has a value, then at every change of any."""

    def __init__(self, objs, parts, client=None):
        self.objs, self.parts, self.client = objs, parts, client
        self.opened, self.cause, self.final, self.done = time.monotonic(), None, False, False
        self.vals = [_UNSET] * len(parts)

    def next(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.done:
                return {"end": True}
            changed, cause = False, None
            for i, p in enumerate(self.parts):
                m = p.next(timeout=0)
                if m is None:
                    continue
                if m.get("end"):
                    self.done = True
                    return {"end": True}
                if "error" in m and getattr(p, "final", False):
                    self.final = self.done = True
                    return m
                self.vals[i], changed = value_of(m), True
                c = getattr(p, "cause", None)
                if c and (cause is None or len(c) > len(cause)):
                    cause = c
            if changed and all(v is not _UNSET for v in self.vals):
                self.cause = cause
                with self.objs.cond:
                    v = self.objs.version(self.objs._next())
                return {"version": v, "result": list(self.vals)}
            now = time.monotonic()
            if end is not None and now >= end:
                return None
            with self.objs.cond:   # every part's change notifies this condition (a time part: at most 0.25 s late)
                self.objs.cond.wait(0.25 if end is None else min(0.25, end - now))

    def close(self):
        self.done = True
        for p in self.parts:
            p.close()


def _fn(store, spec, key, cmd_name):
    """A spec's map or filter, compiled; checked against the command's result schema when it declares one."""
    returns = None
    if cmd_name:
        c = store.registry.get(cmd_name)
        returns = getattr(c, "returns", None) if c is not None else None
    try:
        return fns.compile_fn(spec[key], returns if returns is not None else {}, path=key)
    except fns.FnError as e:
        raise CmdError("invalid", f"watch: {e}", {"errors": e.errors} if e.errors else None)


def check(store, spec, depth=0):
    """Validate a spec's shape and compile its functions; returns it with cores in place of sources. Raises CmdError
    (nothing is subscribed)."""
    if not isinstance(spec, dict) or not spec:
        raise CmdError("invalid", "watch spec: an object: {cmd, args} | {handle} | {every} | {zip: [...]}, "
                                  "with map / filter")
    extra = set(spec) - KEYS
    if extra:
        raise CmdError("invalid", f"watch spec: unknown {', '.join(sorted(extra))} (known: {', '.join(sorted(KEYS))})")
    kinds = [k for k in ("cmd", "handle", "every", "zip") if k in spec]
    if len(kinds) != 1:
        raise CmdError("invalid", "watch spec: exactly one of cmd, handle, every, zip")
    if depth > DEPTH_MAX:
        raise CmdError("invalid", f"watch spec: nested more than {DEPTH_MAX} deep")
    out = dict(spec)
    if "args" in spec and ("cmd" not in spec or not isinstance(spec["args"], dict)):
        raise CmdError("invalid", "watch spec: args (an object) goes with cmd")
    if "machine" in spec and ("cmd" not in spec or not isinstance(spec["machine"], str)):
        raise CmdError("invalid", "watch spec: machine (a machine's name) goes with cmd")
    if "every" in spec:
        out["every"] = seconds(spec["every"])
    if "zip" in spec:
        z = spec["zip"]
        if not isinstance(z, list) or not 2 <= len(z) <= ZIP_MAX:
            raise CmdError("invalid", f"watch spec: zip takes 2 to {ZIP_MAX} specs")
        out["zip"] = [check(store, x, depth + 1) for x in z]
    for k in ("filter", "map"):
        if spec.get(k) is not None:
            out[k] = _fn(store, spec, k, spec.get("cmd"))
    if depth == 0 and leaves(out) > PARTS_MAX:
        raise CmdError("invalid", f"watch spec: at most {PARTS_MAX} parts in all (commands, handles, times)")
    return out


def leaves(spec):
    return sum(leaves(x) for x in spec["zip"]) if "zip" in spec else 1


def open_spec(store, caller, spec, min_interval=0.0, client=None, checked=False, env=None):
    """Subscribe to a spec as `caller` (each read command or handle authorized as it always is). Returns an object
    with next(timeout) / close() like objects.Subscription. Raises CmdError."""
    if not checked:
        spec = check(store, spec)
    objs = store.objects
    if "zip" in spec:
        parts = []
        try:
            for x in spec["zip"]:
                parts.append(open_spec(store, caller, x, min_interval, client, True, env))
        except CmdError:
            for p in parts:
                p.close()
            raise
        sub = ZipSub(objs, parts, client)
    elif "every" in spec:
        sub = TimeSub(objs, spec["every"], client, caller)
    elif "handle" in spec:
        sub = objs.subscribe(caller, handle=spec["handle"], min_interval=min_interval, client=client)
    else:
        sub = objs.subscribe(caller, spec["cmd"], spec.get("args") or {}, min_interval=min_interval, client=client,
                             machine=spec.get("machine"))
    if spec.get("map") is not None or spec.get("filter") is not None:
        sub = MapSub(sub, spec.get("map"), spec.get("filter"), env, fns.budget_key(caller))
    return sub


def subscribe(store, caller, cmd=None, args=None, handle=None, min_interval=0.0, client=None, spec=None,
              map=None, filter=None, machine=None):   # noqa: A002
    """What the transports call: a plain watch (objects.subscribe, as before) or a spec, with map/filter.
    `machine`: the command's machine (another machine's: grovylib/peercmds.py)."""
    if spec is None and map is None and filter is None:
        return store.objects.subscribe(caller, cmd, args, handle, min_interval, client, machine)
    if machine is not None and spec is not None:
        raise CmdError("invalid", "machine: a spec says it in its own cmd parts")
    if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not 0 <= min_interval <= 3600:
        raise CmdError("invalid", "min: seconds between messages, 0 to 3600")
    if spec is None:
        if handle is not None:
            spec = {"handle": handle}
        elif isinstance(cmd, str):
            spec = {"cmd": cmd, "args": args or {}, **({"machine": machine} if machine is not None else {})}
        else:
            raise CmdError("invalid", "watch what? a read command (cmd), a handle, or a spec")
    elif cmd is not None or handle is not None:
        raise CmdError("invalid", "a spec, or cmd/handle: not both")
    if not isinstance(spec, dict):
        raise CmdError("invalid", "spec: a JSON object")
    spec = dict(spec)
    for k, v in (("map", map), ("filter", filter)):
        if v is not None:
            if spec.get(k) is not None:
                raise CmdError("invalid", f"{k}: given twice")
            spec[k] = v
    return open_spec(store, caller, spec, min_interval, client)
