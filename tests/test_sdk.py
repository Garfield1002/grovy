"""SDK sessions (grovylib/sdkrun.py): the headless-claude backend, against a fake claude that speaks the stream protocol
(tests/fake_claude_sdk.py), the real runner in a subprocess and the real daemon socket in front of a Store."""
from _base import *  # noqa: F401,F403
from _base import TMP, ROOT, StoreCase, ev  # noqa: F401
from grovylib import perms, sdkrun

FAKE = os.path.join(ROOT, "tests", "fake_claude_sdk.py")


def wait(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.02)
    return pred()


class Server(grovyd.SockServer):
    """The daemon's socket, remembering its connections so a "restart" can drop them like a dying process does."""
    conns = None

    def get_request(self):
        c, a = super().get_request()
        self.conns.append(c)
        return c, a


class SdkCase(unittest.TestCase):
    NAME = "s1"

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.proj = tempfile.mkdtemp(dir=TMP)
        self.flog = os.path.join(self.sdir, "fake.log")
        env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir, "GROVY_CLAUDE": FAKE, "FAKE_LOG": self.flog,
                                           "GROVY_SESSION": self.NAME})
        env.start()
        self.addCleanup(env.stop)
        with open(os.path.join(self.sdir, "sessions.json"), "w") as f:
            json.dump({self.NAME: {"name": self.NAME, "cwd": self.proj, "kind": "sdk", "args": []}}, f)
        self.store = store.Store(self.sdir, tmux_live=lambda: {self.NAME: "%1"})
        self.store.reconcile()
        self.procs = []
        self.addCleanup(self.stop_runners)
        self.serve()

    def serve(self):
        path = core.sock_path()
        if os.path.exists(path):
            os.unlink(path)
        self.sock = Server(path, grovyd.SockHandler)
        self.sock.conns = []
        self.sock.store = self.store
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()

    def stop_daemon(self):
        self.sock.shutdown()
        self.sock.server_close()
        for c in self.sock.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        os.unlink(core.sock_path())

    def stop_runners(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        try:
            self.sock.shutdown()
            self.sock.server_close()
        except Exception:
            pass

    def start(self, *extra):
        self.err = open(os.path.join(self.sdir, "runner.err"), "w")
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "grovy.py"), "sdk-run", self.NAME, "--", *extra],
                             cwd=self.proj, stdout=subprocess.DEVNULL, stderr=self.err)
        self.procs.append(p)
        return p

    def state(self):
        return self.store.sessions[self.NAME]["state"]

    def up(self, *extra):
        p = self.start(*extra)
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())
        return p

    def diag(self):
        return f"state={self.state()} err={open(os.path.join(self.sdir, 'runner.err')).read()}"

    def types(self):
        return [r["type"] for r in self.store.events.get(self.NAME, ())]

    def fake_in(self):
        with open(self.flog) as f:
            return [json.loads(l) for l in f]

    def say(self, text):
        self.assertEqual(self.store.enqueue(self.NAME, text)[0], 200)


