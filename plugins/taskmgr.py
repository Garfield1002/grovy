"""grovy's built-in task manager: the processes running in grovy's sessions (docs/DESIGN.md, "Task manager"). Through
the plugin Api only, like any plugin; another machine's are its own grovyd's (`--machine pc`, forwarded by the hub).

Commands:
    taskmgr.process.list {session?, where?, sort_by?}   the processes in each session's pane process tree (read,
                                                        watchable): [{process, pid, session, parent, name, argv,
                                                        state, cpu, rss, started}]
    taskmgr.process.get  {process}                      one of them (read, watchable)
    taskmgr.process.stop {process, force?}              SIGTERM; with force, SIGKILL if it is still there after
                                                        FORCE_GRACE seconds (destructive)

What it reaches. A process is listed (and `taskmgr:process` resolves) only while it is in the process tree of one of
this grovyd's session panes (the pane's process and its descendants): never anything else on the machine, never
grovyd, its ancestors (the tmux server, when it runs in one) or a pane's parent (the tmux server), and never what a
process in a pane detached from it (a double fork or setsid reparents it out of the tree). A pane's own process
(every window and split pane's; the session's Claude when Claude is it, as grovy starts it) is listed but not stopped
here: session.stop stops a session. With a GROVY_CLAUDE wrapper that doesn't exec Claude, Claude is the wrapper's
child, an ordinary process here. Command lines (they may hold secrets) are shown only to the user, the process's own
session and a session that started it (grovy.mine); others get them as unknown.

Identity. A process is named SESSION/PID@START: START is when it started (an opaque token from the system), so a pid
the system has given to another process since is never mistaken for it: that id is not_found. stop checks it again
right before each signal (with a pidfd where the system has one, so the check and the signal name the same process).
The id names the session it belongs to, so a call naming a process names that session too (in_session): grants on it
apply (`taskmgr.process.stop(t1)`, `taskmgr.process.stop(self/*)`), and stopping another session's process asks you
first by default, unless a session stops its own or one in a session it started (other_session="ask_sessions", as
for session.stop).

Values. cpu is the percent of one core it used over the sampling window (more than 100 with several busy threads),
rss its resident memory in bytes; both are whole numbers (points, MB) that move only past a dead band of STEP, so
a watch says "changed"
when something really changed, not on every flicker. A value the system doesn't give is {"$unknown": {reason}},
never a guess: cpu is over the time since each process's previous reading, and one not seen before gets a second
reading of its own CPU_WINDOW[0] later; unknown ("measuring") only where no interval could be measured. Watching: the list depends on the key
`taskmgr`; a sampler measures every SAMPLE_EVERY seconds only while a watch depends on it (grovy.watched), and
invalidates it when the list changed (a process appeared, exited, or a value moved a step).

The host-specific code is the HOST section (read(), cmdline() and signal()): Linux's /proc. Elsewhere every command answers
`unavailable`, saying why. No command starts a process (a contained session would escape its container through one);
so there is no output to give either: a process's output belongs to whoever started it.
"""
import os
import signal as _signal
import threading
import time

SAMPLE_EVERY = 2.0          # seconds between measurements while something watches the list
IDLE_STOP = 10.0            # the sampler stops this long after the last watch on it went
FRESH = 1.0                 # a measurement younger than this is reused by a call
CPU_WINDOW = (0.25, 10.0)   # cpu is over the time since the previous reading: at least, at most this
MIB = 1 << 20
STEP = {"cpu": 5, "rss": 4 * MIB}   # the dead band: a value moves only when the measurement is this far from it
FORCE_GRACE = 5.0           # stop with force: seconds after SIGTERM before SIGKILL
WAIT_GONE = 2.0             # stop: how long it looks for the process to go, to say whether it did
ARGV_MAX = (256, 8192)      # argument count and total characters shown of a command line (more is cut, and says so)


def unknown(reason):
    return {"$unknown": {"reason": reason}}


