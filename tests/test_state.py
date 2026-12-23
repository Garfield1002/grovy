"""Split out of the old test_grovy.py: Store state, events, conversations. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestValidation(unittest.TestCase):
    def test_names(self):
        for good in ("a", "api", "my-proj_2", "A" * 32):
            self.assertTrue(core.valid_name(good), good)
        for bad in ("", "-x", "a.b", "a:b", "a b", "../x", "A" * 33, "é", None, 3, "a\n"):
            self.assertFalse(core.valid_name(bad), bad)

    def test_permission_output(self):
        self.assertEqual(hook.permission_output("allow"),
                         {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                                 "decision": {"behavior": "allow"}}})
        d = hook.permission_output("deny")["hookSpecificOutput"]["decision"]
        self.assertEqual(d["behavior"], "deny")
        self.assertTrue(d["message"])

    def test_typed_mode(self):
        self.assertTrue(tmuxctl.typed_mode("hello\nworld"))
        self.assertFalse(tmuxctl.typed_mode("/compact"))
        self.assertFalse(tmuxctl.typed_mode("  !rm -rf"))
        self.assertFalse(tmuxctl.typed_mode("x" * (tmuxctl.TYPE_MAX + 1)))

    def test_norm(self):
        self.assertEqual(core.norm("a\r\nb  \n"), "a\nb")

    def test_hook_settings_file(self):
        hooks = json.load(open(claude.hook_settings("x")))["hooks"]
        self.assertEqual(set(hooks), set(claude.HOOK_EVENTS))
        self.assertGreater(hooks["PermissionRequest"][0]["hooks"][0]["timeout"], core.PERMISSION_TIMEOUT)
        self.assertTrue(hooks["Stop"][0]["hooks"][0]["command"].endswith("'hook' 'x'"))



class TestVersion(unittest.TestCase):
    """core.version(): git is spawned lazily, and a failure is retried on a later call, not remembered as "no tag"."""

    def setUp(self):
        for name, v in (("_version", []), ("_version_failed", [0.0])):
            p = mock.patch.object(core, name, v)
            p.start()
            self.addCleanup(p.stop)

    def test_a_failed_git_call_is_not_cached_but_a_real_answer_is(self):
        ok = mock.Mock(returncode=0, stdout="v1.2\n")
        with mock.patch("subprocess.run", side_effect=[subprocess.TimeoutExpired("git", 10), ok]) as run:
            self.assertIsNone(core.version())
            self.assertIsNone(core.version())   # not again within the minute: a hung git stalls no caller
            self.assertEqual(run.call_count, 1)
            core._version_failed[0] -= core.VERSION_RETRY
            self.assertEqual(core.version(), "v1.2")   # retried
            self.assertEqual(core.version(), "v1.2")   # cached
            self.assertEqual(run.call_count, 2)
        with mock.patch.object(core, "_version", []), mock.patch("subprocess.run", return_value=mock.Mock(returncode=128, stdout="")) as run:
            self.assertIsNone(core.version())   # git said there is no tag: that is an answer
            self.assertIsNone(core.version())
            self.assertEqual(run.call_count, 1)

    def test_core_does_not_import_subprocess_at_load(self):
        out = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import grovylib.core; "
                              "print('subprocess' in sys.modules)" % ROOT], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)


class TestCleanEnv(unittest.TestCase):
    def _run(self, code, **env):
        return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import _base, os; %s"
                               % (os.path.dirname(os.path.abspath(__file__)), code)],
                              capture_output=True, text=True, env={**os.environ, **env})

    def test_bootstrap_drops_the_runners_grovy_and_ccs_variables(self):
        # run from a grovy session, GROVY_TLS=off etc. leaked into the suite and failed every TestHttps test
        out = self._run("print(sorted(k for k in os.environ if k.startswith(('GROVY_', 'CCS_'))))",
                        GROVY_TLS="off", GROVY_SESSION="x", CCS_PORT="1", GROVY_FAST="1")
        self.assertEqual(out.stdout.strip(), "['GROVY_FAST', 'GROVY_STATE_DIR']", out.stderr)

    def test_fast_zero_is_not_fast(self):
        self.assertEqual(self._run("print(_base.FAST)", GROVY_FAST="0").stdout.strip(), "False")
        self.assertEqual(self._run("print(_base.FAST)", GROVY_FAST="1").stdout.strip(), "True")


class TestAttachmentsDir(unittest.TestCase):
    def test_sessions_may_read_attachments(self):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": os.path.join(TMP, "sd1"), "TMPDIR": "/tmp"}):
            d = core.attachments_dir()
            self.assertTrue(d.startswith(f"/tmp/grovy-{os.getuid()}-"))   # a scratch daemon gets its own
            self.assertEqual(claude.session_settings("x")["permissions"]["additionalDirectories"], [d])
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": os.path.join(TMP, "sd2")}):
            self.assertNotEqual(core.attachments_dir(), d)



class TestRenameMigration(unittest.TestCase):
    def test_state_dir_moves_once_and_old_path_keeps_working(self):
        base = tempfile.mkdtemp(dir=TMP)
        old = os.path.join(base, "ccs")
        os.makedirs(old)
        with open(os.path.join(old, "token"), "w") as f:
            f.write("t0k\n")
        env = {"XDG_STATE_HOME": base}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("GROVY_STATE_DIR", None)
            new = core.default_state_dir()
            self.assertEqual(new, os.path.join(base, "grovy"))
            self.assertTrue(os.path.islink(old))
            self.assertEqual(open(os.path.join(old, "token")).read(), "t0k\n")   # old path still resolves
            self.assertEqual(core.default_state_dir(), new)                     # idempotent

    def test_env_falls_back_to_pre_rename_names(self):
        with mock.patch.dict(os.environ, {"CCS_PORT": "1"}):
            os.environ.pop("GROVY_PORT", None)
            self.assertEqual(core.env("PORT"), "1")
            with mock.patch.dict(os.environ, {"GROVY_PORT": "2"}):
                self.assertEqual(core.env("PORT"), "2")



class TestHookAdapter(unittest.TestCase):
    """cmd_hook must never print anything except valid decision JSON, and never fail Claude."""

    def run_hook(self, stdin, name="x", reply=None, exc=None):
        out = io.StringIO()
        def fake(msg, timeout=2.0, wait_reply=True):
            if exc:
                raise exc
            return reply
        with mock.patch.object(client, "sock_request", fake), mock.patch("sys.stdin", io.StringIO(stdin)), \
                redirect_stdout(out), mock.patch("sys.stderr", io.StringIO()):
            rc = hook.cmd_hook(name)
        return rc, out.getvalue()

    def test_malformed_and_unknown(self):
        self.assertEqual(self.run_hook("not json"), (0, ""))
        self.assertEqual(self.run_hook("[1]"), (0, ""))
        self.assertEqual(self.run_hook(json.dumps(ev("Bogus"))), (0, ""))
        self.assertEqual(self.run_hook(json.dumps(ev("Stop")), name="bad name"), (0, ""))

    def test_session_start_adds_widget_guide(self):
        for src in ("startup", "resume", "clear", "compact"):
            rc, out = self.run_hook(json.dumps(ev("SessionStart", source=src)), exc=OSError("daemon down"))
            ctx = json.loads(out)["hookSpecificOutput"]
            self.assertEqual(ctx["hookEventName"], "SessionStart")
            self.assertIn("```widget", ctx["additionalContext"])
            self.assertIn('"type":"chart"', ctx["additionalContext"])
        self.assertEqual(self.run_hook(json.dumps(ev("Stop")))[1], "")
        with mock.patch.dict(os.environ, {"GROVY_WIDGETS": "0"}):
            self.assertEqual(self.run_hook(json.dumps(ev("SessionStart", source="startup")))[1], "")

    def test_session_start_adds_user_instructions(self):
        d = tempfile.mkdtemp(dir=TMP)
        start = json.dumps(ev("SessionStart", source="clear"))
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": d}):
            with open(os.path.join(d, "instructions.md"), "w") as f:
                f.write("\nUse the `todo` widget for task lists.\n")
            ctx = json.loads(self.run_hook(start, exc=OSError("down"))[1])["hookSpecificOutput"]["additionalContext"]
            self.assertIn("```widget", ctx)
            self.assertTrue(ctx.endswith("\n\nUse the `todo` widget for task lists."))   # after grovy's own guide
            with mock.patch.dict(os.environ, {"GROVY_WIDGETS": "0"}):   # widgets off: the user's notes still go
                ctx = json.loads(self.run_hook(start, exc=OSError("down"))[1])["hookSpecificOutput"]["additionalContext"]
                self.assertEqual(ctx, "Use the `todo` widget for task lists.")
                with open(os.path.join(d, "instructions.md"), "w") as f:
                    f.write("x" * (claude.INSTRUCTIONS_MAX + 1))
                self.assertEqual(self.run_hook(start, exc=OSError("down"))[1], "")   # too big: ignored, nothing sent

    def test_subagent_events_stay_out_of_the_session(self):
        """Hooks fired inside a subagent carry agent_id (verified, Claude Code 2.1.325). A background subagent's
        PostToolUse arrived after the parent's Stop and showed an idle session as working: its tool calls now
        only feed the background list (never waited on, never steered) and the rest stays out."""
        sent = []
        def fake(msg, timeout=2.0, wait_reply=True):
            sent.append((msg["event"]["hook_event_name"], wait_reply, msg["event"].get("tool_response")))
            return {"decision": "allow", "steer": "hijack"} if wait_reply else None
        sub = {"agent_id": "ab4c", "agent_type": "general-purpose"}
        with mock.patch.object(client, "sock_request", fake), mock.patch("sys.stderr", io.StringIO()):
            for name in ("PostToolUse", "UserPromptSubmit", "Stop", "PermissionRequest", "Notification",
                         "SubagentStart", "SubagentStop"):
                out = io.StringIO()
                payload = ev(name, **sub, tool_response={"stdout": "x" * 9999, "backgroundTaskId": "b1"})
                with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
                    hook.cmd_hook("x")
                if name == "PostToolUse":
                    self.assertEqual(out.getvalue(), "")                    # a subagent is never steered
            self.assertEqual([x[0] for x in sent], ["PostToolUse", "PermissionRequest", "Notification",
                                                    "SubagentStart", "SubagentStop"])
            self.assertEqual(sent[0], ("PostToolUse", False, {"backgroundTaskId": "b1"}))   # output not shipped
            with mock.patch("sys.stdin", io.StringIO(json.dumps(ev("PostToolUse")))):
                hook.cmd_hook("x")                                        # the main agent's own tool calls
            self.assertEqual(sent[-1][:2], ("PostToolUse", True))           # wait for steering
            with mock.patch.dict(os.environ, {"GROVY_SUBAGENT_HOOKS": "1"}), \
                    mock.patch("sys.stdin", io.StringIO(json.dumps(ev("Stop", **sub)))):
                hook.cmd_hook("x")
        self.assertEqual(sent[-1][0], "Stop")

    def test_auto_mode_hints_in_session_settings(self):
        with open(claude.hook_settings("am")) as f:
            am = json.load(f)["autoMode"]
        self.assertEqual((am["environment"][0], am["allow"][0]), ("$defaults", "$defaults"))   # built-ins kept
        self.assertIn(claude.GROVY_BIN, am["environment"][1])
        self.assertEqual(set(am), {"environment", "allow"})   # never soft_deny/hard_deny: those would replace rules

    def test_daemon_down_permission_falls_back(self):
        rc, out = self.run_hook(json.dumps(ev("PermissionRequest", tool_name="Bash")), exc=OSError("nope"))
        self.assertEqual((rc, out), (0, ""))  # no output => Claude's terminal dialog

    def test_permission_decisions(self):
        for d in ("allow", "deny"):
            rc, out = self.run_hook(json.dumps(ev("PermissionRequest")), reply={"decision": d})
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["decision"]["behavior"], d)
        for reply in ({"decision": None}, {"decision": "yes please"}, None):
            self.assertEqual(self.run_hook(json.dumps(ev("PermissionRequest")), reply=reply), (0, ""))



class TestState(StoreCase):
    def test_transitions(self):
        st = lambda: self.store.sessions["a"]["state"]
        self.assertEqual(st(), "starting")
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.assertEqual(st(), "idle")
        self.assertEqual(self.store.sessions["a"]["claude_session_id"], "S1")
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hi"))
        self.assertEqual(st(), "working")
        self.store.ingest("a", ev("Stop", last_assistant_message="done", background_tasks=[{"id": 1}]))
        self.assertEqual(st(), "idle")
        self.assertEqual(self.store.sessions["a"]["background"], 1)
        self.store.ingest("a", ev("UserPromptSubmit", prompt="again"))
        self.store.ingest("a", ev("StopFailure", error="rate_limit"))
        self.assertEqual(st(), "error")
        self.store.ingest("a", ev("SessionStart", sid="S2", source="clear"))
        self.assertEqual(self.store.sessions["a"]["claude_session_id"], "S2")
        self.store.ingest("a", ev("SessionEnd", reason="other"))
        self.assertEqual(st(), "exited")

    def test_injected_agent_prompt_is_not_shown_as_the_user(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt='<agent-message from="x">\nreport</agent-message>'))
        self.assertEqual(self.store.sessions["a"]["activity"], "subagent report")
        self.store.ingest("a", ev("UserPromptSubmit", prompt="<task-notification>\n<status>done</status>"))
        self.assertEqual(self.store.sessions["a"]["activity"], "task notification")

    def test_another_sessions_message_is_not_shown_as_raw_xml(self):
        """The session list's preview must not be '<cross-session-message from=...' (the page shows a card for it)."""
        self.store.ingest("a", ev("UserPromptSubmit", prompt='<cross-session-message from="uds:/x.sock" from-name="b">\nhi</cross-session-message>'))
        self.assertEqual(self.store.sessions["a"]["state"], "working")
        self.assertEqual(self.store.sessions["a"]["activity"], "message from another session")

    def test_terminal_only_dialog(self):
        self.store.ingest("a", ev("Notification", notification_type="permission_prompt", message="x"))
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")

    def test_duplicate_event_ignored(self):
        e = ev("Stop", last_assistant_message="x")
        self.assertTrue(self.store.ingest("a", e))
        self.assertFalse(self.store.ingest("a", dict(e)))
        self.assertEqual(sum(r["type"] == "Stop" for r in self.store.events["a"]), 1)

    def test_tmux_gone_means_exited(self):
        self.store.ingest("a", ev("SessionStart"))
        del self.live["a"]
        self.store.reconcile()
        self.assertEqual(self.store.sessions["a"]["state"], "exited")

    def test_sessions_isolated_and_sorted(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("b", ev("Notification", notification_type="permission_prompt", sid="T"))
        names = [s["name"] for s in self.store.list_sessions()]
        self.assertEqual(names[0], "b")  # needs attention first
        self.assertEqual(self.store.sessions["a"]["state"], "idle")

    def test_large_fields_clipped(self):
        self.store.ingest("a", ev("Stop", last_assistant_message="x" * 50000))
        self.assertLess(len(self.store.events["a"][-1]["data"]["last_assistant_message"]), 21000)



class TestEventLog(unittest.TestCase):
    def test_recovers_from_truncated_and_corrupt_lines(self):
        d = tempfile.mkdtemp(dir=TMP)
        good = {"id": 5, "ts": 1, "ccs": "a", "claude_session_id": None, "type": "Stop", "data": {}}
        with open(os.path.join(d, "events.jsonl"), "w") as f:
            f.write(json.dumps(good) + "\nnot json\n" + '{"id": 6, "ts": 1, "ccs": "a", "ty')
        with mock.patch.object(sessions, "registry", lambda: {}):
            s = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
            self.assertEqual(len(s.events["a"]), 1)
            s.ingest("a", ev("Stop", last_assistant_message="after"))
            s2 = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.assertEqual([r["id"] for r in s2.events["a"]], [5, 6])

    def test_restart_reconfirms_wrapped_prompts(self):
        d = tempfile.mkdtemp(dir=TMP)
        rec = {"id": 1, "ts": 1, "ccs": "a", "claude_session_id": None, "type": "UserPromptSubmit",
               "data": {"prompt": '<pasted_content id="x">\nhello\n\n\nworld\n</pasted_content id="x">'}}
        with open(os.path.join(d, "events.jsonl"), "w") as f:
            f.write(json.dumps(rec) + "\n")
        core.atomic_write_json(os.path.join(d, "prompts.json"), [
            {"id": "q" * 32, "ccs": "a", "text": "hello\nworld", "status": "unconfirmed", "created": 1, "updated": 1, "error": None}])
        s = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.assertEqual(s.prompts[0]["status"], "submitted")

    def test_restart_mid_permission_and_injection(self):
        d = tempfile.mkdtemp(dir=TMP)
        core.atomic_write_json(os.path.join(d, "state.json"), {"sessions": {"a": {
            "name": "a", "state": "needs_input", "cwd": "/", "claude_session_id": "S", "last_event": 1,
            "activity": "", "last_error": None, "background": 0}}})
        core.atomic_write_json(os.path.join(d, "prompts.json"), [
            {"id": "p" * 32, "ccs": "a", "text": "hi", "status": "injected", "created": 1, "updated": 1, "error": None}])
        s = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.assertEqual(s.sessions["a"]["state"], "needs_input")  # Claude fell back to its terminal dialog
        self.assertEqual(s.prompts[0]["status"], "unconfirmed")  # never re-sent

    def test_force_consent_does_not_survive(self):
        """Regression: a force-queued prompt was typed into a terminal permission dialog after restart."""
        d = tempfile.mkdtemp(dir=TMP)
        pasted = []
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/"}}):
            s = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda n, t, *a, **k: pasted.append(t))
            s.ingest("a", ev("SessionStart"))
            s.ingest("a", ev("UserPromptSubmit", prompt="busy"))           # working, fresh
            s.enqueue("a", "later", force=True)                            # can't type now
            self.assertFalse(s.prompts[-1]["force"])
            s.sessions["a"]["state"] = "unknown"
            s.try_deliver("a")
            s.open_permission("a", ev("PermissionRequest", tool_name="Bash"))
            s2 = store.Store(d, tmux_live=lambda: {"a": "%1"}, paste=lambda n, t, *a, **k: pasted.append(t))
            s2.reconcile()
            time.sleep(0.1)
        self.assertEqual(pasted, [])
        self.assertEqual(s2.sessions["a"]["state"], "needs_input")



