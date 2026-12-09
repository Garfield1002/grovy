"""`machine.*`: the machines grovy reaches and what each says about itself (DESIGN.md, "Machines").

    machine.list   this machine and each peer: whether it answers (online, connecting, stale, offline), when it last
                   did, its grovy version where known
    machine.get    this machine now: cpu, load, memory, disks, uptime, each Known (unknown, with why, when this
                   system can't tell); another machine's with `machine` beside the arguments (grovylib/peercmds.py)

The numbers come from grovylib/hostinfo.py (the only host-specific code). They are **quantised with a dead band**: a
field's value moves only when the measurement is at least its STEP away from the value last given (and is then
rounded), so a watch over machine.get says "changed" on a real change, not on every flicker. `uptime` is volatile
(not a change). A sampler thread measures every SAMPLE_EVERY seconds while a watch depends on `machine`
(objects.watched) and invalidates that key when a value moved; without one nothing runs, and a call measures then.
"""
import json
import threading
import time

from . import hostinfo, peercmds

SAMPLE_EVERY = 2.0      # seconds between measurements while something watches machine.get
IDLE_STOP = 10.0        # the sampler stops this long after the last watch on it went
FRESH = 1.0             # a measurement younger than this is reused by a call
CPU_WINDOW = (0.25, 10.0)   # the CPU share is over the time since the previous reading: at least, at most this
MIB = 1 << 20
# The dead band of each kind of value: it moves only when the measurement is this far from what was last given.
STEP = {"cpu": 5, "load": 0.1, "memory": 64 * MIB, "disk": 256 * MIB}
KNOWN_INT = {"type": ["integer", "object"], "description": "a number, or {\"$unknown\": {reason}}"}


def unknown(reason):
    return {"$unknown": {"reason": reason}}


def _known(schema):
    """Known<T> in grovy's schema subset: T, or the object {"$unknown": {reason}} (no tagged form fits it)."""
    t = schema.get("type")
    return dict(schema, type=(t if isinstance(t, list) else [t]) + ["object"])


DISK = {"type": "object", "additionalProperties": False, "required": ["mount", "total", "free"], "properties": {
    "mount": {"type": "string"}, "total": KNOWN_INT, "free": dict(KNOWN_INT, description="bytes you can still use")}}
GET_RETURNS = {"type": "object", "additionalProperties": False, "required": [
        "name", "version", "cores", "cpu", "load", "memory", "disks", "uptime"], "properties": {
    "name": {"type": "string", "description": "its host name"},
    "version": _known({"type": "string"}),
    "cores": KNOWN_INT,
    "cpu": dict(KNOWN_INT, description="percent of all cores busy lately (0-100)"),
    "load": _known({"type": "array", "items": {"type": "number"}, "description": "1, 5 and 15 minute averages"}),
    "memory": {"type": "object", "additionalProperties": False, "required": ["total", "available"],
               "properties": {"total": KNOWN_INT, "available": KNOWN_INT}},
    "disks": _known({"type": "array", "items": DISK}),
    "uptime": dict(KNOWN_INT, description="seconds since it started (not a change for a watch)")}}
LIST_ITEM = {"type": "object", "additionalProperties": False, "required": [
        "name", "here", "state", "last_seen", "error", "version"], "properties": {
    "name": {"type": "string"}, "here": {"type": "boolean", "description": "this machine (the one answering)"},
    "state": {"enum": ["online", "connecting", "stale", "offline"]},
    "last_seen": {"type": ["integer", "null"], "description": "when it last answered (seconds, to the minute)"},
    "error": {"type": ["string", "null"]}, "version": _known({"type": "string"})}}


