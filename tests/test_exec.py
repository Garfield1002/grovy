"""The exec plugin (plugins/exec.py): programs run as jobs, through the public interface: the registry, the socket,
the CLI, the REPL, a restarted Store, a real grovyd killed and restarted, a hub and its peer."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401
import signal  # noqa: E402
from grovylib import cmdcli, cmdclient, grants, objects, registry, repl  # noqa: E402
from test_transfer import load_builtins, write_grants, drop_grants, until  # noqa: E402

U = registry.Caller.user()
L = registry.Caller("local", cwd="/")
SH = shutil.which("sh")
SLEEP = os.path.realpath(shutil.which("sleep"))


def S(name):
    return registry.Caller("session", name)


def alive(pid):
    """Whether process `pid` still runs (a zombie, exited and not yet collected, doesn't)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def group_pids(pgid):
    out = []
    for n in os.listdir("/proc"):
        if n.isdigit():
            try:
                with open(f"/proc/{n}/stat") as f:
                    rest = f.read().rsplit(")", 1)[1].split()
                if int(rest[2]) == pgid and rest[0] != "Z":
                    out.append(int(n))
            except (OSError, ValueError, IndexError):
                pass
    return out


REG = {"a": {"cwd": "/a", "created": 1}, "b": {"cwd": "/b", "created": 2},
       "boxed": {"cwd": "/c", "created": 3, "launcher": {"name": "tup", "opts": {}, "id": "0123456789ab"}}}


class ExecCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: dict(REG))
        self.reg.start()
        drop_grants()
        self.addCleanup(drop_grants)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GROVY_CLAUDE", None)
        os.environ.pop("CCS_CLAUDE", None)
        self.host = load_builtins(self.store, self.dir)
        self.mod = sys.modules["grovy_plugin_exec"]
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.pids = []
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in self.pids:   # never a test's sleep left behind, pass or fail
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception

    def start(self, argv, caller=L, **args):
        j = self.call("exec.new", dict({"argv": argv, "cwd": self.d}, **args), caller)
        rec = until(lambda: (lambda g: g if isinstance(g.get("pid"), int) or g["state"] != "running" else None)(
            self.call("exec.get", {"job": j["job"]}, caller)))
        if isinstance(rec.get("pid"), int):
            self.pids.append(rec["pid"])
        return j

    def settle(self, j, caller=L, wait=20):
        p = self.call("promise.get", {"promise": j["result"]["$promise"], "wait": wait}, caller)
        self.assertNotEqual(p["state"], "pending")
        return p

    def output(self, h, caller=L):
        if h is None:
            return None
        r = self.call("stream.get", {"stream": h["$stream"], "max": objects.READ_MAX}, caller)
        return base64.b64decode(r["data"])

    def run_it(self, argv, caller=L, **args):
        j = self.start(argv, caller, **args)
        p = self.settle(j, caller)
        rec = self.call("exec.get", {"job": j["job"]}, caller)
        return j, p, rec

    def restart(self):
        self.host.unload("exec")
        st = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st.reconcile()
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = load_builtins(st, self.dir)
        self.store = st


