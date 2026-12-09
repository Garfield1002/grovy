"""grovy's built-in exec plugin: run a program on the machine grovyd runs on, as a job you can leave and come back to
(docs/DESIGN.md, "Running programs"). Through the plugin Api only, like any plugin; another machine's are its own
grovyd's (`--machine pc`, `@pc`: forwarded by the hub like any command, its grants deciding there).

Commands:
    exec.new {argv, cwd?, env?, input? | stdin?, merge?, time_limit?}   start argv[0] (a program on PATH, or a path)
        with these arguments: never through a shell (run ["sh", "-c", "..."] for one). Answers at once: {job, state
        (a watch of the record), stdout, stderr (streams of its output; stderr null when merged into stdout), log (a
        stream of JSON lines: started, signals sent, ended), result (a promise of the final record), cancel (a
        Callable: exec.stop), watch}.
    exec.get {job}       the record (watchable): state queued | running | done | failed | cancelled | interrupted,
        pid, exit_code (null when a signal ended it), signal (TERM, KILL, ...: what ended it, or null), timed_out,
        stdout_bytes, stderr_bytes, dropped {stdout, stderr} (bytes past what a stream keeps), left (processes of its
        group still running when it exited, stopped then)
    exec.list {where?, sort_by?}   yours (all of them, for you)
    exec.stop {job, force?}   SIGTERM to its process group, SIGKILL STOP_GRACE seconds later if it is still there
        (force: SIGKILL at once). It ends `cancelled`.
    exec.remove {job}    forget a finished one (its output streams go with it)

`done` means the program ran and exited, whatever its exit code (exit_code says how it went; `failed` is for a
program that couldn't start, or one stopped by its time_limit).

Who may. A program can do anything you can, as you: exec.new has your full power (defined full_power=True,
grants.FULL_POWER), and nothing grovy decides about its caller holds the program to anything. So: everyone the grants
allow (the defaults allow it, without asking), except another machine's callers (but you), a session you narrowed
(grants of its own, in grants.json "sessions" or given at its start) whose own grants don't name exec.new in an allow
rule, a rule a session made unless grants.json names exec.new for it (it would ask; a rule never asks), and a caller
that may run inside a container of its own (Api.contained: a session started in a launcher or by one, or one grovy
can't tell about): the program would run here, outside it. The program's folder (cwd: grovy:path, else the caller's
own folder, else your home) and the program itself are checked against the grants (a deny of `exec.new(/usr/bin/rm)`
refuses that program, of `exec.new(DIR)` that folder) and against grovy's own folders (never anyone's but yours);
both are easy to get round for whoever may run some program (a copy of it elsewhere, `sh -c`, an interpreter), and
the arguments are never looked at: a convenience, not a boundary.

The process. Its own session and process group (setsid: no terminal; Ctrl-C at grovyd's never reaches it), stdin from
nothing (/dev/null), from `input` (text) or from a grovy stream (read as it grows, on the caller's authority), the
environment of grovyd with `env` added (GROVY_*/CCS_* only by you); a session's program gets that session's
GROVY_SESSION and GROVY_SOCK, so that what it asks grovy through them is asked as that session. That is advisory
only: the program is grovyd's child, in no pane, so one that unsets them (or opens grovy's shared socket) is `local`
to grovy, with your terminal's power (no session grants, no asks for a session acting on another, private addresses
open to http.get). When the program exits, what it left running in its group is stopped (TERM, then KILL); what left the group (setsid, a double fork into
another group) is not followed. Output: each stream keeps what objects.py allows a stream (STREAM_MAX in all, the last
OPEN_WINDOW while it is open); past that the output is still read (the program never blocks on it) but dropped, counted
in `dropped`, and the stream ends failed, saying so.

grovyd going: stopping on purpose (SIGTERM, Ctrl-C) stops every running program first (Api "stop": TERM, then KILL
within STOP_TIMEOUT); a crash, a kill, SIGHUP or an in-place restart can't, so the next start does (its record says
`interrupted`, and the process group it recorded is killed if it is still the same one: same boot, same start time).
"""
import errno
import json
import os
import re
import selectors
import shutil
import signal as _signal
import subprocess
import threading
import time