def _known(schema):
    t = schema.get("type")
    return dict(schema, type=(t if isinstance(t, list) else [t]) + ["object"],
                description=(schema.get("description", "") + " (or {\"$unknown\": {reason}})").strip())


PROCESS = {"type": "object", "additionalProperties": False, "required": [
        "process", "pid", "session", "parent", "name", "argv", "state", "cpu", "rss", "started"], "properties": {
    "process": {"type": "string", "description": "its id, SESSION/PID@START (taskmgr:process)"},
    "pid": {"type": "integer"},
    "session": {"type": "string", "description": "the session whose pane tree it is in"},
    "parent": {"type": "integer", "description": "its parent's pid"},
    "name": _known({"type": "string", "description": "the program's name, as the system gives it"}),
    "argv": _known({"type": "array", "items": {"type": "string"}, "description": "its command line"}),
    "state": _known({"type": "string", "description": "running, sleeping, waiting (on the disk), stopped, zombie "
                                                       "(exited, not yet collected by its parent), idle or other"}),
    "cpu": _known({"type": "integer", "description": "percent of one core over the last few seconds"}),
    "rss": _known({"type": "integer", "description": "resident memory, bytes", "format": "bytes"}),
    "started": _known({"type": "integer", "description": "when it started, seconds since the epoch",
                       "format": "time"})}}
STOPPED = {"type": "object", "additionalProperties": False, "required": ["process", "signals", "gone"], "properties": {
    "process": {"type": "string"},
    "signals": {"type": "array", "items": {"enum": ["TERM", "KILL"]}, "description": "what was sent, in order"},
    "gone": {"type": "boolean", "description": "it had exited when the command answered (false: still there)"}}}


class Unavailable(Exception):
    pass


class Refused(Exception):
    """The system refused to signal it (another user's process)."""


# ------------------------------------------------------------------ HOST: Linux /proc (the only system-specific part)
_STATES = {"R": "running", "S": "sleeping", "D": "waiting", "Z": "zombie", "T": "stopped", "t": "stopped",
           "I": "idle"}
_host = {}


def _boot():
    if "btime" not in _host:
        try:
            with open("/proc/stat", "rb") as f:
                _host["btime"] = next((int(x.split()[1]) for x in f if x.startswith(b"btime ")), None)
        except OSError:
            _host["btime"] = None
        _host["hz"] = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        _host["page"] = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    return _host


def read(pids=None):
    """{pid: {ppid, start, name, state, cpu_time, rss, started}} for the processes now (pids: only those).
    `start` identifies the process with its pid (never None: one without it is left out); any other field the system
    doesn't give is None, with why in `why` ({field: reason}). A process that vanished while being read is left out.
    Raises Unavailable where processes can't be read at all."""
    if not os.path.isdir("/proc/self"):
        raise Unavailable("this system has no /proc: taskmgr can't see its processes")
    h = _boot()
    if pids is None:
        try:
            pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
        except OSError as e:
            raise Unavailable(f"/proc can't be listed: {e}")
    out = {}
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                st = f.read()
        except OSError:
            continue   # gone (or never was)
        try:
            i, j = st.index(b"("), st.rindex(b")")
            name = st[i + 1:j].decode("utf-8", "replace")
            f = st[j + 2:].split()
            rec = {"ppid": int(f[1]), "start": int(f[19]), "name": name, "state": _STATES.get(f[0].decode(), "other"),
                   "cpu_time": (int(f[11]) + int(f[12])) / h["hz"], "rss": int(f[21]) * h["page"], "why": {}}
        except (ValueError, IndexError):
            continue
        rec["started"] = int(h["btime"] + rec["start"] / h["hz"]) if h["btime"] is not None else None
        if rec["started"] is None:
            rec["why"]["started"] = "the system's boot time can't be read"
        out[pid] = rec
    return out