class TestRun(ExecCase):
    def test_output_exit_code_and_the_promise(self):
        j, p, rec = self.run_it(["sh", "-c", "echo out; echo err >&2; exit 3"])
        self.assertEqual(set(j) >= {"job", "state", "stdout", "stderr", "log", "result", "cancel", "watch"}, True)
        self.assertEqual(j["cancel"], {"cmd": "exec.stop", "args": {"job": j["job"]}})
        self.assertEqual(p["state"], "resolved")   # it ran: done, whatever its exit code
        self.assertEqual((p["value"]["exit_code"], p["value"]["signal"]), (3, None))
        self.assertEqual((rec["state"], rec["exit_code"], rec["stdout_bytes"], rec["stderr_bytes"]), ("done", 3, 4, 4))
        self.assertEqual((self.output(j["stdout"]), self.output(j["stderr"])), (b"out\n", b"err\n"))
        self.assertEqual(self.call("stream.get", {"stream": j["stdout"]["$stream"]})["state"], "closed")
        self.assertEqual(rec["program"], os.path.realpath(SH))
        self.assertEqual(rec["cwd"], self.d)
        self.assertNotIn("_proc", rec)
        log = [json.loads(x) for x in self.output(j["log"]).decode().splitlines()]
        self.assertEqual([x["event"] for x in log], ["started", "ended"])

    def test_merged_output_input_text_and_cwd(self):
        j, p, rec = self.run_it(["sh", "-c", "pwd; cat; echo e >&2"], merge=True, input="from stdin\n")
        self.assertIsNone(j["stderr"])
        self.assertEqual(self.output(j["stdout"]), f"{self.d}\nfrom stdin\ne\n".encode())
        self.assertEqual(rec["stdin"], "text")

    def test_a_signal_ends_it(self):
        j, p, rec = self.run_it(["sh", "-c", "kill -SEGV $$"])
        self.assertEqual((rec["state"], rec["exit_code"], rec["signal"]), ("done", None, "SEGV"))
        self.assertEqual(cmdclient.exit_status(rec), 128 + signal.SIGSEGV)

    def test_never_a_shell(self):
        j, p, rec = self.run_it(["echo", "$HOME; rm -rf /", "`x`"])
        self.assertEqual(self.output(j["stdout"]), b"$HOME; rm -rf / `x`\n")

    def test_stdin_from_a_stream_as_it_grows(self):
        w = self.call("stream.new", {"open": True})
        j = self.start(["cat"], stdin=w["id"])
        self.call("stream.send", {"writer": w["writer"], "text": "one\n"})
        until(lambda: self.call("exec.get", {"job": j["job"]})["stdout_bytes"] == 4)
        self.assertEqual(self.call("exec.get", {"job": j["job"]})["state"], "running")   # it waits for more
        self.call("stream.send", {"writer": w["writer"], "text": "two\n"})
        self.call("stream.finish", {"writer": w["writer"]})
        self.assertEqual(self.settle(j)["value"]["exit_code"], 0)
        self.assertEqual(self.output(j["stdout"]), b"one\ntwo\n")
        self.assertEqual(self.err("exec.new", {"argv": ["cat"], "input": "x", "stdin": w["id"]}).code, "invalid")

    def test_a_stream_the_caller_cant_read_is_refused(self):
        w = self.call("stream.new", {"text": "secret"}, U)
        write_grants({"sessions": {"a": {"deny": ["stream.get"]}}})
        e = self.err("exec.new", {"argv": ["cat"], "stdin": w["id"], "cwd": self.d}, S("a"))
        self.assertEqual(e.code, "denied")

    def test_env_and_who_a_sessions_program_is(self):
        j, p, rec = self.run_it(["sh", "-c", 'echo "$X|$GROVY_SESSION|${GROVY_SOCK:+sock}"'], S("a"), env={"X": "1"})
        self.assertEqual(self.output(j["stdout"], S("a")), b"1|a|sock\n")
        self.assertEqual(rec["env"], ["X"])   # names only: values may be secrets
        with mock.patch.dict(os.environ, {"GROVY_SESSION": "grovyd-own", "TMUX_PANE": "%9"}):
            j, p, rec = self.run_it(["sh", "-c", 'echo "$GROVY_SESSION|$TMUX_PANE"'])
        self.assertEqual(self.output(j["stdout"]), b"|\n")   # never grovyd's own pane
        e = self.err("exec.new", {"argv": ["true"], "env": {"GROVY_SOCK": "/x"}}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(self.err("exec.new", {"argv": ["true"], "env": {"A B": "1"}}).code, "invalid")

    def test_not_found_and_not_runnable(self):
        self.assertEqual(self.err("exec.new", {"argv": ["no-such-program-xyz"]}).code, "not_found")
        with open(os.path.join(self.d, "plain"), "w") as f:
            f.write("x")
        self.assertEqual(self.err("exec.new", {"argv": ["./plain"], "cwd": self.d}).code, "denied")
        self.assertEqual(self.err("exec.new", {"argv": []}).code, "invalid")
        self.assertEqual(self.err("exec.new", {"argv": ["true"], "cwd": self.d + "/nope"}).code, "not_found")

    def test_a_relative_program_is_from_its_folder(self):
        p = os.path.join(self.d, "hi.sh")
        with open(p, "w") as f:
            f.write("#!/bin/sh\necho hi \"$@\"\n")
        os.chmod(p, 0o755)
        j, _, rec = self.run_it(["./hi.sh", "there"])
        self.assertEqual(self.output(j["stdout"]), b"hi there\n")
        self.assertEqual(rec["program"], p)


class TestInSearch(ExecCase):
    def test_programs_are_found_by_search_and_only_by_their_owner(self):
        j, _, _ = self.run_it(["echo", "zebrafish"])
        got = self.call("search.find", {"query": "zebrafish", "kinds": ["program"]})
        hit = next(h for h in got["hits"] if h["kind"] == "program")
        self.assertEqual(hit["data"]["job"], j["job"])
        self.assertEqual(hit["actions"][0], {"label": "details", "cmd": "exec.get", "args": {"job": j["job"]}})
        other = self.call("search.find", {"query": "zebrafish", "kinds": ["program"]},
                          registry.Caller("session", "a"))
        self.assertFalse([h for h in other["hits"] if h["kind"] == "program"])


class TestStopping(ExecCase):
    def test_time_limit(self):
        j = self.start(["sleep", "30"], time_limit=0.3)
        p = self.settle(j)
        self.assertEqual((p["state"], p["error"]["code"]), ("rejected", "failed"))
        self.assertIn("time limit", p["error"]["message"])
        rec = self.call("exec.get", {"job": j["job"]})
        self.assertEqual((rec["state"], rec["timed_out"], rec["signal"]), ("failed", True, "TERM"))
        self.assertEqual(cmdclient.exit_status(rec), 124)
        self.assertFalse(alive(rec["pid"]))

    def test_stop_ends_its_whole_group(self):
        j = self.start(["sh", "-c", "sleep 30 & sleep 30; wait"])
        pid = self.call("exec.get", {"job": j["job"]})["pid"]
        until(lambda: len(group_pids(pid)) == 3)
        r = self.call("exec.stop", {"job": j["job"]})
        self.assertEqual(r["state"], "running")   # asked: it ends shortly
        p = self.settle(j)
        self.assertEqual(p["state"], "rejected")
        rec = self.call("exec.get", {"job": j["job"]})
        self.assertEqual((rec["state"], rec["signal"]), ("cancelled", "TERM"))
        self.assertEqual(cmdclient.exit_status(rec), 128 + signal.SIGTERM)   # as a shell says it
        until(lambda: group_pids(pid) == [])
        self.assertEqual(self.err("exec.stop", {"job": j["job"]}).code, "conflict")

    def test_force_kills_what_ignores_term(self):
        j = self.start(["sh", "-c", "trap '' TERM; echo ready; while :; do sleep 0.1; done"])
        until(lambda: self.call("exec.get", {"job": j["job"]})["stdout_bytes"] == 6)
        t0 = time.monotonic()
        self.call("exec.stop", {"job": j["job"], "force": True})
        self.settle(j)
        self.assertLess(time.monotonic() - t0, self.mod.STOP_GRACE)
        self.assertEqual(self.call("exec.get", {"job": j["job"]})["signal"], "KILL")

    def test_what_it_leaves_in_its_group_is_stopped_when_it_exits(self):
        j, p, rec = self.run_it(["sh", "-c", "sleep 30 >/dev/null 2>&1 & echo started"])
        self.assertEqual((rec["exit_code"], rec["left"]), (0, 1))
        until(lambda: group_pids(rec["pid"]) == [])

    def test_big_output_is_read_to_the_end_and_what_doesnt_fit_dropped(self):
        with mock.patch.object(objects, "STREAM_MAX", 1 << 20):
            j, p, rec = self.run_it([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * (3 << 20))"])
        self.assertEqual((rec["state"], rec["exit_code"]), ("done", 0))   # never blocked on a full stream
        self.assertEqual(rec["stdout_bytes"], 3 << 20)
        self.assertEqual(rec["dropped"]["stdout"], (3 << 20) - (1 << 20))
        self.assertIn("too large", rec["output_error"])
        g = self.call("stream.get", {"stream": j["stdout"]["$stream"], "from": 0, "max": 10})
        self.assertEqual((g["state"], g["size"]), ("failed", 1 << 20))
        self.assertIn("dropped", g["error"]["message"])

    def test_the_caller_disconnecting_leaves_it_running(self):
        """A socket caller (a frontend) that goes away: its program goes on, and is found again."""
        sdir = tempfile.mkdtemp(dir=TMP)
        self.store.panes = __import__("grovylib.identity", fromlist=["x"]).Panes(self.dir, lambda: {})
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.dir}):
            srv = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        srv.store, srv.url = self.store, "http://grovy.test/"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.dir}):
            s.connect(core.sock_path())
        s.sendall(json.dumps({"type": "cmd", "name": "exec.new",
                              "args": {"argv": ["sh", "-c", "sleep 0.5; echo still here"], "cwd": sdir}}).encode()
                  + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            data += s.recv(65536)
        j = json.loads(data)["result"]
        s.close()   # gone before its program ended
        p = self.settle(j)
        self.assertEqual(p["value"]["exit_code"], 0)
        self.assertEqual(self.output(j["stdout"]), b"still here\n")


class TestWho(ExecCase):
    def test_a_contained_session_is_refused(self):
        e = self.err("exec.new", {"argv": ["true"], "cwd": self.d}, S("boxed"))
        self.assertEqual(e.code, "denied")
        self.assertIn("container", e.message)
        self.assertIn("tup", e.message)
        # one grovy can't look up: never a guess
        self.assertIn("can't be told", self.err("exec.new", {"argv": ["true"], "cwd": self.d}, S("ghost")).message)
        # sessions started through a wrapper grovy can't see into
        with mock.patch.dict(os.environ, {"GROVY_CLAUDE": "/opt/box/claude"}):
            e = self.err("exec.new", {"argv": ["true"], "cwd": self.d}, S("a"))
        self.assertIn("GROVY_CLAUDE", e.message)
        # a rule made by a contained session is that session
        e = self.err("exec.new", {"argv": ["true"], "cwd": self.d}, registry.Caller.for_rule("r1", S("boxed")))
        self.assertEqual(e.code, "denied")
        # another machine's session: its hub doesn't say
        for p in ("peer:hub/session:x", "peer:hub/rule:r1@session:x"):
            e = self.err("exec.new", {"argv": ["true"], "cwd": self.d}, registry.Caller(p, via="peer"))
            self.assertIn("another machine", e.message)
        api = self.host.apis["exec"]
        self.assertIsNone(api.contained(registry.Caller("peer:hub/local", via="peer")))
        self.assertIsNone(api.contained(U))
        self.assertIsNone(api.contained(L))
        self.assertIsNone(api.contained(S("a")))
        self.assertIsNotNone(api.contained(registry.Caller("grovy")))
        # an ordinary session runs it
        self.assertEqual(self.run_it(["true"], S("a"))[2]["exit_code"], 0)

    def test_grants_decide(self):
        write_grants({"sessions": {"a": {"deny": ["exec.new"]}}})
        self.assertEqual(self.err("exec.new", {"argv": ["true"], "cwd": self.d}, S("a")).code, "denied")
        self.assertEqual(self.run_it(["true"], S("b"))[2]["exit_code"], 0)
        # on the program itself, and on its folder
        write_grants({"sessions": {"b": {"deny": [f"exec.new({SLEEP})"]}}})
        e = self.err("exec.new", {"argv": ["sleep", "0"], "cwd": self.d}, S("b"))
        self.assertEqual(e.code, "denied")
        self.assertIn(SLEEP, e.message)
        write_grants({"sessions": {"b": {"deny": [f"exec.new({self.d})"]}}})
        self.assertEqual(self.err("exec.new", {"argv": ["true"], "cwd": self.d}, S("b")).code, "denied")
        # the folder it defaults to (the caller's) is checked as if it had been given
        e = self.err("exec.new", {"argv": ["true"]}, registry.Caller("session", "b", cwd=self.d))
        self.assertEqual(e.code, "denied")
        drop_grants()
        # the defaults: allowed, without asking
        self.assertEqual(self.run_it(["true"], S("b"))[2]["exit_code"], 0)

    def test_grovys_own_folders(self):
        e = self.err("exec.new", {"argv": ["true"], "cwd": core.state_dir()}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(self.run_it(["true"], U, cwd=core.state_dir())[2]["exit_code"], 0)   # yours

    def test_only_the_owner_and_you_see_it(self):
        j, _, _ = self.run_it(["true"], S("a"))
        self.assertEqual(self.err("exec.get", {"job": j["job"]}, S("b")).code, "not_found")
        self.assertEqual(self.err("exec.stop", {"job": j["job"]}, S("b")).code, "not_found")
        self.assertEqual([x["job"] for x in self.call("exec.list", {}, S("a"))], [j["job"]])
        self.assertEqual(self.call("exec.list", {}, S("b")), [])
        self.assertEqual(self.call("exec.get", {"job": j["job"]}, U)["who"], "session a")
        self.call("exec.remove", {"job": j["job"]}, S("a"))
        self.assertEqual(self.err("stream.get", {"stream": j["stdout"]["$stream"]}, U).code, "not_found")

    def test_a_history_the_oldest_finished_make_room(self):
        """`!ls` a few hundred times from the REPL (`local`) must not end in \"you have 200 jobs kept\" (nor in the
        500-streams cap): the oldest finished ones go, with their output."""
        import gc
        from grovylib import jobs as jobs_mod
        js = [o for o in gc.get_objects() if isinstance(o, jobs_mod.Jobs) and o.api is self.host.apis["exec"]][0]
        self.assertEqual(js.kept, self.mod.KEPT)
        js.kept = 3
        runs = [self.run_it(["true"])[0] for _ in range(5)]
        self.assertEqual([x["job"] for x in self.call("exec.list")], [r["job"] for r in runs[2:]])
        self.assertEqual(self.err("stream.get", {"stream": runs[0]["stdout"]["$stream"]}, U).code, "not_found")
        self.assertEqual(self.call("stream.get", {"stream": runs[4]["stdout"]["$stream"]})["state"], "closed")
        # a running one is never dropped: past the history, it is the cap that answers
        j = self.start(["sleep", "30"])
        self.assertEqual(len(self.call("exec.list")), 3)
        self.assertEqual(self.call("exec.get", {"job": j["job"]})["state"], "running")
        self.call("exec.stop", {"job": j["job"], "force": True})

    def test_a_watch_hears_it_end(self):
        j = self.start(["sleep", "0.3"])
        sub = self.store.objects.subscribe(U, handle=j["state"]["$watch"])
        self.addCleanup(sub.close)
        end = time.monotonic() + 10
        seen = None
        while time.monotonic() < end:
            m = sub.next(5)
            if m and m.get("value", {}).get("state") == "done":
                seen = m["value"]
                break
        self.assertEqual(seen["exit_code"], 0)


class TestRestart(ExecCase):
    def test_grovyd_stopping_stops_its_programs(self):
        j = self.start(["sh", "-c", "sleep 30 & sleep 30"])
        pid = self.call("exec.get", {"job": j["job"]})["pid"]
        until(lambda: len(group_pids(pid)) == 3)
        t0 = time.monotonic()
        self.host.stop()   # serve()'s cleanup
        self.assertLess(time.monotonic() - t0, 3.5)
        until(lambda: group_pids(pid) == [])
        self.restart()
        rec = self.call("exec.get", {"job": j["job"]})
        self.assertEqual(rec["state"], "interrupted")   # never "done": it didn't end on its own
        self.assertNotIn("stopped_at_start", rec)

    def test_a_crash_leaves_it_to_the_next_start(self):
        """grovyd killed (or SIGHUP, or an in-place restart): nothing stopped it; the next start does."""
        with mock.patch.object(self.mod.Proc, "stop", lambda *a, **k: None):
            j = self.start(["sh", "-c", "sleep 30 & sleep 30"])
            pid = self.call("exec.get", {"job": j["job"]})["pid"]
            until(lambda: len(group_pids(pid)) == 3)
            self.host.unload("exec")   # as if the process were gone: its thread can't stop it
            time.sleep(0.3)
            self.assertEqual(len(group_pids(pid)), 3)
            self.restart()
        rec = self.call("exec.get", {"job": j["job"]})
        self.assertEqual((rec["state"], rec["stopped_at_start"]), ("interrupted", 3))
        self.assertEqual(group_pids(pid), [])
        p = self.call("promise.get", {"promise": j["result"]["$promise"]})
        self.assertEqual(p["state"], "rejected")
        self.assertEqual(self.call("stream.get", {"stream": j["stdout"]["$stream"]})["state"], "failed")
        # done once: a later start doesn't look for it again
        self.restart()
        self.assertEqual(self.call("exec.get", {"job": j["job"]})["state"], "interrupted")

    def test_a_pid_given_to_another_process_since_is_left_alone(self):
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (other.kill(), other.wait()))
        m = self.mod
        rec = {"id": "x", "was": "running", "progress": {"_proc": {"pgid": other.pid, "start": 1, "boot": m.boot_id()}}}
        self.on_interrupted(rec)   # its pid's start time isn't the one recorded: another process
        self.assertTrue(alive(other.pid))
        self.assertNotIn("stopped_at_start", rec["progress"])
        rec["progress"]["_proc"].update(start=m.start_of(other.pid), boot="another-boot")
        self.on_interrupted(rec)   # recorded before a reboot
        self.assertTrue(alive(other.pid))
        rec["progress"]["_proc"]["boot"] = m.boot_id()
        rec["was"] = "queued"   # never started
        self.on_interrupted(rec)
        self.assertTrue(alive(other.pid))
        rec["was"] = "running"   # the very one: stopped
        self.on_interrupted(rec)
        self.assertEqual(rec["progress"]["stopped_at_start"], 1)
        other.wait(5)

    def on_interrupted(self, rec):
        """Run the plugin's on_interrupted option as the next start would (the Jobs object keeps it)."""
        import gc
        from grovylib import jobs as jobs_mod
        js = [o for o in gc.get_objects() if isinstance(o, jobs_mod.Jobs) and o.api is self.host.apis["exec"]]
        js[0].on_interrupted(rec)


class TestFrontends(ExecCase):
    def setUp(self):
        super().setUp()
        from grovylib import identity
        self.store.panes = identity.Panes(self.store.dir, lambda: {})   # this process: "local"
        env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.store.dir})
        env.start()
        self.addCleanup(env.stop)
        for k in ("GROVY_SESSION", "CCS_SESSION", "GROVY_SOCK"):
            os.environ.pop(k, None)
        self.srv = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.srv.store, self.srv.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def repl(self, text, as_json=False, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err, interactive=False, as_json=as_json)
        r._cwd = cwd or self.d
        for line in text.splitlines():
            r.line(line)
        return r, out.getvalue(), err.getvalue()

    def test_the_cli_takes_the_rest_of_the_line_as_argv(self):
        desc = self.call("command.get", {"name": "exec.new"})
        args, opts = cmdcli.parse_args(desc, ["--cwd", "/tmp", "--wait", "grep", "--color", "-n", "x", "--json"])
        self.assertEqual(args, {"cwd": "/tmp", "argv": ["grep", "--color", "-n", "x", "--json"]})
        self.assertEqual((opts["wait"], opts["json"]), (True, False))
        args, _ = cmdcli.parse_args(desc, ["--merge", "--", "ls", "-l"])
        self.assertEqual(args, {"merge": True, "argv": ["ls", "-l"]})
        args, _ = cmdcli.parse_args(desc, ["--argv", '["a", "b"]'])   # as JSON, as before
        self.assertEqual(args, {"argv": ["a", "b"]})
        args, _ = cmdcli.parse_args(desc, ['["a", "b"]'])   # one word that is a JSON list: as before
        self.assertEqual(args, {"argv": ["a", "b"]})
        args, _ = cmdcli.parse_args(desc, ["[", "-f", "x", "]"])   # test(1) as `[`
        self.assertEqual(args, {"argv": ["[", "-f", "x", "]"]})
        # another command's list of text, last: the rest of the line too (and its JSON form still works)
        git = self.call("command.get", {"name": "git.link.get"})
        self.assertEqual(cmdcli.parse_args(git, ["t1", "main", "dev"])[0], {"session": "t1", "names": ["main", "dev"]})
        self.assertEqual(cmdcli.parse_args(git, ["t1", '["main"]'])[0], {"session": "t1", "names": ["main"]})

    def test_cli_wait_prints_it_live_and_exits_with_its_code(self):
        out, err = io.BytesIO(), io.BytesIO()
        fake_out = mock.Mock(buffer=out, isatty=lambda: False)
        fake_err = mock.Mock(buffer=err, isatty=lambda: False)
        with mock.patch("sys.stdout", fake_out), mock.patch("sys.stderr", fake_err):
            code = cmdcli.run("exec.new", ["--wait", "--cwd", self.d, "sh", "-c", "echo hi; echo oops >&2; exit 7"])
        self.assertEqual((code, out.getvalue(), err.getvalue()), (7, b"hi\n", b"oops\n"))

    def test_the_repl_bang_runs_a_program(self):
        r, out, err = self.repl("!sh -c 'echo $0 here; exit 2' prog\n"
                                "$1.exit_code\n"
                                "!echo a b\n")
        self.assertEqual(out, "prog here\n2\na b\n", err)
        self.assertEqual(r.failed, 2)   # (the last failing line's status)
        self.assertEqual(r.results[0]["state"], "done")
        # twig's `!x` is still `not x`
        r, out, err = self.repl("!true\nlet x = false\n!x\n")
        self.assertEqual(out.splitlines()[-1], "true", err)

    def test_the_repl_pipes_a_stream_in_merges_and_runs_in_the_background(self):
        src = os.path.join(self.d, "in.txt")
        with open(src, "w") as f:
            f.write("b\na\nc\n")
        r, out, err = self.repl(f"files get {src}\n"
                                "!sort < $1\n"
                                "!sh -c 'echo x >&2' 2>&1\n"
                                "!wc -c < \"hello\"\n")
        self.assertEqual(err, "")
        self.assertTrue(out.endswith("a\nb\nc\nx\n5\n"), out)
        self.assertIsNone(r.results[2]["stderr"])
        r, out, err = self.repl("!sleep 30 &\n")
        j = r.results[-1]
        self.assertEqual(self.call("exec.get", {"job": j["job"]})["state"], "running")
        self.pids.append(until(lambda: self.call("exec.get", {"job": j["job"]})["pid"]))
        self.call("exec.stop", {"job": j["job"], "force": True})

    def test_ctrl_c_stops_the_program(self):
        """Ctrl-C while a program runs in the foreground: its job is stopped (not left running)."""
        r = repl.Repl(out=io.StringIO(), err=io.StringIO(), interactive=True)
        r._cwd = self.d
        real, n = cmdclient.settle, [0]

        def interrupted(*a, **k):   # the first wait is cut short by Ctrl-C
            n[0] += 1
            if n[0] == 1:
                time.sleep(0.3)
                raise KeyboardInterrupt
            return real(*a, **k)
        with mock.patch.object(cmdclient, "settle", interrupted):
            r.line("!sleep 30")
        rec = r.results[-1]
        self.assertEqual((rec["state"], rec["signal"]), ("cancelled", "TERM"))
        self.assertFalse(alive(rec["pid"]))
        self.assertEqual(r.failed, 128 + signal.SIGTERM)