class TestRunnerArgv(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CLAUDE": "claude"})
        p.start()
        self.addCleanup(p.stop)

    def test_a_new_conversation(self):
        argv, sid = sdkrun.claude_argv("s1", ["--permission-mode", "default"])
        self.assertEqual(argv[:8], ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                    "--verbose", "--permission-prompt-tool"])
        self.assertEqual(argv[argv.index("--permission-prompt-tool") + 1], "stdio")
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
        self.assertNotIn("--system-prompt", argv)           # claude's own prompt stays
        self.assertIn("```widget", argv[argv.index("--append-system-prompt") + 1])
        settings = json.load(open(argv[argv.index("--settings") + 1]))
        self.assertNotIn("hooks", settings)                 # driven over the stream, not by command hooks
        self.assertNotIn("statusLine", settings)
        self.assertEqual(settings["permissions"]["additionalDirectories"], [core.attachments_dir()])
        self.assertIn("autoMode", settings)

    def test_resume_keeps_the_id_and_a_fork_gets_its_own(self):
        argv, sid = sdkrun.claude_argv("s1", ["--resume", "abc-1"])
        self.assertEqual(sid, "abc-1")
        self.assertNotIn("--session-id", argv)
        argv, sid = sdkrun.claude_argv("s1", ["--resume", "abc-1", "--fork-session"])
        self.assertNotEqual(sid, "abc-1")
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--resume") + 1], "abc-1")

    def test_the_default_model_applies_unless_the_session_has_its_own(self):
        claude.set_default_model("claude-opus-5-5")
        self.assertEqual(sdkrun.claude_argv("s1", [])[0][sdkrun.claude_argv("s1", [])[0].index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(sdkrun.claude_argv("s1", ["--model", "haiku"])[0].count("--model"), 1)

    def test_widgets_and_instructions_are_the_same_context_as_the_hook(self):
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": d, "GROVY_WIDGETS": "0"}):
            with open(os.path.join(d, "instructions.md"), "w") as f:
                f.write("my notes")
            argv = sdkrun.claude_argv("s1", [])[0]
            self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "my notes")
            hooked = hook.handle("s1", ev("SessionStart", source="clear"), post=lambda m: None)
            self.assertEqual(hooked["hookSpecificOutput"]["additionalContext"], "my notes")
            self.assertIsNone(hook.handle("s1", ev("SessionStart", source="clear"), post=lambda m: None, context=False))


class TestStartSession(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CLAUDE": sys.executable})
        p.start()
        self.addCleanup(p.stop)

    def new_session(self, name, kind, extra=()):
        calls = []

        def tmux(*a, check=True, **k):
            calls.append(a)
            return mock.Mock(returncode=1 if a[0] == "has-session" else 0, stdout="%1\n")
        with mock.patch.object(tmuxctl, "tmux", tmux), mock.patch.object(client, "notify_daemon", lambda *a: None):
            sessions.start_session(name, TMP, list(extra), kind)
        new = next(c for c in calls if c[0] == "new-session")
        return list(new[new.index("--") + 1:])

    def test_an_sdk_pane_runs_the_runner(self):
        argv = self.new_session("k1", "sdk", ["--resume", "x", "--model", "haiku"])
        self.assertEqual(argv, [sys.executable, os.path.join(core.HERE, "grovy.py"), "sdk-run", "k1", "--",
                                "--resume", "x", "--model", "haiku"])
        e = sessions.registry()["k1"]
        self.assertEqual((e["kind"], e["args"], sessions.kind_of(e)), ("sdk", ["--model", "haiku"], "sdk"))
        self.assertEqual(e["config"], claude.session_fingerprint("k1", "sdk"))
        self.assertNotEqual(e["config"], claude.session_fingerprint("k1"))   # the two backends run with different settings

    def test_a_tui_session_is_as_before_and_old_entries_are_tui(self):
        argv = self.new_session("k2", "tui")
        self.assertEqual(argv, [sys.executable, "--settings", claude.hook_settings("k2")])
        self.assertNotIn("kind", sessions.registry()["k2"])
        self.assertEqual(sessions.kind_of({"cwd": "/x"}), "tui")
        self.assertEqual(sessions.kind_of(sessions.registry()["k2"]), "tui")

    def test_resume_keeps_the_kind(self):
        self.new_session("k3", "sdk", ["--permission-mode", "default"])
        started = []
        with mock.patch.object(sessions, "start_session", lambda *a, **k: started.append(a)), \
                mock.patch.object(sessions, "check_started", lambda *a, **k: None), \
                mock.patch.object(tmuxctl, "tmux_alive", lambda n: False):
            sessions.resume_session("k3", fresh=True)
        self.assertEqual(started, [("k3", os.path.realpath(TMP), ["--permission-mode", "default"], "sdk")])


class TestLifecycleKind(StoreCase):
    def test_create_passes_the_kind_and_the_runtime_session_exposes_it(self):
        calls = []
        lc = mock.Mock()
        lc.trusted_projects.return_value = ["/a"]
        lc.start.side_effect = lambda *a, **k: calls.append((a, k))
        self.store.lifecycle = lc
        self.assertEqual(self.store.create("n1", "/a", False)[0], 200)
        self.assertEqual(self.store.create("n2", "/a", False, kind="sdk")[0], 200)
        self.assertEqual(calls, [(("n1", "/a", []), {}), (("n2", "/a", []), {"kind": "sdk"})])
        self.assertEqual(self.store.create("n3", "/a", False, kind="x")[0], 400)

    def test_kind_comes_from_the_registry_default_tui(self):
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}, "b": {"cwd": "/b", "kind": "sdk"}}):
            self.store.reconcile()
        self.assertEqual([self.store.summary(n)["kind"] for n in "ab"], ["tui", "sdk"])

    def test_prompts_and_escape_go_where_the_kind_says(self):
        st = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {})
        st.sessions["t"] = {"kind": "tui"}
        st.sessions["d"] = {"kind": "sdk"}
        with mock.patch.object(tmuxctl, "paste_prompt") as paste, mock.patch.object(tmuxctl, "send_key") as key, \
                mock.patch.object(sdkrun, "command") as cmd:
            st.paste("t", "hi", False, abort=lambda: None)
            st.paste("d", "/clear", True, abort=lambda: None)
            st.key("t", "Escape")
            st.key("d", "Escape")
            with self.assertRaises(RuntimeError):
                st.key("d", "1")
            with self.assertRaises(tmuxctl.PasteAborted):
                st.paste("d", "x", abort=lambda: "cancelled")
        paste.assert_called_once_with("t", "hi", False, abort=mock.ANY)
        key.assert_called_once_with("t", "Escape")
        self.assertEqual(cmd.call_args_list, [mock.call("d", {"op": "prompt", "text": "/clear"}),
                                              mock.call("d", {"op": "interrupt"})])

    def test_a_result_after_a_stop_changes_nothing_and_one_without_ends_the_turn(self):
        self.store.sessions["a"]["kind"] = "sdk"
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))
        self.store.turn_ended("b", {"reason": "interrupted"})   # a TUI session: ignored
        self.store.ingest("b", ev("UserPromptSubmit", prompt="x"))
        self.store.turn_ended("b", {"reason": "interrupted"})
        self.assertEqual(self.store.sessions["b"]["state"], "working")
        self.store.turn_ended("a", {"reason": "interrupted"})
        self.assertEqual((self.store.sessions["a"]["state"], self.store.sessions["a"]["activity"]), ("idle", "interrupted"))
        self.store.turn_ended("a", {"reason": "interrupted"})   # idle already: nothing
        self.assertEqual(self.store.sessions["a"]["state"], "idle")