def cmdline(pid, zombie=False):
    """(argv, None) for process `pid`, or (None, why) when the system doesn't give it."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read(ARGV_MAX[1] + 1)
    except OSError as e:
        return None, f"its command line can't be read ({e.strerror or e})"
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0")]
    if argv and argv[-1] == "":
        argv.pop()
    if len(raw) > ARGV_MAX[1] or len(argv) > ARGV_MAX[0]:
        argv = argv[:ARGV_MAX[0]] + ["…(cut)"]
    if not argv:
        return None, ("it has exited (a zombie): no command line" if zombie
                      else "the system gives no command line for it")
    return argv, None


def signal(pid, start, sig):
    """Send `sig` ("TERM" or "KILL") to process `pid` if it is still the one that started at `start`: True if sent,
    False if it is gone (or the pid is another process's now). With a pidfd, the check and the signal can't name two
    different processes."""
    num = {"TERM": _signal.SIGTERM, "KILL": _signal.SIGKILL}[sig]
    fd = None
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    except (AttributeError, OSError):
        fd = None   # no pidfd here: a check then kill (a pid reused in between is the one race left)
    try:
        cur = read([pid]).get(pid)
        if cur is None or cur["start"] != start:
            return False
        if fd is not None:
            _signal.pidfd_send_signal(fd, num)
        else:
            os.kill(pid, num)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        raise Refused(f"the system won't let grovyd signal process {pid} (it belongs to another user)")
    finally:
        if fd is not None:
            os.close(fd)


# ------------------------------------------------------------------ trees
def owners(procs, panes):
    """{pid: session} of every process in a pane's tree. Never grovyd, its ancestors or a pane's parent (the tmux
    server), nor anything below them."""
    off = set()
    p = os.getpid()
    while p > 1 and p not in off:
        off.add(p)
        p = procs[p]["ppid"] if p in procs else 0
    off |= {procs[r]["ppid"] for r in panes if r in procs}
    children = {}
    for pid, r in procs.items():
        children.setdefault(r["ppid"], []).append(pid)
    out = {}
    for root, sess in sorted(panes.items()):
        if root not in procs:
            continue
        stack = [root]
        while stack:
            x = stack.pop()
            if x in out or x in off:
                continue
            out[x] = sess
            stack.extend(children.get(x, ()))
    return out


def clock():
    return time.monotonic()


def _band(prev, raw, step, q):
    if prev is not None and abs(raw - prev) < step:
        return prev
    return int(raw // q * q)


class Sampler:
    """The measurements: one per grovyd, shared by every caller."""

    def __init__(self, grovy):
        self.grovy = grovy
        self.lock = threading.Lock()
        self.base = None   # {(pid, start): (monotonic, cpu_time)}: each process's previous reading
        self.shown = {}                        # (pid, start) -> {"cpu", "rss"} last given (the dead band's centre)
        self.value, self.at = None, 0.0
        self.thread, self.called = None, 0.0

    def measure(self):
        """A new measurement (under self.lock). cpu is over the time since each process's previous reading (kept
        per process); one not seen before (or not for over CPU_WINDOW[1]) gets a second reading of its own
        CPU_WINDOW[0] later."""
        panes = self.grovy.panes()
        # A reading's window is from before its scan to after it: cpu time read during a long /proc scan is then
        # never counted over a shorter interval (a busy loop read 500%). `at` is (scan started, scan ended).
        t0 = clock()
        procs = read()
        now = clock()
        own = owners(procs, panes)
        base = self.base or {}
        at = {p: (t0, now) for p in own}
        new = [p for p in own if (p, procs[p]["start"]) not in base
               or now - base[(p, procs[p]["start"])][0] > CPU_WINDOW[1]]
        fresh = {(p, procs[p]["start"]) for p in new}
        if new:
            for p in new:
                base[(p, procs[p]["start"])] = (t0, procs[p]["cpu_time"])
            time.sleep(CPU_WINDOW[0])
            t1 = clock()
            again = read(new)
            then = clock()
            for p in new:
                if p in again and again[p]["start"] == procs[p]["start"]:
                    procs[p], at[p] = again[p], (t1, then)
                else:
                    own.pop(p, None)   # it exited in between
        out, shown, nbase = [], {}, {}
        for pid in sorted(own, key=lambda p: (own[p], p)):
            r = procs[pid]
            key = (pid, r["start"])
            old = self.shown.get(key, {})
            b0, c0 = base.get(key, (None, None))
            dt = at[pid][1] - b0 if b0 is not None else 0   # (from before the earlier scan to after this one)
            if b0 is not None and dt < CPU_WINDOW[0] and key not in fresh:
                cpu = old.get("cpu") if old.get("cpu") is not None else unknown("measuring: ask again in a moment")
                nbase[key] = (b0, c0)   # too soon to measure again: keep the earlier reading as the baseline
            elif b0 is None or dt <= 0:
                cpu = unknown("measuring: ask again in a moment")
                nbase[key] = (at[pid][0], r["cpu_time"])
            else:
                cpu = _band(old.get("cpu"), max(0.0, 100.0 * (r["cpu_time"] - c0) / dt), STEP["cpu"], 1)
                nbase[key] = (at[pid][0], r["cpu_time"])
            rss = _band(old.get("rss"), r["rss"], STEP["rss"], MIB)
            shown[key] = {"cpu": cpu if isinstance(cpu, int) else None, "rss": rss}
            why = r["why"]
            argv, no = cmdline(pid, r["state"] == "zombie")
            out.append({"process": f"{own[pid]}/{pid}@{r['start']}", "pid": pid, "session": own[pid],
                        "parent": r["ppid"], "name": r["name"],
                        "argv": argv if argv is not None else unknown(no),
                        "state": r["state"], "cpu": cpu, "rss": rss,
                        "started": r["started"] if r["started"] is not None else unknown(why.get("started", "unknown"))})
        self.base, self.shown = nbase, shown
        return out

    def get(self, need=None):
        """The list now (a copy; a measurement younger than FRESH is reused, unless it lacks `need`, an id). A new
        measurement that differs from the one before invalidates the key, as the sampler's does: a call between two
        of its rounds can't take a change away from the watchers."""
        changed = False
        with self.lock:
            self.called = time.monotonic()
            if (self.value is None or time.monotonic() - self.at >= FRESH
                    or (need is not None and not any(p["process"] == need for p in self.value))):
                old = self.value
                self.value, self.at = self.measure(), time.monotonic()
                changed = old is not None and old != self.value
            self._start()
            out = [dict(p, argv=list(p["argv"]) if isinstance(p["argv"], list) else p["argv"]) for p in self.value]
        if changed:
            self.grovy.invalidate("taskmgr")
        return out

    def stale(self):
        with self.lock:
            self.at = 0.0

    def _start(self):
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, name="grovy-taskmgr", daemon=True)
            self.thread.start()

    def _run(self):
        quiet, me = 0.0, threading.current_thread()
        while True:
            time.sleep(SAMPLE_EVERY)
            try:
                watched = self.grovy.watched("taskmgr")
            except RuntimeError:   # the plugin was unloaded
                return
            if not watched:
                quiet += SAMPLE_EVERY
                if quiet >= IDLE_STOP:
                    with self.lock:   # (a call just now may be a watch being set up: it isn't counted yet)
                        if time.monotonic() - self.called < IDLE_STOP:
                            quiet = 0.0
                            continue
                        if self.thread is me:
                            self.thread = None
                    return
                continue
            quiet = 0.0
            try:
                with self.lock:
                    old = self.value
                    self.value, self.at = self.measure(), time.monotonic()
                    changed = old != self.value
            except Exception as e:   # never the sampler's end: the next round tries again
                self.grovy.log(f"sampler: {type(e).__name__}: {e}")
                continue
            if changed:
                try:
                    self.grovy.invalidate("taskmgr")
                except RuntimeError:
                    return