@slow
class TestRealDaemon(unittest.TestCase):
    """A real grovyd, stopped with SIGTERM and killed with SIGKILL: its programs never outlive it unnoticed."""

    def serve(self, d, port):
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "GROVY_SESSION", "GROVY_SOCK")}
        env.update(GROVY_STATE_DIR=d, GROVY_UPDATE_CHECK="off", TMUX_TMPDIR=d, GROVY_HOME=os.path.join(d, "home"))
        os.makedirs(os.path.join(d, "home"), exist_ok=True)
        return subprocess.Popen([sys.executable, os.path.join(ROOT, "grovy.py"), "serve", "--bind", "127.0.0.1",
                                 "--port", str(port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def client(self, d, name, args):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": d}):
            for k in ("GROVY_SESSION", "GROVY_SOCK"):
                os.environ.pop(k, None)
            return cmdclient.call(name, args, timeout=10)

    def ready(self, d):
        def up():
            try:
                return "exec.new" in [c["name"] for c in self.client(d, "command.list", {})]
            except cmdclient.CommandError:
                return False
        until(up, 20)

    def test_sigterm_stops_and_sigkill_leaves_it_to_the_next_start(self):
        d = tempfile.mkdtemp(dir=TMP)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        g = self.serve(d, port)
        self.addCleanup(lambda: (g.poll() is None and g.kill(), g.wait()))
        self.ready(d)
        j = self.client(d, "exec.new", {"argv": ["sleep", "300"], "cwd": TMP})
        pid = until(lambda: self.client(d, "exec.get", {"job": j["job"]})["pid"])
        self.addCleanup(lambda: os.killpg(pid, signal.SIGKILL) if alive(pid) else None)
        g.send_signal(signal.SIGTERM)
        g.wait(15)
        self.assertFalse(alive(pid), "grovyd stopped and left its program running")
        # killed outright: the program survives it, and the next start stops it
        g = self.serve(d, port)
        self.ready(d)
        self.assertEqual(self.client(d, "exec.get", {"job": j["job"]})["state"], "interrupted")
        j = self.client(d, "exec.new", {"argv": ["sleep", "300"], "cwd": TMP})
        pid2 = until(lambda: self.client(d, "exec.get", {"job": j["job"]})["pid"])
        self.addCleanup(lambda: os.killpg(pid2, signal.SIGKILL) if alive(pid2) else None)
        g.kill()
        g.wait(10)
        time.sleep(0.3)
        self.assertTrue(alive(pid2))
        g = self.serve(d, port)
        self.addCleanup(lambda: (g.poll() is None and g.kill(), g.wait()))
        self.ready(d)
        rec = self.client(d, "exec.get", {"job": j["job"]})
        self.assertEqual((rec["state"], rec.get("stopped_at_start")), ("interrupted", 1))
        until(lambda: not alive(pid2))
        g.send_signal(signal.SIGTERM)
        g.wait(15)


@slow
class TestExecOnAPeer(unittest.TestCase):
    """`--machine pc` / `@pc`: the program runs on pc, its grants and its contained-or-not rules deciding there."""

    def setUp(self):
        import test_peers
        drop_grants()
        self.addCleanup(drop_grants)
        self.case = test_peers.TestPeerCommands("test_machine_lists_that_machines_own")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.addCleanup(self.case.tearDown)
        load_builtins(self.case.peer, self.case.peer.dir)
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))

    def test_runs_there_and_a_hub_session_is_refused(self):
        c = self.case
        j = c.call("exec.new", {"argv": ["sh", "-c", "echo on pc"], "cwd": self.d}, machine="pc")
        p = c.call("promise.get", {"promise": j["result"]["$promise"], "wait": 20})   # a hub handle, routed there
        self.assertEqual((p["state"], p["value"]["exit_code"]), ("resolved", 0))
        out = c.call("stream.get", {"stream": j["stdout"]["$stream"]})
        self.assertEqual(base64.b64decode(out["data"]), b"on pc\n")
        g = c.call("exec.get", {"job": j["job"]}, machine="pc")
        self.assertEqual(g["state"], "done")
        # a hub session: whether it runs in a container on the hub isn't something pc can know
        e = c.err("exec.new", {"argv": ["true"], "cwd": self.d}, caller=registry.Caller("session", "a"),
                  machine="pc")
        self.assertEqual(e.code, "denied")
        self.assertIn("another machine", e.message)
        # a hub's program (local there) may; pc's own grants decide
        L = registry.Caller("local", cwd="/")
        j = c.call("exec.new", {"argv": ["true"], "cwd": self.d}, caller=L, machine="pc")
        self.assertEqual(c.call("promise.get", {"promise": j["result"]["$promise"], "wait": 20}, caller=L)["state"],
                         "resolved")
        write_grants({"peers": {"hub": {"deny": ["exec.new"]}}})
        self.assertEqual(c.err("exec.new", {"argv": ["true"], "cwd": self.d}, caller=L, machine="pc").code,
                         "denied")


if __name__ == "__main__":
    unittest.main()