# ------------------------------------------------------------------ measuring
def _band(prev, raw, step, q):
    """The value to give: the previous one while `raw` is within `step` of it, else `raw` rounded to `q`."""
    if prev is not None and abs(raw - prev) < step:
        return prev
    return int(raw // q * q) if isinstance(q, int) else round(round(raw / q) * q, 6)


class Machine:
    """This daemon's measurements: one per store, shared by every caller (they're the same for all)."""

    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.cpu_prev = None    # (monotonic, busy, total)
        self.shown = {}         # field key -> the value last given (the dead band's centre)
        self.value, self.at = None, 0.0
        self.thread = None
        self.version = None     # Known<str>, read once (it changes only with a restart)
        self.host = hostinfo    # where the numbers come from (read(), cpu_times()): a test gives its own

    def _version(self):
        if self.version is None:
            from . import update
            try:
                v = update.current_version()
            except Exception:
                v = None
            self.version = v if isinstance(v, str) and v else unknown("not a git checkout with tags")
        return self.version

    def _cpu(self, raw):
        """CPU share since the previous reading (a fresh pair of readings if that is too old or too recent)."""
        now = time.monotonic()
        prev = self.cpu_prev
        if prev is None or now - prev[0] > CPU_WINDOW[1]:
            time.sleep(CPU_WINDOW[0])
            prev, raw, now = (now, *raw), self.host.cpu_times(), time.monotonic()
            if raw is None:
                return None
        elif now - prev[0] < CPU_WINDOW[0]:
            return self.shown.get("cpu")
        self.cpu_prev = (now, *raw)
        busy, total = raw[0] - prev[1], raw[1] - prev[2]
        if total <= 0:
            return self.shown.get("cpu")
        return max(0.0, min(100.0, 100.0 * busy / total))

    def _q(self, key, raw, kind, q):
        v = _band(self.shown.get(key), raw, STEP[kind], q)
        self.shown[key] = v
        return v

    def measure(self):
        """A new measurement (under self.lock): machine.get's value."""
        h = self.host.read()
        why = h.get("unknown") or {}
        out = {"name": peercmds.hub_name(), "version": self._version()}
        out["cores"] = h["cores"] if isinstance(h.get("cores"), int) else unknown(why.get("cores", "unknown"))
        cpu = self._cpu(h["cpu"]) if h.get("cpu") is not None else None
        if cpu is None:
            self.cpu_prev = None
            out["cpu"] = unknown(why.get("cpu", "measuring: ask again in a moment"))
        else:
            out["cpu"] = self._q("cpu", cpu, "cpu", 1)
        load = h.get("load")
        out["load"] = [self._q(f"load{i}", float(x), "load", 0.1) for i, x in enumerate(load)] if load \
            else unknown(why.get("load", "unknown"))
        mem = h.get("memory")
        m_why = unknown(why.get("memory", "unknown"))
        out["memory"] = {"total": self._q("mem.total", mem[0], "memory", MIB) if mem else m_why,
                         "available": self._q("mem.avail", mem[1], "memory", MIB) if mem else m_why}
        ds = h.get("disks")
        if ds is None:
            out["disks"] = unknown(why.get("disks", "unknown"))
        else:
            out["disks"] = [{"mount": m,
                             "total": self._q("disk.total:" + m, t, "disk", MIB) if t is not None
                             else unknown("couldn't read its size"),
                             "free": self._q("disk.free:" + m, f, "disk", MIB) if f is not None
                             else unknown("couldn't read its size")} for m, t, f in ds]
        up = h.get("uptime")
        out["uptime"] = int(up) if up is not None else unknown(why.get("uptime", "unknown"))
        return out

    def get(self):
        with self.lock:
            if self.value is None or time.monotonic() - self.at >= FRESH:
                self.value, self.at = self.measure(), time.monotonic()
            self._start()
            return json.loads(json.dumps(self.value))

    # -- the sampler
    def _start(self):
        """Under self.lock: a sampler while (or in case) something watches machine.get."""
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, name="grovy-machine", daemon=True)
            self.thread.start()

    def _run(self):
        quiet = 0.0
        me = threading.current_thread()
        while True:
            time.sleep(SAMPLE_EVERY)
            objs = getattr(self.store, "objects", None)
            if objs is None or not objs.watched("machine"):
                quiet += SAMPLE_EVERY
                if quiet >= IDLE_STOP:
                    with self.lock:
                        if self.thread is me:
                            self.thread = None
                    return
                continue
            quiet = 0.0
            try:
                with self.lock:
                    old = self.value
                    self.value, self.at = self.measure(), time.monotonic()
                    changed = old is None or dict(old, uptime=0) != dict(self.value, uptime=0)
            except Exception as e:   # never the sampler's end: the next round tries again
                print(f"grovyd: machine sampler: {type(e).__name__}: {e}", flush=True)
                continue
            if changed:
                objs.invalidate("machine")


_lock = threading.Lock()


def machine_of(store):
    with _lock:
        m = getattr(store, "machine_state", None)
        if m is None:
            m = store.machine_state = Machine(store)
        return m


# ------------------------------------------------------------------ commands
def machine_get(call):
    return machine_of(call.store).get()


def machine_list(call):
    st = call.store
    out = [{"name": peercmds.hub_name(), "here": True, "state": "online", "last_seen": None, "error": None,
            "version": machine_of(st)._version()}]
    ps = peercmds._peers(st)
    for p in (list(ps.peers.values()) if ps else []):
        s = p.status()
        seen = s.get("last_seen")
        out.append({"name": p.name, "here": False, "state": s["state"],
                    "last_seen": int(seen // 60 * 60) if isinstance(seen, (int, float)) else None,
                    "error": s.get("error") if isinstance(s.get("error"), str) else None,
                    "version": unknown(f"ask it: machine.get --machine {p.name}")})
    return out


def define(reg):
    reg.define("machine.list", machine_list, read=True, caller_independent=True, depends=["peers"],
               returns={"type": "array", "items": LIST_ITEM}, columns=["name", "state", "last_seen", "error"],
               doc="This machine and the other machines it reaches (grovy peer ls): whether each answers (online; "
                   "connecting; stale: its lists fail; offline), when it last did, and its grovy version if known.")
    reg.define("machine.get", machine_get, read=True, caller_independent=True, depends=["machine"],
               volatile=["uptime"], returns=GET_RETURNS,
               doc="This machine now: cpu (percent busy), load, memory, disks and uptime, each a number or "
                   "unknown with why. Values move in steps (cpu 5 points, load 0.1, memory 64 MB, disks 256 MB), so "
                   "a watch says changed only on a real change. Another machine's: --machine NAME.")