def parse(value, call=None):
    """(session or None, pid, start or None) from SESSION/PID@START, SESSION/PID, PID@START or PID (self/PID: the
    calling session's). Raises ValueError."""
    sess, _, rest = value.rpartition("/")
    pid, _, start = rest.partition("@")
    if sess == "self":
        sess = getattr(getattr(call, "caller", None), "self_name", None)
        if not sess:
            raise ValueError("'self' only means something inside a grovy session")
    if not pid.isdigit() or int(pid) <= 0 or (start and not start.isdigit()) or len(pid) > 10 or len(start) > 20:
        raise ValueError(f"{value!r}: a process is SESSION/PID@START (as taskmgr process list gives it), or a pid")
    return sess or None, int(pid), int(start) if start else None


def search_hits(result, q):
    """search.find's processes (docs/DESIGN.md, "Search"): every word in the name, the command line or the session."""
    out = []
    for p in result:
        name = p["name"] if isinstance(p.get("name"), str) else "?"
        argv = " ".join(p["argv"]) if isinstance(p.get("argv"), list) else ""
        score = q.match(name, argv, p.get("session"), str(p.get("pid")))
        if score:
            out.append({"kind": "process", "title": f"{name} ({p['pid']})", "score": score, "id": "process:" + p["process"],
                        "snippet": f"{p['session']} · " + (argv or (p["state"] if isinstance(p.get("state"), str) else "")),
                        "data": {"process": p["process"], "session": p["session"], "pid": p["pid"]},
                        "actions": [{"label": "details", "cmd": "taskmgr.process.get", "args": {"process": p["process"]}},
                                    {"label": "stop", "cmd": "taskmgr.process.stop", "args": {"process": p["process"]}}]})
    return out