class TestNoTimeout(StoreCase):
    """An SDK request waits as long as it takes; a TUI one still parks at the timeout."""

    def wait(self, name, p):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        res = {}
        t = threading.Thread(target=lambda: (res.update(r=self.store.wait_permission(p, b)),
                                             self.store.complete_permission(p, delivered=True)))
        t.start()
        return t, res

    def test_an_sdk_request_outlives_the_timeout_and_a_tui_one_parks(self):
        self.store.sessions["a"]["kind"] = "sdk"
        with mock.patch.object(perms, "PERM_TIMEOUT", 0.3):
            sdk = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
            tui = self.store.open_permission("b", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
            t1, r1 = self.wait("a", sdk)
            t2, r2 = self.wait("b", tui)
            t2.join(5)
            time.sleep(0.8)
            self.assertEqual(r2["r"]["decision"], "deny")   # parked (the TUI as before)
            self.assertTrue(t1.is_alive())
            self.assertEqual((sdk["status"], sdk["expires"], sdk["sdk"]), ("pending", None, True))
            self.assertEqual(self.store.decide(sdk["id"], "allow")[0], 200)   # not "expired"
            t1.join(5)
        self.assertEqual(r1["r"], {"decision": "allow"})
        self.assertFalse(self.store.perms[tui["id"]].get("sdk"))
        self.assertIsNotNone(tui["expires"])

    def test_an_sdk_plan_card_survives_other_main_agent_events(self):
        self.store.sessions["a"]["kind"] = "sdk"   # claude stays blocked on its request: only withdrawal ends it
        plan = self.store.open_permission("a", ev("PermissionRequest", tool_name="ExitPlanMode", tool_input={"plan": "x"}))
        self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        self.store.ingest("a", ev("PostToolUse", tool_name="Read"))
        self.assertEqual(plan["status"], "pending")

    def test_a_request_asked_again_replaces_the_old_card(self):
        self.store.sessions["a"]["kind"] = "sdk"
        first = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_use_id="t1"))
        other = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_use_id="t2"))
        again = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_use_id="t1"))
        self.assertEqual((first["status"], other["status"], again["status"]), ("expiring", "pending", "pending"))
        self.assertEqual(len(self.store.permissions()), 2)


