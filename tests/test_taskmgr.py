"""taskmgr (plugins/taskmgr.py): the processes in grovy's session panes, through the public command interface
(registry.call, watches, grants, asks), with real child processes standing in for each session's pane tree (tmux's
pane list faked to name them), here and on a peer."""
from _base import *  # noqa: F401,F403
import signal

from grovylib import grants, identity, peercmds, registry, sessions, watches

U = registry.Caller.user()
S = lambda name: registry.Caller("session", name)   # noqa: E731
LOCAL = registry.Caller("local", cwd="/tmp")

# A pane's process: spawns children on request (one line in, its pid out) and reaps them.
ROOT = r"""
import subprocess, sys, threading
for line in sys.stdin:
    cmd = line.split()
    if not cmd:
        continue
    argv = {"sleep": ["sleep", "300"], "stubborn": ["sh", "-c", "trap '' TERM; exec sleep 301"]}[cmd[0]]
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    threading.Thread(target=p.wait, daemon=True).start()
    print(p.pid, flush=True)
"""


class Pane:
    """A real process standing in for a session pane's process, and the children it starts."""

    def __init__(self, case):
        self.p = subprocess.Popen([sys.executable, "-c", ROOT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True)
        case.addCleanup(self.close)
        self.kids = []

    @property
    def pid(self):
        return self.p.pid

    def spawn(self, what="sleep"):
        self.p.stdin.write(what + "\n")
        self.p.stdin.flush()
        pid = int(self.p.stdout.readline())
        self.kids.append(pid)
        want = b"sleep"   # (exec'd: a stubborn one ignores SIGTERM only from then on)
        for _ in range(200):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    if f.read().startswith(want):
                        break
            except OSError:
                pass
            time.sleep(0.01)
        return pid

    def close(self):
        for k in self.kids:
            try:
                os.kill(k, signal.SIGKILL)
            except OSError:
                pass
        self.p.kill()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def start_of(pid):
    with open(f"/proc/{pid}/stat", "rb") as f:
        st = f.read()
    return int(st[st.rindex(b")") + 2:].split()[19])


def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    return cond()


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def drop_grants():
    try:
        os.unlink(grants.path())
    except FileNotFoundError:
        pass


def only_taskmgr():
    """A built-in plugins folder holding taskmgr alone."""
    d = tempfile.mkdtemp(dir=TMP)
    os.symlink(os.path.join(ROOT_DIR, "plugins", "taskmgr.py"), os.path.join(d, "taskmgr.py"))
    return d


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_taskmgr(case, st):
    with mock.patch("sys.stderr", io.StringIO()):
        host = plugins.Plugins(st, tempfile.mkdtemp(dir=TMP), builtin=only_taskmgr()).load()
    st.plugins = host
    case.assertIn("taskmgr", host.loaded)
    return sys.modules["grovy_plugin_taskmgr"]


def fake_panes(case, panes):
    """tmux's pane list, faked: {pane pid: session}, read afresh every time."""
    for p in (mock.patch.object(tmuxctl, "pane_owners", lambda state=None: dict(panes)),
              mock.patch.object(identity, "CACHE", 0.0)):
        p.start()
        case.addCleanup(p.stop)


def fast(case, mod):
    for k, v in (("SAMPLE_EVERY", 0.05), ("IDLE_STOP", 0.5), ("FRESH", 0.0), ("CPU_WINDOW", (0.0, 10.0)),
                 ("FORCE_GRACE", 0.5), ("WAIT_GONE", 1.0)):
        m = mock.patch.object(mod, k, v)
        m.start()
        case.addCleanup(m.stop)


class TaskmgrCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = Pane(self), Pane(self)
        self.panes = {self.a.pid: "a", self.b.pid: "b"}
        fake_panes(self, self.panes)
        self.mod = load_taskmgr(self, self.store)
        fast(self, self.mod)
        self.addCleanup(drop_grants)

    def call(self, name, args=None, caller=U, **kw):
        return self.store.registry.call(self.store, name, args or {}, caller, **kw)

    def err(self, name, args=None, caller=U, **kw):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller, **kw)
        return c.exception

    def pid_id(self, pid, session="a"):
        return f"{session}/{pid}@{start_of(pid)}"