SEARCH = {"kinds": ["process"], "args": lambda q: {}, "hits": search_hits, "budget": 4}


def setup(grovy):
    sampler = Sampler(grovy)

    def host(fn, *a):
        try:
            return fn(*a)
        except Unavailable as e:
            raise grovy.Error("unavailable", str(e))
        except Refused as e:
            raise grovy.Error("denied", str(e))
        except RuntimeError as e:   # tmux can't answer: never read as "no sessions"
            raise grovy.Error("unavailable", f"the session panes can't be listed now: {e}")

    def find(value, call):
        try:
            sess, pid, start = parse(value, call)
        except ValueError as e:
            raise grovy.Error("invalid", f"process: {e}")
        for fresh in (False, True):   # a match may come from the cached pane list; "in none" asks tmux again
            panes = host(grovy.panes, fresh)
            procs = host(read)
            own = owners(procs, panes)
            if pid in own:
                break
        else:
            raise grovy.Error("not_found", f"process {value} has exited" if start is not None else
                              f"process {pid} isn't in any grovy session's pane (taskmgr reaches only those): it has "
                              "exited, or was never one of theirs")
        if start is not None and procs[pid]["start"] != start:
            raise grovy.Error("not_found", f"process {value} has exited (pid {pid} is another process now)")
        if sess is not None and sess != own[pid]:
            raise grovy.Error("not_found", f"process {pid} is in session {own[pid]}, not {sess}")
        return f"{own[pid]}/{pid}@{procs[pid]['start']}", pid in panes

    def resolve(value, call):
        return find(value, call)[0]

    def complete(prefix, call):
        try:
            items = sampler.get()
        except (Unavailable, RuntimeError):
            return []
        return [p["process"] for p in items if p["process"].startswith(prefix)] + \
               [str(p["pid"]) for p in items if str(p["pid"]).startswith(prefix)]

    grovy.type("process", schema={"type": "string", "maxLength": 100}, resolve=resolve, complete=complete,
               in_session=True, listed_by="process.list",
               doc="a process in a grovy session's pane tree: SESSION/PID@START (taskmgr process list), or its pid")

    def shown(call, items):
        """Command lines (they may hold tokens and passwords) only for the user, a process's own session, and a
        session it started: decided per caller, after the shared measurement."""
        mine = {}
        for p in items:
            s = p["session"]
            if s not in mine:
                mine[s] = grovy.mine(call.caller, s)
            if not mine[s] and not (isinstance(p["argv"], dict) and "$unknown" in p["argv"]):
                p["argv"] = unknown("another session's command line")
        return items

    def process_list(call):
        items = shown(call, host(sampler.get))
        s = call.args.get("session")
        if s is not None:
            items = [p for p in items if p["session"] == s]
        return grovy.where(call, items, label=lambda p: p["process"])

    def process_get(call):
        pid = call.args["process"]
        got = next((p for p in shown(call, host(sampler.get, pid)) if p["process"] == pid), None)
        if got is None:
            raise grovy.Error("not_found", f"process {pid} has exited")
        return got

    def gone(pid, start):
        cur = read([pid]).get(pid)
        return cur is None or cur["start"] != start or cur["state"] == "zombie"

    def wait_gone(pid, start, until):
        while time.monotonic() < until:
            if gone(pid, start):
                return True
            time.sleep(0.05)
        return gone(pid, start)

    def process_stop(call):
        value = call.args["process"]
        canon, root = find(value, call)   # again, now: still in a pane tree, still the same process
        sess, pid, start = parse(canon)
        if root:
            raise grovy.Error("invalid", f"process {pid} is session {sess}'s own process (its Claude): stop the "
                                         f"session instead (session.stop {sess})")
        sent = []
        if not host(signal, pid, start, "TERM"):
            raise grovy.Error("not_found", f"process {canon} has exited")
        sent.append("TERM")
        last = call.deadline - 1.0
        done = wait_gone(pid, start, min(last, time.monotonic() + (FORCE_GRACE if call.args["force"] else WAIT_GONE)))
        if not done and call.args["force"] and host(signal, pid, start, "KILL"):
            sent.append("KILL")
            done = wait_gone(pid, start, min(last, time.monotonic() + WAIT_GONE))
        sampler.stale()
        grovy.invalidate("taskmgr")
        return {"process": canon, "signals": sent, "gone": done}

    item = {"type": "object", "properties": PROCESS["properties"]}
    grovy.define("process.list", process_list, args={"type": "object", "properties": {
        "session": {"$ref": "grovy:session", "description": "only this session's processes"},
        "where": grovy.fn(input=item, doc="only the processes for which this twig gives true, e.g. '_.cpu ?? 0 > 50'"),
        "sort_by": grovy.fn(input=item, doc="order by this twig's value, e.g. '-(_.rss ?? 0)'")}},
        read=True, depends=["taskmgr"], search=SEARCH, returns={"type": "array", "items": PROCESS},
        columns=["process", "name", "state", "cpu", "rss"],
        doc="The processes running in grovy's sessions (each session pane's process tree): name, command line, "
            "state, cpu (whole percent of one core; it moves only by 5 or more), rss (bytes, whole MB; it moves only by "
            "4 MB or more), when it started; unknown with why where the system doesn't say. The command line is "
            "shown to you, the process's own session and a session that started it. Watchable.")
    grovy.define("process.get", process_get, args={"process": {"$ref": "taskmgr:process"}}, read=True,
                 depends=["taskmgr"], returns=PROCESS,
                 doc="One process in a session's pane tree (taskmgr process list). not_found once it has exited.")
    grovy.define("process.stop", process_stop, args={
        "process": {"$ref": "taskmgr:process"},
        "force": {"type": "boolean", "default": False,
                  "description": f"if it is still there {FORCE_GRACE:g}s after SIGTERM, SIGKILL"}},
        destructive=True, other_session="ask_sessions", returns=STOPPED,
        doc="Stop a process in a session's pane tree: SIGTERM (it may clean up), and with force SIGKILL if it hasn't "
            "gone after a few seconds. Says what it sent and whether the process is gone. Never a pane's own process "
            "(the session's Claude: session.stop), never anything outside the sessions' trees. Another session's asks "
            "you first.")