STOP_GRACE = 5.0         # exec.stop, a time limit: seconds between SIGTERM and SIGKILL
LEFT_GRACE = 2.0         # after it exited: seconds its group's leftovers get between SIGTERM and SIGKILL
SHUTDOWN_GRACE = 1.5     # grovyd stopping: seconds between SIGTERM and SIGKILL (within plugins.STOP_TIMEOUT)
POLL = 0.1               # seconds between two looks at cancel / the time limit while it runs
CHUNK = 64 * 1024        # bytes read from its output at a time
DRAIN = 2.0              # after it exited (and its group was stopped): seconds to read what is left in the pipes
INPUT_MAX = 1 << 20      # characters of `input` text (more: a stream)
ENV_MAX = (64, 64 * 1024)   # variables, and their characters in all
ARGV_MAX = (4096, 1 << 20)  # arguments, and their characters in all
TIME_LIMIT_MAX = 30 * 24 * 3600
KEPT = 100               # records one owner keeps: a history, the oldest finished ones (and their output) go first
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")

STATE = {"enum": ["queued", "running", "done", "failed", "cancelled", "interrupted"]}
HANDLE = {"type": ["object", "null"]}
CALLABLE = {"type": "object", "required": ["cmd", "args"], "properties": {"cmd": {"type": "string"},
                                                                         "args": {"type": "object"}}}
KNOWN_INT = {"type": ["integer", "object", "null"],
             "description": "a number, {\"$unknown\": {reason}} while not known, or null before it started"}
RECORD = {"type": "object", "required": ["job", "state", "argv", "cwd", "exit_code", "signal"], "properties": {
    "job": {"type": "string"}, "state": STATE, "who": {"type": ["string", "null"]},
    "created": {"type": ["number", "null"], "format": "time"},
    "started": {"type": ["number", "null"], "format": "time"},
    "ended": {"type": ["number", "null"], "format": "time"},
    "argv": {"type": "array", "items": {"type": "string"}}, "program": {"type": "string"},
    "cwd": {"type": "string"}, "env": {"type": "array", "items": {"type": "string"},
                                       "description": "the names of the variables added (never their values)"},
    "stdin": {"enum": ["none", "text", "stream"]}, "merge": {"type": "boolean"},
    "time_limit": {"type": ["number", "null"]},
    "pid": KNOWN_INT,
    "exit_code": {"type": ["integer", "null"], "description": "its exit status; null while running, or when a signal "
                                                              "ended it"},
    "signal": {"type": ["string", "null"], "description": "the signal that ended it (TERM, KILL, SEGV...)"},
    "timed_out": {"type": "boolean"},
    "stdout": HANDLE, "stderr": HANDLE, "stdout_bytes": {"type": "integer", "format": "bytes"},
    "stderr_bytes": {"type": "integer", "format": "bytes"},
    "dropped": {"type": "object", "description": "bytes of output read past what its stream keeps, and dropped"},
    "left": {"type": "integer", "description": "processes of its group still there when it exited (stopped then)"},
    "stopped_at_start": {"type": "integer", "description": "(interrupted) processes of its group the last grovyd "
                                                             "left running, stopped by the next start"},
    "stdin_error": {"type": "string"}, "output_error": {"type": "string"},
    "error": {"type": ["object", "null"]}, "log": HANDLE, "result": HANDLE, "watch": CALLABLE, "cancel": CALLABLE,
    "log_full": {"type": "string"}}}


def unknown(reason):
    return {"$unknown": {"reason": reason}}


# ------------------------------------------------------------------ HOST: Linux (/proc, process groups)
def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip() or None
    except OSError:
        return None