class TestList(TaskmgrCase):
    def test_the_pane_trees_and_nothing_else(self):
        k1, k2 = self.a.spawn(), self.b.spawn()
        got = self.call("taskmgr.process.list")
        from grovylib import schema
        schema.validate({"type": "array", "items": self.mod.PROCESS}, got, "result")
        by = {p["pid"]: p for p in got}
        self.assertEqual(set(by), {self.a.pid, self.b.pid, k1, k2})   # never the test process (grovyd) or others
        self.assertEqual((by[k1]["session"], by[k2]["session"], by[k1]["parent"]), ("a", "b", self.a.pid))
        self.assertEqual(by[k1]["process"], self.pid_id(k1))
        self.assertEqual((by[k1]["argv"], by[k1]["name"]), (["sleep", "300"], "sleep"))
        self.assertIn(by[k1]["state"], ("sleeping", "running"))
        self.assertIsInstance(by[k1]["rss"], int)
        self.assertEqual(by[k1]["rss"] % (1 << 20), 0)   # in whole MB
        self.assertLessEqual(abs(by[k1]["started"] - time.time()), 30)
        cpu = by[k1]["cpu"]   # a number, or unknown while it has been seen once only: never a guess
        self.assertTrue(isinstance(cpu, int) or set(cpu) == {"$unknown"}, cpu)
        self.assertIsInstance(self.call("taskmgr.process.list")[0]["cpu"], int)   # measured twice now
        self.assertEqual([p["pid"] for p in self.call("taskmgr.process.list", {"session": "b"})], [self.b.pid, k2])

    def test_where_and_sort_by(self):
        k1, k2 = self.a.spawn(), self.a.spawn()
        got = self.call("taskmgr.process.list", {"where": '_.name == "sleep"', "sort_by": "-_.pid"})
        self.assertEqual([p["pid"] for p in got], sorted([k1, k2], reverse=True))
        got = self.call("taskmgr.process.list", {"where": "(_.cpu ?? 0) >= 0 && _.session == \"b\""})
        self.assertEqual([p["pid"] for p in got], [self.b.pid])
        e = self.err("taskmgr.process.list", {"where": "_.cpuu > 5"})   # a misspelt field: before it runs
        self.assertEqual(e.code, "invalid")
        # no interval to measure over (a clock that doesn't move): cpu is unknown, and a condition on it is no guess
        k3 = self.a.spawn()
        with mock.patch.object(self.mod, "clock", lambda: 1000.0):
            e = self.err("taskmgr.process.list", {"where": "_.cpu > 5"})
            self.assertEqual(e.code, "invalid")
            self.assertIn("??", e.message)
        k4 = self.a.spawn()   # one not seen before: measured twice, so known at once
        self.assertIsInstance(next(p for p in self.call("taskmgr.process.list") if p["pid"] == k4)["cpu"], int)
        self.assertEqual([p["pid"] for p in self.call("taskmgr.process.list", {
            "where": "_.argv.any(x => x == \"300\") ?? false"}, S("a"))], [k1, k2, k3, k4])

    def test_a_new_process_costs_one_reading_of_its_own(self):
        """Review: any new process made a measurement re-read every process twice (two full /proc reads and a
        0.25 s sleep for all), and measured cpu over that 0.25 s only."""
        self.call("taskmgr.process.list")
        k = self.a.spawn()
        seen, real = [], self.mod.read

        def counted(pids=None):
            seen.append(None if pids is None else sorted(pids))
            return real(pids)
        with mock.patch.object(self.mod, "read", counted):
            got = {p["pid"]: p for p in self.call("taskmgr.process.list")}
        self.assertEqual(seen, [None, [k]])   # one full reading, then the new one alone
        self.assertIsInstance(got[k]["cpu"], int)

    def test_a_slow_scan_never_reads_over_100_percent(self):
        """UX review: a single-threaded busy loop read over 100% at first: the window started after the full /proc
        scan, though the process's cpu time had been read during it. Here the scan takes 1 s (a fake clock) and the
        process is busy all along (its cpu time is the clock), the re-read of the new one takes none."""
        self.call("taskmgr.process.list")
        k = self.a.spawn()
        real, off = self.mod.read, [0.0]

        def clock():
            return time.monotonic() + off[0]

        def busy(pids=None):
            got = real(pids)
            if k in got:
                got[k] = dict(got[k], cpu_time=clock())   # busy: one second of cpu per second
            if pids is None:
                off[0] += 1.0   # the whole scan took a second, after reading it
            return got
        with mock.patch.object(self.mod, "read", busy), mock.patch.object(self.mod, "clock", clock):
            got = {p["pid"]: p for p in self.call("taskmgr.process.list")}
        self.assertIsInstance(got[k]["cpu"], int)
        self.assertLessEqual(got[k]["cpu"], 100)

    def test_command_lines_only_for_the_session_and_you(self):
        """Review: a command line may hold a token or a password: any session, your terminal or another machine
        got every session's."""
        k = self.a.spawn()
        hidden = {"$unknown": {"reason": "another session's command line"}}
        argv = lambda who: next(p for p in self.call("taskmgr.process.list", {}, who) if p["pid"] == k)["argv"]  # noqa: E731
        self.assertEqual(argv(U), ["sleep", "300"])
        self.assertEqual(argv(S("a")), ["sleep", "300"])
        self.assertEqual(argv(S("b")), hidden)
        self.assertEqual(argv(LOCAL), hidden)
        self.assertEqual(argv(registry.Caller("peer:hub/session:a")), hidden)
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(k)}, S("b"))["argv"], hidden)
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(k)}, S("b"))["name"], "sleep")
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(k)},
                                   registry.Caller.for_rule("r1", S("a")))["argv"], ["sleep", "300"])

    def test_unavailable_where_processes_cant_be_read(self):
        def no_proc(pids=None):
            raise self.mod.Unavailable("this system has no /proc: taskmgr can't see its processes")
        with mock.patch.object(self.mod, "read", no_proc):
            e = self.err("taskmgr.process.list")
            self.assertEqual(e.code, "unavailable")
            self.assertIn("/proc", e.message)

    def test_tmux_not_answering_is_unavailable_never_no_sessions(self):
        def broken(state=None):
            raise RuntimeError("tmux list-panes failed: boom")
        with mock.patch.object(tmuxctl, "pane_owners", broken):
            self.assertEqual(self.err("taskmgr.process.list").code, "unavailable")

    def test_grovyd_and_what_is_above_a_pane_are_never_reached(self):
        """A pane whose tree holds grovyd (here: the test process standing in for it) lists nothing of grovyd,
        its ancestors or what runs under it."""
        self.panes[os.getppid()] = "c"   # (the test's parent: grovyd is below it)
        pids = {p["pid"] for p in self.call("taskmgr.process.list")}
        self.assertNotIn(os.getpid(), pids)
        self.assertNotIn(self.a.pid, {p for p in pids if p != self.a.pid})   # (its own tree, as before)
        self.assertEqual(self.err("taskmgr.process.get", {"process": str(os.getpid())}).code, "not_found")