class TestEventLogRotation(unittest.TestCase):
    def test_ids_keep_counting_after_rotation(self):
        d = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(d, "events.jsonl"), "w") as f:
            f.write(json.dumps({"id": 41, "ts": 1, "ccs": "a", "claude_session_id": None, "type": "Stop", "data": {}}) + "\n")
        with mock.patch.object(os.path, "getsize", lambda p: 60 * 1024 * 1024), \
                mock.patch.object(sessions, "registry", lambda: {}):
            s = store.Store(d, tmux_live=lambda: {}, paste=lambda *a: None)
        self.assertEqual(s.seq, 41)
        self.assertTrue(os.path.exists(os.path.join(d, "events.jsonl.1")))
        self.assertEqual(len(s.events["a"]), 1)



class TestConversations(StoreCase):
    ID1, ID2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"

    def write(self, home, folder, cid, recs):
        d = os.path.join(home, "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(folder)))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, cid + ".jsonl"), "w") as f:
            for r in recs:
                f.write(json.dumps(r) + "\n")
            f.write("{torn line\n")

    def test_index(self):
        home, folder = tempfile.mkdtemp(dir=TMP), tempfile.mkdtemp(dir=TMP)
        u = lambda c, **k: {"type": "user", "cwd": folder, "message": {"content": c}, **k}
        self.write(home, folder, self.ID1, [
            u("<command-name>/clear</command-name>"), u("hi", isMeta=True),
            u("Fix the build please"), {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
            u([{"type": "tool_result", "content": "x"}]), {"type": "ai-title", "aiTitle": "Build fix"},
            {"type": "custom-title", "customTitle": "My build"}, u("sub", isSidechain=True)])
        self.write(home, folder, self.ID2, [u("<only wrappers>")])                    # no real messages
        self.write(home, folder, "not-a-uuid", [u("x")])
        self.write(home, "/elsewhere-xyz", self.ID2, [u("other folder")])
        # copied from another machine: recorded cwd doesn't exist here -> still this folder's conversation
        id3, id4 = "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444"
        self.write(home, folder, id3, [{"type": "user", "cwd": "/home/jack-nonexistent/dev/x", "message": {"content": "from another box"}}])
        # same directory name but the recorded cwd is a different folder that exists here -> not ours
        self.write(home, folder, id4, [{"type": "user", "cwd": TMP, "message": {"content": "collision"}}])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            got = projects.conversations(folder)
        self.assertEqual(sorted(c["first"] for c in got), ["Fix the build please", "from another box"])
        c = next(c for c in got if c["id"] == self.ID1)
        self.assertEqual((c["id"], c["title"], c["first"], c["last"], c["messages"]),
                         (self.ID1, "My build", "Fix the build please", "Done.", 1))

    def test_project_mtime(self):
        home, folder = tempfile.mkdtemp(dir=TMP), tempfile.mkdtemp(dir=TMP)
        u = lambda c: {"type": "user", "cwd": folder, "message": {"content": c}}
        self.write(home, folder, self.ID1, [u("old")])
        self.write(home, folder, self.ID2, [u("new")])
        d = os.path.join(home, "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(folder)))
        os.utime(os.path.join(d, self.ID1 + ".jsonl"), (1000, 1000))
        os.utime(os.path.join(d, self.ID2 + ".jsonl"), (9000, 9000))       # the newest transcript wins
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            self.assertEqual(projects.project_mtime(folder), 9000)
            bare = tempfile.mkdtemp(dir=TMP)                                # no transcripts: the folder's own mtime
            os.utime(bare, (5000, 5000))
            self.assertEqual(projects.project_mtime(bare), 5000)
            self.assertEqual(projects.project_mtime("/no/such/folder-xyz"), 0)

    def test_resume_rules(self):
        started = []
        live_terminal = {self.ID2}

        class Fake:
            trusted_projects = staticmethod(lambda: ["/ok"])
            conversations = staticmethod(lambda p: [{"id": self.ID1}, {"id": self.ID2}])
            live_conversations = staticmethod(lambda: {i: 1 for i in live_terminal})
            start = staticmethod(lambda n, p, e, kind=None: started.append(e))

        self.store.lifecycle = Fake()
        self.assertEqual(self.store.create("x", "/ok", False, resume="../../etc")[0], 400)
        self.assertEqual(self.store.create("x", "/ok", False, resume=self.ID2)[0], 409)          # open in a terminal
        self.assertEqual(self.store.create("x", "/ok", True, resume=self.ID2, fork=True)[0], 200)
        self.assertEqual(started[-1], ["--permission-mode", "default", "--resume", self.ID2, "--fork-session"])
        self.store.sessions["a"]["claude_session_id"] = self.ID1                                  # open in grovy session "a"
        code, msg = self.store.create("y", "/ok", False, resume=self.ID1)
        self.assertEqual(code, 409)
        self.assertIn("session a", msg)
        self.store.sessions["a"]["claude_session_id"] = None
        self.assertEqual(self.store.create("y", "/ok", False, resume=self.ID1)[0], 200)
        self.assertEqual(started[-1], ["--resume", self.ID1])



class TestForget(StoreCase):
    def test_forget_only_ended_sessions(self):
        regs = {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}}
        import contextlib
        @contextlib.contextmanager
        def locked():
            yield regs
        with mock.patch.object(sessions, "registry_locked", locked):
            self.assertEqual(self.store.forget("a")[0], 409)          # still running
            del self.live["b"]
            self.store.reconcile()
            self.assertEqual(self.store.forget("b"), (200, "removed"))
            self.assertNotIn("b", regs)
            self.assertNotIn("b", self.store.sessions)
            self.assertEqual(self.store.forget("zz")[0], 404)

    def test_forget_with_stop_stops_a_running_session_first(self):
        import contextlib
        regs = {"a": {"cwd": "/a"}}
        @contextlib.contextmanager
        def locked():
            yield regs
        with mock.patch.object(sessions, "registry_locked", locked):
            self.assertEqual(self.store.forget("a")[0], 409)
            self.assertIn("a", self.live)
            with mock.patch.object(sessions, "kill_session", lambda n: self.live.pop(n)):
                self.assertEqual(self.store.forget("a", stop=True), (200, "removed"))
            self.assertNotIn("a", regs)

    def test_forget_with_stop_leaves_an_issue_session_running(self):
        self.store.issues["a"] = {}
        with mock.patch.object(sessions, "kill_session", side_effect=AssertionError("stopped")):
            self.assertEqual(self.store.forget("a", stop=True)[0], 409)

    def test_forgotten_history_is_not_inherited_by_the_next_session_of_that_name(self):
        import contextlib
        regs = {"b": {"cwd": "/b"}}
        @contextlib.contextmanager
        def locked():
            yield regs
        with mock.patch.object(sessions, "registry_locked", locked):
            self.store._record("b", "UserPromptSubmit", {"prompt": "old"})
            del self.live["b"]
            self.store.reconcile()
            self.store.forget("b")
            self.assertEqual(list(self.store.events.get("b", ())), [])
            self.assertEqual(self.store.history("b", before=10**9), [])
            self.store._record("b", "UserPromptSubmit", {"prompt": "new"})
            self.assertEqual([r["data"]["prompt"] for r in self.store.history("b", before=10**9)], ["new"])

    def test_unreadable_registry_forgets_nothing(self):
        regs = {"b": {"cwd": "/b"}}
        ok = [True]
        with mock.patch.object(sessions, "registry", lambda: regs), \
                mock.patch.object(sessions, "registry_readable", lambda: ok[0]):
            self.store._record("b", "UserPromptSubmit", {"prompt": "old"})
            del self.live["b"]
            self.store.reconcile()
            regs.clear(); ok[0] = False   # sessions.json corrupt: registry() answers {}
            self.store.reconcile()
            self.assertIn("b", self.store.sessions)
            self.assertIn("old", [r["data"].get("prompt") for r in self.store.history("b", before=10**9)])

    def test_dropped_from_the_registry_by_the_cli_also_starts_blank(self):
        regs = {"b": {"cwd": "/b"}}   # `grovy forget` only deletes the registry entry; reconcile notices
        with mock.patch.object(sessions, "registry", lambda: regs):
            self.store._record("b", "UserPromptSubmit", {"prompt": "old"})
            del self.live["b"]
            self.store.reconcile()
            regs.clear()
            self.store.reconcile()
            self.assertNotIn("b", self.store.sessions)
            self.assertEqual(self.store.history("b", before=10**9), [])
            self.assertEqual(list(self.store.events.get("b", ())), [])

    def prompts(self, name, store=None):
        return [r["data"]["prompt"] for r in (store or self.store).history(name, before=10**9)
                if r["type"] == "UserPromptSubmit"]

    @staticmethod
    def mem(store, name):   # the prompts a (re)loaded Store holds in memory
        return [r["data"]["prompt"] for r in store.events.get(name, ()) if r["type"] == "UserPromptSubmit"]

    def locked(self, regs):
        import contextlib
        @contextlib.contextmanager
        def locked():
            yield regs
        return mock.patch.object(sessions, "registry_locked", locked)

    def test_forgetting_a_renamed_session_also_clears_the_name_it_had(self):
        regs = {"b": {"cwd": "/b", "aliases": ["was"]}}
        with mock.patch.object(sessions, "registry", lambda: regs), self.locked(regs):
            self.store.reconcile()   # learns the alias
            self.store._record("was", "UserPromptSubmit", {"prompt": "before the rename"})
            self.assertEqual(self.prompts("b"), ["before the rename"])
            del self.live["b"]
            self.store.reconcile()
            self.assertEqual(self.store.forget("b"), (200, "removed"))
            regs["was"] = {"cwd": "/w"}   # a new session takes the old name
            self.store.reconcile()
            self.assertEqual(self.prompts("was"), [])
            self.assertEqual(self.prompts("b"), [])
            again = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
            self.assertEqual(self.mem(again, "was"), [])

    def test_a_session_renamed_to_a_forgotten_name_keeps_its_own_history(self):
        regs = {"b": {"cwd": "/b"}, "a": {"cwd": "/a"}}
        with mock.patch.object(sessions, "registry", lambda: regs), self.locked(regs):
            self.store._record("b", "UserPromptSubmit", {"prompt": "the forgotten one's"})
            self.store._record("a", "UserPromptSubmit", {"prompt": "mine"})
            del self.live["b"]
            self.store.reconcile()
            self.assertEqual(self.store.forget("b"), (200, "removed"))
            regs["b"] = {**regs.pop("a"), "aliases": ["a"]}   # a is renamed to the name that was just freed
            self.store.reconcile()
            self.assertEqual(self.prompts("b"), ["mine"])
            again = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
            self.assertEqual(self.mem(again, "b"), ["mine"])

    def test_restart_drops_what_a_forgot_record_covers(self):
        d = tempfile.mkdtemp(dir=TMP)
        recs = [{"id": 1, "ts": 1, "session": "b", "claude_session_id": None, "type": "UserPromptSubmit", "data": {"prompt": "old"}},
                {"id": 2, "ts": 1, "session": "b", "claude_session_id": None, "type": "Forgot", "data": {"names": ["b"]}},
                {"id": 3, "ts": 1, "session": "b", "claude_session_id": None, "type": "UserPromptSubmit", "data": {"prompt": "new"}}]
        with open(os.path.join(d, "events.jsonl"), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in recs))
        with mock.patch.object(sessions, "registry", lambda: {}):
            s = store.Store(d, tmux_live=lambda: {}, paste=lambda *a, **k: None)
        self.assertEqual([r["id"] for r in s.events["b"]], [3])
        self.assertEqual(s.seq, 3)

    def test_a_session_renamed_while_the_daemon_was_down_keeps_its_history(self):
        """`grovy rename` with no daemon only edits the registry and tmux: the old name's state is then dropped by
        reconcile, which must not tombstone it (its records are the renamed session's)."""
        regs = {"b": {"cwd": "/b", "aliases": ["was"]}}
        with mock.patch.object(sessions, "registry", lambda: regs):
            self.store.reconcile()
            self.store._record("was", "UserPromptSubmit", {"prompt": "kept"})
            self.store.sessions["was"] = {"name": "was", "state": "exited", "cwd": "/b", "claude_session_id": None,
                                          "last_event": 1, "activity": "", "last_error": None, "background": 0, "injecting": None}
            self.store.reconcile()
            self.assertNotIn("was", self.store.sessions)
            self.assertEqual(self.prompts("b"), ["kept"])



class TestStatusLine(StoreCase):
    SAMPLE = {"model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"}, "effort": {"level": "medium"},
              "fast_mode": False, "context_window": {"remaining_percentage": 66.4, "used_percentage": 30}}

    def test_absolute_context_size(self):
        cw = {"remaining_percentage": 40, "context_window_size": 400000,
              "current_usage": {"input_tokens": 3000, "cache_creation_input_tokens": 40000, "cache_read_input_tokens": 200000}}
        self.store.status("a", {**self.SAMPLE, "context_window": cw})
        m = self.store.sessions["a"]["meta"]
        self.assertEqual((m["tokens"], m["max"]), (243000, 400000))

    def test_token_count_alone_does_not_save_or_notify(self):
        sent = []
        self.store.publish = lambda name=None: sent.append(name)
        def cw(t):
            return {"remaining_percentage": 40, "context_window_size": 400000, "current_usage": {"input_tokens": t}}
        self.store.status("a", {**self.SAMPLE, "context_window": cw(1000)})
        self.store.status("a", {**self.SAMPLE, "context_window": cw(2000)})   # same percent: only tokens moved
        self.assertEqual(sent, ["a"])
        self.assertEqual(self.store.sessions["a"]["meta"]["tokens"], 2000)    # still fresh in memory
        self.store.status("a", {**self.SAMPLE, "context_window": {**cw(2000), "remaining_percentage": 39}})
        self.assertEqual(sent, ["a", "a"])

    def test_absolute_context_size_needs_both_numbers_and_never_raises(self):
        def meta(cw):
            self.store.status("a", {**self.SAMPLE, "context_window": cw})
            return self.store.sessions["a"]["meta"]
        usage = {"input_tokens": 5}
        for cw in ({"current_usage": usage}, {"context_window_size": 400000}, {"context_window_size": 0, "current_usage": usage},
                   {"context_window_size": -1, "current_usage": usage}, {"context_window_size": "400000", "current_usage": usage},
                   {"context_window_size": 400000, "current_usage": {"input_tokens": -5}}):
            m = meta({"remaining_percentage": 40, **cw})
            self.assertEqual((m["tokens"], m["max"]), (None, None), cw)
        huge = {"input_tokens": 1e308, "cache_read_input_tokens": 1e308}   # finite each, inf together: int() would raise
        m = meta({"remaining_percentage": 40, "context_window_size": 400000, "current_usage": huge})
        self.assertEqual((m["tokens"], m["max"], m["context"]), (None, None, 60))
        m = meta({"remaining_percentage": 40, "context_window_size": 400000.0, "current_usage": {"input_tokens": 7.9}})
        self.assertEqual((m["tokens"], m["max"]), (7, 400000))

    def test_meta_and_change_only_notifications(self):
        sent = []
        self.store.publish = lambda name=None: sent.append(name)
        self.store.status("a", self.SAMPLE)
        self.assertEqual(self.store.sessions["a"]["meta"],
                         {"limits": None, "model": "Opus 5.5", "effort": "medium", "fast": False, "context": 34,
                          "tokens": None, "max": None})
        self.store.status("a", self.SAMPLE)                      # unchanged: no browser update
        self.assertEqual(sent, ["a"])
        self.store.status("a", {**self.SAMPLE, "context_window": {"used_percentage": 12.9}})
        self.assertEqual(self.store.sessions["a"]["meta"]["context"], 12)
        self.store.status("a", {**self.SAMPLE, "context_window": {"current_usage": None}, "model": "junk"})
        self.assertEqual(self.store.sessions["a"]["meta"]["context"], None)
        self.assertEqual(self.store.sessions["a"]["meta"]["model"], None)
        self.store.status("a", {**self.SAMPLE, "rate_limits": {"five_hour": {"used_percentage": 41.5, "resets_at": 1780000000},
                                                               "seven_day": {"used_percentage": "x"}}})
        self.assertEqual(self.store.sessions["a"]["meta"]["limits"], {"5h": {"used": 41, "resets": 1780000000}})
        nan, inf = float("nan"), float("inf")                    # json.loads accepts these; int() of them raises
        self.store.status("a", {**self.SAMPLE, "context_window": {"used_percentage": nan},
                                "rate_limits": {"five_hour": {"used_percentage": 7, "resets_at": inf},
                                                "seven_day": {"used_percentage": inf}}})
        self.assertEqual(self.store.sessions["a"]["meta"]["limits"], {"5h": {"used": 7, "resets": None}})
        self.assertEqual(self.store.sessions["a"]["meta"]["context"], None)
        self.store.status("zz", self.SAMPLE)                     # unknown session: ignored

    def test_command_forwards_and_prints_users_statusline(self):
        home = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(home, "settings.json"), "w") as f:
            json.dump({"statusLine": {"type": "command", "command": "cat >/dev/null; echo my-own-status-line", "padding": 2}}, f)
        msgs, out = [], io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}), \
                mock.patch.object(client, "sock_request", lambda m, **k: msgs.append(m)), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({**self.SAMPLE, "transcript_path": "/secret",
                                                                "rate_limits": {"five_hour": {"used_percentage": 3}}}))), \
                redirect_stdout(out):
            hook.cmd_statusline("a")
            settings = json.load(open(claude.hook_settings("sl")))
        self.assertEqual(out.getvalue(), "my-own-status-line\n")
        self.assertEqual(msgs[0]["type"], "statusline")
        self.assertNotIn("transcript_path", msgs[0]["data"])     # only the fields grovy uses are forwarded
        self.assertEqual(msgs[0]["data"]["rate_limits"], {"five_hour": {"used_percentage": 3}})
        self.assertEqual(settings["statusLine"]["padding"], 2)
        self.assertTrue(settings["statusLine"]["command"].endswith("'statusline' 'sl'"))

    def test_no_recursion_into_our_own_statusline(self):
        home = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(home, "settings.json"), "w") as f:
            json.dump({"statusLine": {"type": "command", "command": "python3 grovy.py statusline x"}}, f)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            self.assertIsNone(claude.user_statusline())