def start_of(pid):
    """When process `pid` started (an opaque token: /proc's clock ticks since boot), or None if there's none."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            st = f.read()
        return int(st[st.rindex(b")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def group_size(pgid):
    """How many processes are in group `pgid` now (zombies included), or None where /proc can't say."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    n = 0
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                st = f.read()
            if int(st[st.rindex(b")") + 2:].split()[2]) == pgid:
                n += 1
        except (OSError, ValueError, IndexError):
            continue
    return n


def signal_group(pgid, sig):
    """Send `sig` to the whole group: True if it reached someone."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:   # (a member that became another user's: setuid) the others got it
        return True


def signame(num):
    try:
        return _signal.Signals(num).name.removeprefix("SIG")
    except ValueError:
        return str(num)


# ------------------------------------------------------------------ one running program
class Proc:
    """A started program: its Popen, its group, and the ends of its pipes."""

    def __init__(self, popen):
        self.popen, self.pgid = popen, popen.pid
        self.lock = threading.Lock()
        self.sent = []   # signals sent to the group, in order

    def signal(self, sig):
        with self.lock:
            if signal_group(self.pgid, sig):
                self.sent.append(signame(sig))
                return True
            return False

    def wait(self, timeout):
        try:
            return self.popen.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            return None

    def stop(self, grace, kill_now=False):
        """TERM (or KILL with kill_now) to the group; KILL `grace` seconds later if the program is still there. The
        leftovers of a group whose program has exited get the same."""
        if not kill_now and self.signal(_signal.SIGTERM):
            if self.wait(grace) is not None:
                if group_alive(self.pgid):   # its leftovers
                    end = time.monotonic() + grace
                    while group_alive(self.pgid) and time.monotonic() < end:
                        time.sleep(0.05)
                if not group_alive(self.pgid):
                    return
        self.signal(_signal.SIGKILL)
        self.wait(grace)


def search_hits(result, q):
    """search.find's programs (docs/DESIGN.md, "Search"): every word in its command line, folder or state."""
    out = []
    for j in result:
        line = " ".join(j.get("argv") or [])
        score = q.match(line, j.get("cwd"), j.get("state"), j["job"], "program exec")
        if score:
            out.append({"kind": "program", "title": line[:200], "score": score, "id": "exec:" + j["job"],
                        "snippet": f"{j['job']} · {j.get('state')} · {j.get('cwd')}",
                        "data": {"job": j["job"], "state": j.get("state"), "exit_code": j.get("exit_code")},
                        "actions": [{"label": "details", "cmd": "exec.get", "args": {"job": j["job"]}},
                                    {"label": "stop", "cmd": "exec.stop", "args": {"job": j["job"]}}]})
    return out


SEARCH = {"kinds": ["program"], "args": lambda q: {}, "hits": search_hits, "budget": 3}