class TestGet(TaskmgrCase):
    def test_by_id_pid_and_session_pid(self):
        k = self.a.spawn()
        full = self.pid_id(k)
        for v in (full, str(k), f"a/{k}", f"{k}@{start_of(k)}"):
            self.assertEqual(self.call("taskmgr.process.get", {"process": v})["process"], full, v)
        self.assertEqual(self.call("taskmgr.process.get", {"process": f"self/{k}"}, S("a"))["process"], full)
        self.assertEqual(self.err("taskmgr.process.get", {"process": f"b/{k}"}).code, "not_found")   # not b's
        self.assertEqual(self.err("taskmgr.process.get", {"process": f"b/{k}@{start_of(k)}"}).code, "not_found")
        self.assertEqual(self.err("taskmgr.process.get", {"process": "1"}).code, "not_found")        # init: outside
        self.assertEqual(self.err("taskmgr.process.get", {"process": "a/x"}).code, "invalid")
        self.assertEqual(self.err("taskmgr.process.get", {"process": f"self/{k}"}).code, "invalid")   # the phone

    def test_a_reused_pid_is_never_the_old_process(self):
        k = self.a.spawn()
        stale = f"a/{k}@{start_of(k) - 1}"   # what an id from before the pid was reused looks like
        e = self.err("taskmgr.process.get", {"process": stale})
        self.assertEqual(e.code, "not_found")
        self.assertIn("another process", e.message)
        self.assertEqual(self.err("taskmgr.process.stop", {"process": stale}).code, "not_found")
        self.assertTrue(alive(k))   # never signalled

    def test_exited(self):
        k = self.a.spawn()
        full = self.pid_id(k)
        os.kill(k, signal.SIGKILL)
        self.assertTrue(until(lambda: not alive(k)))
        self.assertEqual(self.err("taskmgr.process.get", {"process": full}).code, "not_found")