class TestOutdated(StoreCase):
    def test_update_offered_only_when_the_settings_changed(self):
        fp = claude.session_fingerprint("a")
        reg = {"a": {"cwd": "/a", "config": fp}, "b": {"cwd": "/b", "config": "old"}}
        with mock.patch.object(sessions, "registry", lambda: reg):
            self.store.reconcile()
            self.assertEqual((self.store.summary("a")["outdated"], self.store.summary("b")["outdated"]), (False, True))
            del reg["a"]["config"]   # started before grovy recorded it
            self.store.reconcile()
            self.assertTrue(self.store.summary("a")["outdated"])
            reg["a"]["config"] = fp
            with mock.patch.object(claude, "SESSION_ENV_VERSION", 99):   # e.g. a new variable in the environment
                self.store.reconcile()
            self.assertTrue(self.store.summary("a")["outdated"])
            del self.live["b"]       # ended: Resume, not Update
            self.store.reconcile()
            self.assertFalse(self.store.summary("b")["outdated"])

    def test_an_sdk_session_is_outdated_from_a_code_change_until_its_update(self):
        with mock.patch.object(claude, "runner_code", lambda: "v1"):
            reg = {"a": {"cwd": "/a", "kind": "sdk", "config": claude.session_fingerprint("a", "sdk")}}
        with mock.patch.object(sessions, "registry", lambda: reg):
            for code, want in (("v1", False), ("v2", True)):
                with mock.patch.object(claude, "runner_code", lambda: code):
                    self.store.reconcile()
                    self.assertEqual(self.store.summary("a")["outdated"], want)
            with mock.patch.object(claude, "runner_code", lambda: "v2"):
                reg["a"]["config"] = claude.session_fingerprint("a", "sdk")   # what the restart records
                self.store.reconcile()
            self.assertFalse(self.store.summary("a")["outdated"])


if __name__ == "__main__":
    unittest.main()