class TestRunner(SdkCase):
    def test_startup_registers_hooks_and_synthesizes_session_start(self):
        self.up()
        init = next(m["in"] for m in self.fake_in() if m.get("in", {}).get("request", {}).get("subtype") == "initialize")
        hooks = init["request"]["hooks"]
        self.assertEqual(sorted(hooks), sorted(set(claude.HOOK_EVENTS) - {"PermissionRequest"}))
        self.assertEqual(hooks["Stop"], [{"matcher": None, "hookCallbackIds": ["cb_Stop"]}])
        argv = self.fake_in()[0]["argv"]
        sid = argv[argv.index("--session-id") + 1]
        s = self.store.sessions[self.NAME]
        self.assertEqual((s["claude_session_id"], s["activity"]), (sid, "session startup"))
        self.assertEqual(sessions.registry()[self.NAME]["claude_session_id"], sid)   # written like the TUI hook does
        self.assertTrue(s["transcript"].endswith(f"/{sid}.jsonl"))
        self.assertEqual(self.types(), ["SessionStart"])
        self.assertTrue(os.path.exists(core.sdk_sock_path(self.NAME)))

    def test_resume_is_a_resume_start_with_the_same_id(self):
        self.up("--resume", "11111111-1111-1111-1111-111111111111")
        self.assertEqual(self.store.sessions[self.NAME]["claude_session_id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(self.store.events[self.NAME][0]["data"]["source"], "resume")

    def test_a_prompt_runs_a_turn_through_the_hooks(self):
        self.up()
        self.say("hello there")
        self.assertTrue(wait(lambda: self.store.prompts and self.store.prompts[0]["status"] == "submitted"))
        self.assertTrue(wait(lambda: self.state() == "idle" and "Stop" in self.types()), self.diag())
        self.assertEqual(self.types(), ["SessionStart", "UserPromptSubmit", "Stop"])
        stop = self.store.events[self.NAME][-1]["data"]
        self.assertEqual(stop["last_assistant_message"], "done: hello there")
        sent = next(m["in"] for m in self.fake_in() if m.get("in", {}).get("type") == "user")
        self.assertEqual(sent["message"], {"role": "user", "content": "hello there"})
        self.assertEqual(self.store.summary(self.NAME)["kind"], "sdk")
        self.assertEqual(self.store.prompts[0]["status"], "submitted")

    def test_a_long_prompt_is_sent_whole(self):
        self.up()
        text = "word " * 8000   # TUI typing stops at 20k characters
        self.say(text)
        self.assertTrue(wait(lambda: "Stop" in self.types()), self.diag())
        sent = next(m["in"] for m in self.fake_in() if m.get("in", {}).get("type") == "user")
        self.assertEqual(sent["message"]["content"], text)

    def test_steering_comes_back_as_the_hook_output(self):
        self.up()
        with mock.patch.object(self.store, "take_steers", return_value="STEER ME"):
            self.say("use a tool")
            self.assertTrue(wait(lambda: "Stop" in self.types()), self.diag())
        replies = [m["in"]["response"] for m in self.fake_in()
                   if m.get("in", {}).get("type") == "control_response" and m["in"]["response"].get("response")]
        self.assertIn({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "STEER ME"}},
                      [r["response"] for r in replies])

    def permission(self):
        self.up()
        self.say("perm please")
        self.assertTrue(wait(lambda: self.state() == "needs_input"), self.diag())
        (p,) = self.store._pending(self.NAME)
        self.assertEqual((p["tool_name"], p["tool_input"]), ("Write", {"file_path": "/x/a.txt", "content": "hi"}))
        return p

    def answer_to_claude(self):
        assert wait(lambda: any(m.get("in", {}).get("response", {}).get("request_id") == "fake-2"
                                for m in self.fake_in()
                                if m.get("in", {}).get("type") == "control_response"))
        return next(m["in"]["response"]["response"] for m in self.fake_in()
                    if m.get("in", {}).get("type") == "control_response" and m["in"]["response"]["request_id"] == "fake-2")

    def test_a_permission_waits_for_the_user_and_allow_echoes_the_input(self):
        p = self.permission()
        time.sleep(0.5)   # nothing is decided on its own
        self.assertEqual(self.state(), "needs_input")
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 200)
        self.assertEqual(self.answer_to_claude(),
                         {"behavior": "allow", "updatedInput": {"file_path": "/x/a.txt", "content": "hi"}})
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())
        self.assertIn("PermissionResult", self.types())

    def test_deny_carries_the_users_words(self):
        p = self.permission()
        self.assertEqual(self.store.decide(p["id"], "deny", message="no, use a temp dir")[0], 200)
        r = self.answer_to_claude()
        self.assertEqual((r["behavior"], r["interrupt"]), ("deny", False))
        self.assertIn("no, use a temp dir", r["message"])
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())

    def test_interrupt_ends_the_turn_by_its_result(self):
        self.up()
        ended = []
        real = self.store.turn_ended
        self.store.turn_ended = lambda n, d: (ended.append(d), real(n, d))
        self.say("hang on")
        self.assertTrue(wait(lambda: self.state() == "working" and "UserPromptSubmit" in self.types()), self.diag())
        self.assertEqual(self.store.interrupt(self.NAME), (200, "interrupted"))
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())   # not "unknown": the result confirmed it
        self.assertEqual(self.store.sessions[self.NAME]["activity"], "interrupted")
        self.assertEqual([d["reason"] for d in ended], ["interrupted"])
        self.assertIn("Interrupted", self.types())
        self.assertNotIn("Stop", self.types())
        self.say("and again")   # usable afterwards
        self.assertTrue(wait(lambda: "Stop" in self.types()), self.diag())
        self.assertEqual([d["reason"] for d in ended], ["interrupted"])   # a normal turn sends no turn_ended

    def test_a_local_command_ends_by_its_result_and_confirms_the_prompt(self):
        self.up()
        ended = []
        real = self.store.turn_ended
        self.store.turn_ended = lambda n, d: (ended.append(d), real(n, d))
        with self.store.lock:   # as the queue does for a prompt it hands over
            self.store.prompts.append({"id": "p1", "session": self.NAME, "text": "/context", "status": "injected",
                                       "command": None, "created": core.now(), "updated": core.now(), "error": None})
            self.store._set(self.NAME, "working", "sending")
        sdkrun.command(self.NAME, {"op": "prompt", "text": "/context"})
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())
        self.assertEqual([(d["reason"], d["result"]) for d in ended], [("command", "## Context Usage\n42%")])
        self.assertEqual(self.store.prompts[0]["status"], "submitted")

    def test_clear_changes_the_conversation_id_and_is_not_a_second_end(self):
        self.up()
        before = self.store.sessions[self.NAME]["claude_session_id"]
        ended = []
        self.store.turn_ended = lambda n, d: ended.append(d)
        sdkrun.command(self.NAME, {"op": "prompt", "text": "/clear"})
        self.assertTrue(wait(lambda: self.store.sessions[self.NAME]["claude_session_id"] != before), self.diag())
        self.assertEqual(sessions.registry()[self.NAME]["claude_session_id"],
                         self.store.sessions[self.NAME]["claude_session_id"])
        time.sleep(0.5)
        self.assertEqual(ended, [])   # SessionStart(clear) ended it, like a Stop

    def test_the_status_line_is_built_from_the_stream(self):
        self.up()
        self.say("hello")
        self.assertTrue(wait(lambda: (self.store.sessions[self.NAME].get("meta") or {}).get("context") == 42), self.diag())
        meta = self.store.sessions[self.NAME]["meta"]
        self.assertEqual((meta["model"], meta["effort"], meta["fast"], meta["context"]), ("Haiku 5.5", "high", False, 42))
        self.assertEqual(meta["limits"], {"5h": {"used": 25, "resets": 1796752800}, "7d": {"used": 50, "resets": 1797130800}})

    def test_the_outbox_keeps_order_across_a_daemon_restart(self):
        self.up()
        self.stop_daemon()
        sdkrun.command(self.NAME, {"op": "prompt", "text": "while the daemon is down"})
        time.sleep(1.0)
        self.assertEqual(self.types(), ["SessionStart"])
        self.serve()
        self.assertTrue(wait(lambda: "Stop" in self.types()), self.diag())
        self.assertEqual(self.types(), ["SessionStart", "UserPromptSubmit", "Stop"])
        self.assertEqual(self.state(), "idle")

    def test_a_permission_survives_a_daemon_restart(self):
        p = self.permission()
        self.stop_daemon()
        self.store = store.Store(self.sdir, tmux_live=lambda: {self.NAME: "%1"})   # the new daemon, from what is on disk
        self.store.reconcile()
        self.serve()
        self.assertTrue(wait(lambda: self.store._pending(self.NAME)), self.diag())   # asked again
        self.assertEqual(self.store.decide(self.store._pending(self.NAME)[0]["id"], "allow")[0], 200)
        self.assertEqual(self.answer_to_claude()["behavior"], "allow")

    def test_a_permission_after_a_restart_is_one_card_and_one_answer(self):
        self.permission()
        self.stop_daemon()
        self.store = store.Store(self.sdir, tmux_live=lambda: {self.NAME: "%1"})
        self.store.reconcile()
        self.serve()
        self.assertTrue(wait(lambda: self.store._pending(self.NAME)), self.diag())
        time.sleep(1.5)   # a duplicate would have shown by now
        (p,) = self.store._pending(self.NAME)
        self.assertEqual(len(self.store.perms), 1)
        self.assertEqual(len(self.store.permissions()), 1)
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 200)
        self.answer_to_claude()
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())
        self.assertEqual(self.store.permissions(), [])
        self.assertEqual(len([m for m in self.fake_in() if m.get("in", {}).get("response", {}).get("request_id") == "fake-2"]), 1)

    def test_a_decision_made_before_a_restart_is_not_asked_or_applied_again(self):
        p = self.permission()
        self.assertEqual(self.store.decide(p["id"], "deny")[0], 200)
        self.answer_to_claude()
        self.stop_daemon()
        self.store = store.Store(self.sdir, tmux_live=lambda: {self.NAME: "%1"})
        self.store.reconcile()
        self.serve()
        time.sleep(1.5)
        self.assertEqual(self.store.permissions(), [])
        self.assertEqual(len([m for m in self.fake_in() if m.get("in", {}).get("response", {}).get("request_id") == "fake-2"]), 1)

    def test_interrupting_with_a_card_open_stops_the_turn_and_the_card_goes(self):
        self.up()
        self.say("permint")
        self.assertTrue(wait(lambda: self.state() == "needs_input"), self.diag())
        (p,) = self.store._pending(self.NAME)
        self.assertEqual(self.store.interrupt(self.NAME), (200, "interrupted"))
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())   # the result frame confirmed it
        self.assertEqual(self.store.permissions(), [])
        self.assertIn(p["status"], ("expiring", "expired"))
        self.assertTrue(wait(lambda: p["status"] == "expired"))
        # claude withdrew the request: nothing was answered to it
        self.assertFalse([m for m in self.fake_in() if m.get("in", {}).get("response", {}).get("request_id") == "fake-2"])
        self.say("again")   # usable afterwards
        self.assertTrue(wait(lambda: "Stop" in self.types()), self.diag())

    def test_a_request_claude_withdraws_expires_its_card_and_the_turns_end_still_counts(self):
        self.up()
        self.say("cancel it")
        self.assertTrue(wait(lambda: "PermissionRequest" in self.types()), self.diag())
        self.assertTrue(wait(lambda: not self.store._pending(self.NAME)), self.diag())   # before the result (1.5 s later)
        self.assertEqual(self.state(), "working")   # not "unknown": the turn ends by its result
        self.assertTrue(wait(lambda: self.state() == "idle", 8), self.diag())

    def test_a_question_is_answered_with_the_questions_and_the_answers(self):
        self.up()
        self.say("ask me")
        self.assertTrue(wait(lambda: self.state() == "needs_input"), self.diag())
        (p,) = self.store._pending(self.NAME)
        self.assertEqual(p["kind"], "question")
        self.assertEqual(self.store.decide(p["id"], "answer", answers={"Which color?": "a deep teal, please"})[0], 200)
        r = self.answer_to_claude()
        self.assertEqual(r["behavior"], "allow")
        self.assertEqual(r["updatedInput"]["answers"], {"Which color?": "a deep teal, please"})
        self.assertEqual(r["updatedInput"]["questions"][0]["question"], "Which color?")
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())

    def plan(self):
        self.up()
        self.say("plan it")
        self.assertTrue(wait(lambda: self.state() == "needs_input"), self.diag())
        (p,) = self.store._pending(self.NAME)
        self.assertEqual(p["tool_name"], "ExitPlanMode")
        return p

    def approve(self, choice, mode):
        p = self.plan()
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 400)   # only the plan card approves
        self.assertEqual(self.store.choose_plan(p["id"], choice), (200, "sent to Claude"))
        self.assertEqual(self.store.choose_plan(p["id"], choice)[0], 409)
        r = self.answer_to_claude()
        self.assertEqual(r["behavior"], "allow")
        self.assertEqual(r["updatedInput"], p["_input"])
        self.assertEqual(r["updatedPermissions"], [{"type": "setMode", "mode": mode, "destination": "session"}])
        self.assertTrue(wait(lambda: self.state() == "idle"), self.diag())
        self.assertEqual(p["status"], "delivered")

    def test_approving_a_plan_with_auto_mode_sets_that_mode_in_the_answer(self):
        self.approve("auto", "auto")

    def test_approving_a_plan_to_review_edits_goes_on_in_the_default_mode(self):
        self.approve("manual", "default")

    def test_rejecting_a_plan_denies_with_the_feedback(self):
        p = self.plan()
        self.assertEqual(self.store.decide(p["id"], "deny", message="one step only")[0], 200)
        r = self.answer_to_claude()
        self.assertEqual((r["behavior"], r["interrupt"]), ("deny", False))
        self.assertIn("one step only", r["message"])
        self.assertNotIn("updatedPermissions", r)

    def test_the_runner_ends_with_claude_and_a_dead_runner_is_an_error(self):
        p = self.up()
        self.assertTrue(sdkrun.command(self.NAME, {"op": "control", "request": {"subtype": "get_status"}})["ok"])
        p.terminate()
        p.wait(10)
        self.assertFalse(os.path.exists(core.sdk_sock_path(self.NAME)))
        with self.assertRaises(RuntimeError):
            sdkrun.command(self.NAME, {"op": "interrupt"})

    def test_rename_moves_the_runner_socket(self):
        self.up()
        old, new = core.sdk_sock_path(self.NAME), core.sdk_sock_path("s2")
        with mock.patch.object(tmuxctl, "tmux_managed", lambda: {self.NAME: "%1"}), \
                mock.patch.object(tmuxctl, "tmux", lambda *a, **k: mock.Mock(returncode=1, stdout="")):
            sessions.rename_session(self.NAME, "s2")
        self.assertFalse(os.path.exists(old))
        self.assertEqual(sdkrun.command("s2", {"op": "control", "request": {"subtype": "get_status"}})["ok"], True)


class TestSocketPath(unittest.TestCase):
    def test_a_long_state_dir_falls_back_to_the_runtime_dir(self):
        rt = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": os.path.join(tempfile.mkdtemp(dir=TMP), "x" * 90),
                                          "XDG_RUNTIME_DIR": rt}):
            p = core.sdk_sock_path("abc")
        self.assertEqual(os.path.dirname(p), rt)
        self.assertLess(len(p.encode()), 100)


if __name__ == "__main__":
    unittest.main()