class TestStop(TaskmgrCase):
    def test_term(self):
        k = self.a.spawn()
        full = self.pid_id(k)
        self.assertEqual(self.call("taskmgr.process.stop", {"process": full}),
                         {"process": full, "signals": ["TERM"], "gone": True})
        self.assertFalse(alive(k))

    def test_one_that_ignores_term_and_force(self):
        k = self.a.spawn("stubborn")
        got = self.call("taskmgr.process.stop", {"process": str(k)})
        self.assertEqual((got["signals"], got["gone"]), (["TERM"], False))   # said, not guessed
        self.assertTrue(alive(k))
        got = self.call("taskmgr.process.stop", {"process": str(k), "force": True})
        self.assertEqual((got["signals"], got["gone"]), (["TERM", "KILL"], True))
        self.assertTrue(until(lambda: not alive(k)))

    def test_another_users_process_is_denied_not_a_crash(self):
        k = self.a.spawn()

        def refuse(*a):
            raise PermissionError(1, "Operation not permitted")
        with mock.patch.object(self.mod._signal, "pidfd_send_signal", refuse), mock.patch.object(os, "kill", refuse):
            e = self.err("taskmgr.process.stop", {"process": str(k)})
        self.assertEqual(e.code, "denied")
        self.assertIn("another user", e.message)
        self.assertTrue(alive(k))

    def test_never_a_sessions_own_process(self):
        e = self.err("taskmgr.process.stop", {"process": str(self.a.pid)})
        self.assertEqual(e.code, "invalid")
        self.assertIn("session.stop", e.message)
        self.assertTrue(alive(self.a.pid))
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(self.a.pid)})["pid"], self.a.pid)

    def test_outside_every_pane(self):
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertEqual(self.err("taskmgr.process.stop", {"process": str(p.pid)}).code, "not_found")
        self.assertIsNone(p.poll())

    def test_described(self):
        d = self.store.registry.describe("taskmgr.process.stop")
        self.assertTrue(d["destructive"])
        self.assertEqual(d["other_session"], "ask_sessions")
        self.assertTrue(self.store.registry.describe("taskmgr.process.list")["read"])


class TestAuthority(TaskmgrCase):
    """Stopping another session's process asks you first (like stopping that session); its own, or one in a session
    it started, it may; grants on the session or the process apply."""

    def setUp(self):
        super().setUp()
        self.reg.stop()
        self.sreg = {"a": {"cwd": "/a", "created": 100, "starter": {"session": "c", "created": 300}},
                     "b": {"cwd": "/b", "created": 200}, "c": {"cwd": "/c", "created": 300}}
        self.reg = mock.patch.object(sessions, "registry", lambda: json.loads(json.dumps(self.sreg)))
        self.reg.start()
        self.live["c"] = "%3"
        self.store.reconcile()

    def test_own_starter_other_and_terminal(self):
        k = self.a.spawn()
        e = self.err("taskmgr.process.stop", {"process": str(k)}, S("b"), ask=False)   # b on a's: asks
        self.assertEqual(e.code, "denied")
        self.assertIn("OK", e.message)
        self.assertTrue(alive(k))
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, S("a"), ask=False)["gone"])  # own
        k = self.a.spawn()
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, S("c"), ask=False)["gone"])  # started a
        k = self.a.spawn()
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, LOCAL, ask=False)["gone"])   # terminal
        k = self.b.spawn()   # c didn't start b
        self.assertEqual(self.err("taskmgr.process.stop", {"process": str(k)}, S("c"), ask=False).code, "denied")
        # reading is never asked about; the command line is for the session and the one that started it
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(k)}, S("a"))["pid"], k)
        k = self.a.spawn()
        self.assertEqual(self.call("taskmgr.process.get", {"process": str(k)}, S("c"))["argv"], ["sleep", "300"])
        self.assertIn("$unknown", self.call("taskmgr.process.get", {"process": str(k)}, S("b"))["argv"])

    def test_the_ask_on_the_phone(self):
        k = self.a.spawn()
        out = {}

        def run():
            try:
                out["r"] = self.call("taskmgr.process.stop", {"process": str(k)}, registry.Caller("session", "b",
                                                                                                    wait=10))
            except registry.CmdError as e:
                out["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        a = until(lambda: self.store.asks())
        self.assertTrue(a)
        (a,) = a
        self.assertEqual(a["command"], "taskmgr.process.stop")
        self.assertIn(["grovy:session", "a"], a["resources"])   # the phone shows whose process it is
        self.assertIn(["taskmgr:process", f"a/{k}@{start_of(k)}"], a["resources"])
        self.assertTrue(alive(k))
        self.call("ask.answer", {"ask": a["id"], "decision": "allow"})
        t.join(10)
        self.assertEqual((out.get("r") or {}).get("gone"), True, out)

    def test_other_session_for_any_command(self):
        """The core hook taskmgr uses: a command defined with other_session asks by the defaults, as session.stop
        ("ask_sessions") or prompt.send ("ask") do."""
        r = self.store.registry
        with self.assertRaises(ValueError):
            r.define("x.poke", lambda c: 1, {"type": "object", "properties": {}}, other_session="sometimes")
        one = {"type": "object", "required": ["session"], "properties": {"session": {"$ref": "grovy:session"}}}
        r.define("x.poke", lambda c: 1, one, other_session="ask")
        r.define("x.nudge", lambda c: 1, one, other_session="ask_sessions")
        r.define("x.plain", lambda c: 1, one)
        dec = lambda who, n, s="a": r.decide(self.store, who, n, [("grovy:session", s)])[0]   # noqa: E731
        self.assertEqual([dec(S("b"), n) for n in ("x.poke", "x.nudge", "x.plain")], ["ask", "ask", "allow"])
        self.assertEqual([dec(LOCAL, n) for n in ("x.poke", "x.nudge", "x.plain")], ["ask", "allow", "allow"])
        self.assertEqual([dec(S("a"), n) for n in ("x.poke", "x.nudge")], ["allow", "allow"])   # its own
        self.assertEqual([dec(S("c"), n) for n in ("x.poke", "x.nudge")], ["allow", "allow"])   # one it started

    def test_a_rule_never_asks(self):
        k = self.a.spawn()
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)
        rule = lambda who: registry.Caller.for_rule("r1", who)   # noqa: E731
        e = self.err("taskmgr.process.stop", {"process": str(k)}, rule(S("b")))
        self.assertIn("a rule never asks", e.message)
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, rule(S("c")), ask=False)["gone"])

    def test_denied_by_a_grant(self):
        k = self.a.spawn()
        write_grants({"sessions": {"a": {"deny": ["taskmgr.process.stop(self/*)"]}}})
        self.assertEqual(self.err("taskmgr.process.stop", {"process": str(k)}, S("a")).code, "denied")
        write_grants({"deny": ["taskmgr.process.stop(b)"]})   # by the session it belongs to
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, S("a"), ask=False)["gone"])
        k = self.b.spawn()
        self.assertEqual(self.err("taskmgr.process.stop", {"process": str(k)}, S("b")).code, "denied")
        self.assertTrue(alive(k))
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)})["gone"])   # you: never subject to them
        # dropping the defaults drops their ask too (and allows only what a rule does)
        k = self.a.spawn()
        write_grants({"defaults": False, "allow": ["taskmgr.*"]})
        self.assertTrue(self.call("taskmgr.process.stop", {"process": str(k)}, S("b"), ask=False)["gone"])