def setup(grovy):
    running = {}   # job id -> Proc, while its program runs (grovyd stopping stops these)
    forced = set()   # job ids exec.stop --force was asked for
    lock = threading.Lock()
    boot = boot_id()

    leftover = []   # [(job id, pgid, processes)]: groups the last grovyd left running, sent SIGTERM at load

    def on_interrupted(rec):
        """grovyd stopped without stopping it (a crash, a kill, SIGHUP, an in-place restart): its group, if it is
        still the one it started (same boot, the same process at its pid, or none at all while the group lives), gets
        SIGTERM now; the KILL for what is still there comes after setup, all groups together (sweep_leftovers), so
        many stubborn ones never hold the start up."""
        if rec.get("was") != "running":
            return
        pr = (rec.get("progress") or {}).get("_proc")
        if not isinstance(pr, dict) or not isinstance(pr.get("pgid"), int) or pr.get("boot") != boot or boot is None:
            return
        pgid = pr["pgid"]
        now = start_of(pgid)
        if now is not None and now != pr.get("start"):
            return   # its pid is another process's now: its group was gone before that one started
        n = group_size(pgid)
        if not n:
            return
        signal_group(pgid, _signal.SIGTERM)
        leftover.append((rec["id"], pgid, n, pr.get("start")))
        rec["progress"] = dict(rec.get("progress") or {}, stopped_at_start=n)

    def sweep_leftovers(groups):
        """After setup, on a thread of its own: one shared grace for every group sent SIGTERM at load, then SIGKILL
        for what is left, and the processes of ours (an in-place restart keeps them) collected."""
        end = time.monotonic() + LEFT_GRACE
        while time.monotonic() < end and any(group_alive(g) for _, g, _, _ in groups):
            for _, g, _, _ in groups:
                _reap(g)
            time.sleep(0.05)
        for jid, g, n, started in groups:
            now = start_of(g)   # still that group? (its leader gone: a pid isn't reused while its group lives)
            same = (now is None or now == started) and bool(group_size(g))
            killed = same and group_alive(g) and signal_group(g, _signal.SIGKILL)
            try:
                grovy.log(f"exec {jid}: {n} process(es) of group {g} left running by the last grovyd: "
                          f"{'killed' if killed else 'stopped'}")
            except RuntimeError:
                pass
        end = time.monotonic() + 1.0
        while time.monotonic() < end and any(_reap(g) is False for _, g, _, _ in groups):
            time.sleep(0.02)

    def _reap(pid):
        """An in-place restart keeps our children: collect the one at `pid` once it has exited. False while it runs
        (or isn't ours to collect: then None)."""
        try:
            got, _ = os.waitpid(pid, os.WNOHANG)
            return got == pid
        except ChildProcessError:
            return None
        except OSError:
            return None

    def present(view, record):
        view.pop("_proc", None)
        return view

    def run(ctx):
        return Run(ctx).run()

    class Run:
        def __init__(self, ctx):
            self.ctx, self.a, self.priv = ctx, ctx.args, ctx.private or {}
            self.out = {"stdout": self.priv.get("stdout"), "stderr": self.priv.get("stderr")}
            self.count = {"stdout": 0, "stderr": 0}
            self.dropped = {"stdout": 0, "stderr": 0}
            self.why_dropped = {}
            self.proc = None

        def run(self):
            ctx, a = self.ctx, self.a
            if not self.priv:   # (only a job of this grovyd's runs: private is memory only)
                raise ctx.Failed("its start was lost (grovyd restarted before it ran)")
            stdin_mode = a.get("stdin", "none")
            try:
                popen = subprocess.Popen(
                    a["argv"], executable=a["program"], cwd=a["cwd"], env=self.priv["env"],
                    stdin=subprocess.PIPE if stdin_mode != "none" else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT if a.get("merge") else subprocess.PIPE,
                    start_new_session=True, close_fds=True)
            except OSError as e:
                code = {errno.ENOENT: "not_found", errno.EACCES: "denied", errno.EPERM: "denied",
                        errno.ENOEXEC: "invalid"}.get(e.errno, "failed")
                raise ctx.Failed(f"{a['program']}: couldn't start it: {e.strerror or e}", code=code)
            proc = self.proc = Proc(popen)
            with lock:
                running[ctx.id] = proc
            try:
                return self._supervise(proc, stdin_mode)
            finally:
                with lock:
                    running.pop(ctx.id, None)
                    forced.discard(ctx.id)

        def _supervise(self, proc, stdin_mode):
            ctx, a = self.ctx, self.a
            popen = proc.popen
            # what a restart needs to find it again, on disk before anything else happens
            ctx.progress_now(pid=popen.pid, _proc={"pgid": proc.pgid, "start": start_of(popen.pid), "boot": boot})
            ctx.log({"event": "started", "pid": popen.pid, "argv": a["argv"], "cwd": a["cwd"]})
            feeder = None
            if stdin_mode != "none":
                feeder = threading.Thread(target=self._feed, args=(popen.stdin,), name=f"grovy-exec-in-{ctx.id}",
                                          daemon=True)
                feeder.start()
            stop_reading = threading.Event()
            reader = threading.Thread(target=self._read, args=(popen, stop_reading), name=f"grovy-exec-out-{ctx.id}",
                                      daemon=True)
            reader.start()
            limit = a.get("time_limit")
            deadline = time.monotonic() + limit if limit else None
            outcome = None
            while proc.wait(POLL) is None:
                if ctx.cancelled():
                    outcome = "cancelled"
                    with lock:
                        force = ctx.id in forced
                    proc.stop(STOP_GRACE, kill_now=force)
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    outcome = "timed_out"
                    ctx.log({"event": "time_limit", "seconds": limit})
                    proc.stop(STOP_GRACE)
                    break
            rc = proc.wait(STOP_GRACE)
            if rc is None:   # (KILL sent and still not gone: in uninterruptible sleep) wait for it
                rc = popen.wait()
            # what it left running in its group goes with it
            left = (group_size(proc.pgid) or 0) if group_alive(proc.pgid) else 0
            if left:
                ctx.log({"event": "leftovers", "processes": left})
                signal_group(proc.pgid, _signal.SIGTERM)
                end = time.monotonic() + LEFT_GRACE
                while group_alive(proc.pgid) and time.monotonic() < end:
                    time.sleep(0.05)
                if group_alive(proc.pgid):
                    signal_group(proc.pgid, _signal.SIGKILL)
            reader.join(DRAIN)
            stop_reading.set()   # (a pipe held open by something that left the group: not waited for)
            reader.join(1.0)
            if feeder is not None:
                feeder.join(0.5)
            code, sig = (rc, None) if rc >= 0 else (None, signame(-rc))
            fields = {"exit_code": code, "signal": sig, "left": left, "dropped": dict(self.dropped),
                      "stdout_bytes": self.count["stdout"], "stderr_bytes": self.count["stderr"],
                      "timed_out": outcome == "timed_out"}
            if self.why_dropped:
                fields["output_error"] = "; ".join(f"{k}: {v}" for k, v in sorted(self.why_dropped.items()))
            ctx.progress(**fields)
            ctx.log({"event": "ended", "exit_code": code, "signal": sig, "signals_sent": proc.sent})
            for k, s in self.out.items():
                if s is not None:
                    try:
                        s.close(None if not self.dropped[k] else
                                f"{self.dropped[k]} bytes of output were dropped ({self.why_dropped.get(k)})")
                    except Exception:
                        pass
            if outcome == "cancelled":
                raise ctx.Cancelled()
            if outcome == "timed_out":
                raise ctx.Failed(f"stopped: its time limit ({limit:g}s) was reached", code="failed")
            return None

        def _write(self, k, data):
            self.count[k] += len(data)
            s = self.out[k]
            if s is not None and not self.dropped[k]:
                try:
                    s.write(data)
                    return
                except Exception as e:   # full (STREAM_MAX, the caller's quota), removed: read on, drop the rest
                    self.why_dropped[k] = str(getattr(e, "message", e))[:200]
            self.dropped[k] += len(data)

        def _read(self, popen, stop):
            sel = selectors.DefaultSelector()
            fds = {}
            for k, f in (("stdout", popen.stdout), ("stderr", popen.stderr)):
                if f is not None:
                    os.set_blocking(f.fileno(), False)
                    sel.register(f.fileno(), selectors.EVENT_READ, k)
                    fds[f.fileno()] = f
            last, told = 0.0, None
            try:
                while fds and not stop.is_set():
                    for key, _ in sel.select(0.2):
                        try:
                            data = os.read(key.fd, CHUNK)
                        except BlockingIOError:
                            continue
                        except OSError:
                            data = b""
                        if not data:
                            sel.unregister(key.fd)
                            fds.pop(key.fd).close()
                            continue
                        self._write(key.data, data)
                    now = (self.count["stdout"], self.count["stderr"], self.dropped["stdout"], self.dropped["stderr"])
                    if now != told and time.monotonic() - last >= 0.25:
                        last, told = time.monotonic(), now
                        self.ctx.progress(stdout_bytes=now[0], stderr_bytes=now[1],
                                          dropped={"stdout": now[2], "stderr": now[3]})
            finally:
                for f in fds.values():
                    try:
                        f.close()
                    except OSError:
                        pass
                sel.close()

        def _feed(self, pipe):
            """Its stdin: the text, or the stream as it grows (on the caller's authority), then closed."""
            try:
                if self.a.get("stdin") == "text":
                    pipe.write(self.priv.get("input", "").encode("utf-8", "surrogateescape"))
                else:
                    self._pump(pipe)
            except BrokenPipeError:
                pass   # it doesn't read any more (or has exited): nothing to say
            except Exception as e:
                why = str(getattr(e, "message", e))[:300]
                self.ctx.progress(stdin_error=why)
                self.ctx.log({"event": "stdin_error", "message": why})
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        def _pump(self, pipe):
            import base64
            sid, off, caller = self.priv["stdin"], 0, self.priv["caller"]
            while self.proc.popen.poll() is None:
                got = grovy.call("stream.get", {"stream": sid, "from": off, "wait": 5}, caller=caller)
                data = base64.b64decode(got["data"])
                if data:
                    pipe.write(data)
                    pipe.flush()
                off = got["next"]
                if got.get("state") == "failed" and off >= got.get("size", off):
                    err = got.get("error")
                    raise grovy.Error("failed", f"stream {sid} failed: "
                                                f"{err.get('message') if isinstance(err, dict) else err}")
                if got.get("eof"):
                    return

    jobs = grovy.jobs("job", run, running=10 ** 6, prefix="exec", cancel_verb="stop", present=present,
                      on_interrupted=on_interrupted, kept=KEPT)
    if leftover:
        threading.Thread(target=sweep_leftovers, args=(list(leftover),), name="grovy-exec-leftovers",
                         daemon=True).start()

    @grovy.on("stop")
    def stopping():   # grovyd stops on purpose: none of its programs outlives it
        with lock:
            procs = list(running.values())
        for p in procs:
            p.signal(_signal.SIGTERM)
        end = time.monotonic() + SHUTDOWN_GRACE
        for p in procs:
            p.wait(end - time.monotonic())
        for p in procs:
            if group_alive(p.pgid):
                p.signal(_signal.SIGKILL)

    JOB = {"$ref": "exec:job"}
    grovy.type("job", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="list", doc="a program exec started (exec list)")

    def environment(call, extra):
        env = grovy.environ(call)   # (a session's program asks grovy as that session)
        c = call.caller
        for k, v in extra.items():
            if not ENV_NAME.fullmatch(k):
                raise grovy.Error("invalid", f"env: {k[:40]!r} isn't a variable name (letters, digits, _)")
            if not isinstance(v, str) or "\0" in v:
                raise grovy.Error("invalid", f"env {k}: text, without NUL")
            if k.startswith(("GROVY_", "CCS_")) and not c.is_user:
                raise grovy.Error("denied", f"env {k}: grovy's own variables are yours alone to set (who a program "
                                            "is to grovy comes from who started it)")
            env[k] = v
        return env

    def program(argv0, cwd, env):
        if "\0" in argv0 or not argv0:
            raise grovy.Error("invalid", "argv[0]: the program, a name or a path")
        if "/" in argv0:
            p = os.path.join(cwd, os.path.expanduser(argv0))
        else:
            p = shutil.which(argv0, path=env.get("PATH", os.defpath))
            if p is None:
                raise grovy.Error("not_found", f"{argv0}: no such program on PATH (give its path)")
        p = os.path.realpath(p)
        if not os.path.exists(p):
            raise grovy.Error("not_found", f"{argv0}: no such file")
        if os.path.isdir(p) or not os.access(p, os.X_OK):
            raise grovy.Error("denied", f"{p}: not a program you can run")
        return p

    @grovy.define("new", args={
        "type": "object", "required": ["argv"], "additionalProperties": False, "properties": {
            "argv": {"type": "array", "minItems": 1, "maxItems": ARGV_MAX[0], "items": {"type": "string"},
                     "description": "the program and its arguments, as they are (never through a shell: "
                                    "[\"sh\", \"-c\", \"...\"] for one)"},
            "cwd": {"$ref": "grovy:path", "description": "the folder it runs in (default: where you are, else home)"},
            "env": {"type": "object", "additionalProperties": {"type": "string"},
                    "description": "variables added to its environment (grovyd's)"},
            "input": {"type": "string", "maxLength": INPUT_MAX, "description": "its stdin, as text"},
            "stdin": {"$ref": "grovy:stream", "description": "its stdin: a stream you can read, read as it grows"},
            "merge": {"type": "boolean", "default": False, "description": "stderr into stdout (one stream)"},
            "time_limit": {"type": "number", "minimum": 0.01, "maximum": TIME_LIMIT_MAX,
                           "description": f"seconds: past them it is stopped (TERM, KILL {STOP_GRACE:g}s later) "
                                          "and fails"}}},
        handles=True, positional=["argv"], full_power=True, rest=True,
        returns={"type": "object", "required": ["job", "state", "stdout", "stderr", "log", "result", "cancel"]},
        doc="Run a program on this machine, as a job: answers at once with its id, a watch of its state, its stdout "
            "and stderr (streams), its log, its result (a promise of the final record: exit_code, signal) and how to "
            "stop it. Never a shell (argv as given). The program has your full power: refused to a session that may run in "
            "a container, to one whose own grants don't name exec.new, to another machine's callers.")
    def new(call):
        a = call.args
        why = grovy.contained(call.caller)
        if why:
            raise grovy.Error("denied", f"exec.new: {why}", {"contained": True})
        if "input" in a and "stdin" in a:
            raise grovy.Error("invalid", "stdin is input (text) or stdin (a stream), not both")
        argv = a["argv"]
        if any("\0" in x for x in argv) or sum(len(x) for x in argv) > ARGV_MAX[1]:
            raise grovy.Error("invalid", f"argv: no NUL, at most {ARGV_MAX[1]} characters in all")
        extra = a.get("env") or {}
        if len(extra) > ENV_MAX[0] or sum(len(k) + len(v) for k, v in extra.items()
                                          if isinstance(v, str)) > ENV_MAX[1]:
            raise grovy.Error("invalid", f"env: at most {ENV_MAX[0]} variables, {ENV_MAX[1]} characters")
        cwd = a.get("cwd")
        checks = []
        if cwd is None:   # where the caller is (a CLI's folder), else home: checked as if it had been given
            cwd = call.cwd if isinstance(call.cwd, str) and os.path.isabs(call.cwd) else os.path.expanduser("~")
            cwd = os.path.realpath(cwd)
            checks.append(("grovy:path", cwd))
        if not os.path.isdir(cwd):
            raise grovy.Error("not_found", f"{cwd}: no such folder")
        env = environment(call, extra)
        exe = program(argv[0], cwd, env)
        checks.append(("grovy:path", exe))
        d, why = grovy.authorize(call, checks)
        if d != "allow":
            raise grovy.Error("denied", f"exec.new: the grants {'ask about' if d == 'ask' else 'refuse'} "
                                        f"{' and '.join(v for _, v in checks)} ({why})", {"decision": d})
        if "stdin" in a:   # read on the caller's authority as it goes: one it can't read is refused now, not later
            grovy.call("stream.get", {"stream": a["stdin"], "from": 0, "max": 1}, caller=call.caller)
        made = []
        try:
            out = grovy.stream(name="stdout", type="application/octet-stream", caller=call)
            made.append(out)
            err = None
            if not a.get("merge"):
                err = grovy.stream(name="stderr", type="application/octet-stream", caller=call)
                made.append(err)
            args = {"argv": list(argv), "program": exe, "cwd": cwd, "env": sorted(extra),
                    "stdin": "text" if "input" in a else "stream" if "stdin" in a else "none",
                    "merge": bool(a.get("merge")), "time_limit": a.get("time_limit")}
            got = jobs.new(call, args, progress={
                "pid": None, "exit_code": None, "signal": None, "timed_out": False,
                "stdout": out.handle, "stderr": err.handle if err is not None else None,
                "stdout_bytes": 0, "stderr_bytes": 0, "dropped": {"stdout": 0, "stderr": 0}, "left": 0},
                private={"env": env, "input": a.get("input"), "stdin": a.get("stdin"), "caller": call.caller,
                         "stdout": out, "stderr": err}, owned=made)
        except BaseException:
            for s in made:
                try:
                    s.remove()
                except Exception:
                    pass
            raise
        return dict(got, stdout=out.handle, stderr=err.handle if err is not None else None)

    @grovy.define("get", args={"job": JOB}, read=True, depends=["exec:{job}"], returns=RECORD, positional=["job"],
                  doc="One program exec started: state, pid, exit_code, signal, bytes of output, its streams. Watch "
                      "it to follow it.")
    def get(call):
        return jobs.get(call, call.args["job"])

    @grovy.define("list", args={"type": "object", "properties": {
                      "where": grovy.fn(input=RECORD, doc="only those for which this twig gives true, e.g. "
                                                          "'_.state == \"running\"'"),
                      "sort_by": grovy.fn(input=RECORD, doc="order by this twig's value, e.g. '-_.created'")}},
                  read=True, depends=["exec"], returns={"type": "array", "items": RECORD}, search=SEARCH,
                  columns=["job", "state", "exit_code", "signal", "argv"],
                  doc="The programs you started (all of them, for you), oldest first.")
    def list_(call):
        return grovy.where(call, jobs.list(call), label=lambda j: j.get("job"))

    @grovy.define("stop", args={"job": JOB, "force": {"type": "boolean", "default": False,
                                                      "description": "SIGKILL at once (else SIGTERM, and SIGKILL "
                                                                     f"{STOP_GRACE:g}s later if still there)"}},
                  positional=["job"], returns=RECORD,
                  doc="Stop a program exec started, and its process group: SIGTERM, then SIGKILL if it is still there "
                      "a few seconds later (force: at once). It ends cancelled; its output so far stays.")
    def stop(call):
        jid = call.args["job"]
        jobs.get(call, jid)   # (not_found for anyone it isn't theirs)
        if call.args.get("force"):
            with lock:
                forced.add(jid)
        return jobs.cancel(call, jid)

    @grovy.define("remove", args={"job": JOB}, positional=["job"], destructive=True,
                  doc="Forget a finished program's record, and its output streams.")
    def remove(call):
        jid = call.args["job"]
        j = jobs.get(call, jid)
        res = jobs.remove(call, jid)   # (its output streams with it, when this grovyd made them)
        with lock:
            forced.discard(jid)
        if call.caller.is_user:   # from before a restart: by id (yours alone); anyone else's expire with their TTL
            for k in ("stdout", "stderr"):
                h = j.get(k)
                if isinstance(h, dict) and isinstance(h.get("$stream"), str):
                    try:
                        grovy.call("stream.remove", {"stream": h["$stream"]}, caller=call.caller)
                    except grovy.Error:
                        pass
        return res