class TestCompletion(TaskmgrCase):
    def test_completion_follows_the_listing_grant(self):
        """Review: completion was gated for sessions and pages only: taskmgr:process candidates (every session's
        processes) went to any caller, bash completion included, whatever the grants said about listing them."""
        k = self.a.spawn()
        mine = grovyd.complete(self.store, "taskmgr:process", "", S("b"))
        self.assertIn(str(k), mine)   # allowed to list them: may complete them
        write_grants({"sessions": {"b": {"deny": ["taskmgr.process.list"]}}})
        self.assertEqual(grovyd.complete(self.store, "taskmgr:process", "", S("b")), [])
        self.assertIn(str(k), grovyd.complete(self.store, "taskmgr:process", "", U))   # never you
        self.assertEqual(peercmds.listing_for(self.store, "taskmgr:process"), "taskmgr.process.list")


class TestWatch(TaskmgrCase):
    def test_changed_when_a_process_appears_or_exits(self):
        sub = self.store.objects.subscribe(U, "taskmgr.process.list", {"session": "a"})
        self.addCleanup(sub.close)
        first = sub.next(3)
        self.assertEqual([p["pid"] for p in first["result"]], [self.a.pid])
        self.assertTrue(until(lambda: self.store.objects.watched("taskmgr")))
        k = self.a.spawn()

        def seen(pred):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                m = sub.next(1)
                if m is not None and pred([p["pid"] for p in m.get("result") or []]):
                    return True
            return False
        self.assertTrue(seen(lambda pids: k in pids))
        os.kill(k, signal.SIGKILL)
        self.assertTrue(seen(lambda pids: k not in pids))
        sub.close()
        self.assertFalse(self.store.objects.watched("taskmgr"))
        reads, real = [0], self.mod.read

        def counted(pids=None):
            if pids is None:
                reads[0] += 1
            return real(pids)
        with mock.patch.object(self.mod, "read", counted):   # nobody watches: the sampler stops measuring
            time.sleep(1.0)
            n = reads[0]
            time.sleep(0.5)
            self.assertEqual(reads[0], n)

    def test_quiet_when_nothing_changes(self):
        sub = self.store.objects.subscribe(U, "taskmgr.process.list", {"session": "b"})
        self.addCleanup(sub.close)
        sub.next(3)
        self.assertTrue(until(lambda: self.store.objects.watched("taskmgr")))
        self.a.spawn()   # another session's: b's list hasn't changed
        self.assertIsNone(sub.next(0.6))

    def test_a_derived_watch_over_cpu(self):
        """"Only tell me when a process goes over 50% CPU": a twig map over the list."""
        sub = watches.subscribe(self.store, U, "taskmgr.process.list", {},
                                map="_.filter(p => (p.cpu ?? 0) > 50).map(p => p.pid)")
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(3)["result"], [])


@slow
class TestTaskmgrOnAPeer(__import__("test_peers").PeerLink):
    def setUp(self):
        super().setUp()
        self.pane = Pane(self)
        fake_panes(self, {self.pane.pid: "a"})
        self.mod = load_taskmgr(self, self.peer)
        fast(self, self.mod)

    def test_list_get_stop_across(self):
        k = self.pane.spawn()
        got = self.hub_call("taskmgr.process.list", {})
        mine = next(p for p in got if p["pid"] == k)
        self.assertEqual(mine["session"], "pc:a")   # the session says its machine; the id is the peer's own
        self.assertEqual(self.hub_call("taskmgr.process.get", {"process": mine["process"]})["pid"], k)
        self.assertEqual(self.hub_call("taskmgr.process.list", {"where": "_.pid == " + str(k)})[0]["pid"], k)
        got = self.hub_call("taskmgr.process.stop", {"process": mine["process"]})
        self.assertEqual((got["signals"], got["gone"]), (["TERM"], True))
        with self.assertRaises(registry.CmdError) as c:
            self.hub_call("taskmgr.process.get", {"process": mine["process"]})
        self.assertEqual(c.exception.code, "not_found")

    def hub_call(self, name, args, caller=U, **kw):
        return self.hub.registry.call(self.hub, name, args, caller, machine="pc", **kw)

    def hub_err(self, name, args, caller, **kw):
        with self.assertRaises(registry.CmdError) as c:
            self.hub_call(name, args, caller, **kw)
        return c.exception

    def test_a_hub_session_is_asked_before_stopping_a_peer_sessions_process(self):
        """Review: forwarded with --machine, the hub saw only grovy:machine and the peer a caller outside every
        session: hub session a stopped pc:a's process without any ask (session.stop pc:a asks)."""
        load_taskmgr(self, self.hub)   # the hub has the plugin too, as usual
        k = self.pane.spawn()
        e = self.hub_err("taskmgr.process.stop", {"process": str(k)}, S("a"), ask=False)
        self.assertEqual(e.code, "denied")
        self.assertIn("OK", e.message)
        self.assertTrue(alive(k))
        res, _ = peercmds.resolve(self.hub, self.pc(), "taskmgr.process.stop", {"process": str(k)}, S("a"), [],
                                  need=True)
        self.assertIn(("grovy:session", "pc:a"), res)   # what the hub's grants and asks see
        write_grants({"deny": ["taskmgr.process.stop(pc:a)"]})   # hub grants naming the peer's session apply
        self.addCleanup(drop_grants)
        self.assertIn("not allowed", self.hub_err("taskmgr.process.stop", {"process": str(k)}, S("b"),
                                                  ask=False).message)
        drop_grants()
        self.assertTrue(self.hub_call("taskmgr.process.stop", {"process": str(k)})["gone"])   # you: as before

    def test_a_hub_without_the_command_refuses_what_would_ask(self):
        k = self.pane.spawn()
        e = self.hub_err("taskmgr.process.stop", {"process": str(k)}, S("a"), ask=False)
        self.assertEqual(e.code, "denied")
        self.assertIn("no such command", e.message)
        self.assertTrue(alive(k))
        got = self.hub_call("taskmgr.process.list", {}, S("a"))   # a read: allowed; no command lines though
        self.assertIn("$unknown", next(p for p in got if p["pid"] == k)["argv"])
        self.assertTrue(self.hub_call("taskmgr.process.stop", {"process": str(k)})["gone"])


if __name__ == "__main__":
    unittest.main()
