"""Split out of the old test_grovy.py: pages, live widgets, steps, tasks and OOM. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestPages(StoreCase):
    def test_publish_versions_list_delete(self):
        code, p = self.store.publish_page("a", "report", "Bench", "<h1>v1</h1>")
        self.assertEqual((code, p["version"]), (200, 1))
        code, p2 = self.store.publish_page("a", "report", None, "<h1>v2</h1>")
        self.assertEqual((p2["id"], p2["version"], p2["title"]), (p["id"], 2, "report"))   # same page, new version
        self.assertEqual(self.store.page_html(p["id"])[1], b"<h1>v2</h1>")
        self.assertEqual(oct(os.stat(os.path.join(self.store.pages_dir, p["id"] + ".html")).st_mode & 0o777), "0o600")
        self.assertEqual([e["type"] for e in self.store.events["a"]][-2:], ["Page", "Page"])
        self.assertEqual(self.store.detail("a")["pages"], {p["id"]: {"version": 2, "title": "report", "share": None}})
        self.assertEqual(self.store.publish_page("b", "report", "", "x")[1]["version"], 1)   # per session
        self.assertEqual(len(self.store.list_pages("a")), 1)
        self.assertEqual(self.store.delete_page(p["id"], "b")[0], 404)                       # not b's page
        self.assertEqual(self.store.delete_page(p["id"])[0], 200)
        self.assertIsNone(self.store.page_html(p["id"]))
        self.assertEqual(store.Store(self.dir, tmux_live=lambda: {}, paste=None).list_pages("a"), [])   # persisted

    def test_publish_validation(self):
        self.assertEqual(self.store.publish_page("zz", "r", "", "x")[0], 404)
        for bad in ("../x", "", ".hidden", "a/b", "x" * 65, None):
            self.assertEqual(self.store.publish_page("a", bad, "", "x")[0], 400, bad)
        with mock.patch.object(pages, "PAGE_MAX", 10):
            self.assertEqual(self.store.publish_page("a", "big", "", "x" * 11)[0], 413)

    def test_pages_follow_rename_and_go_with_forget(self):
        _, p = self.store.publish_page("a", "r", "", "x")
        with mock.patch.object(self.store.lifecycle, "rename", lambda o, n: None):
            self.assertEqual(self.store.rename("a", "c")[0], 200)
        self.assertEqual(self.store.list_pages("c")[0]["id"], p["id"])
        self.assertEqual(self.store.publish_page("a", "r", "", "y")[1]["id"], p["id"])   # old name routes to c
        import contextlib
        @contextlib.contextmanager
        def locked():
            yield {"c": {}}
        del self.live["a"]
        with mock.patch.object(sessions, "registry_locked", locked), mock.patch.object(self.store, "tmux_live", lambda: {}):
            self.assertEqual(self.store.forget("c")[0], 200)
        self.assertIsNone(self.store.page_html(p["id"]))

    def test_bridge_goes_after_doctype(self):
        out = pages.with_bridge(b"\n<!DOCTYPE html><html>x")
        self.assertTrue(out.startswith(b"\n<!DOCTYPE html>" + pages.PAGE_BRIDGE))
        self.assertTrue(pages.with_bridge(b"<p>hi").startswith(pages.PAGE_BRIDGE))



class TestRename(StoreCase):
    def test_rename_moves_state_and_routes_old_name(self):
        regs = {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}}
        renamed = []

        class Fake:
            trusted_projects = staticmethod(lambda: ["/x"])
            start = staticmethod(lambda *a: None)

            @staticmethod
            def rename(old, new):
                renamed.append((old, new))
                regs[new] = dict(regs.pop(old), aliases=[old])
        self.store.lifecycle = Fake()
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="busy"))
        self.store.enqueue("a", "queued for a")
        self.assertEqual(self.store.rename("a", "b")[0], 409)            # taken
        self.assertEqual(self.store.rename("a", "bad name")[0], 400)
        self.assertEqual(self.store.rename("a", "jean")[0], 200)
        self.assertEqual(renamed, [("a", "jean")])
        self.assertNotIn("a", self.store.sessions)
        self.assertEqual(self.store.sessions["jean"]["state"], "working")
        self.assertEqual(self.store.prompts[-1]["session"], "jean")
        self.assertTrue(any(e["type"] == "UserPromptSubmit" for e in self.store.events["jean"]))
        # the running Claude still reports "a": it must land on "jean"
        self.store.ingest("a", ev("Stop", last_assistant_message="done"))
        self.assertNotIn("a", self.store.sessions)
        # ...which made "jean" idle, so the prompt queued before the rename is typed into "jean"
        self.wait_pasted(1)
        self.assertEqual(self.pasted, [("jean", "queued for a")])
        # history from disk follows the rename too
        self.assertTrue(self.store.history("jean", q="busy"))
        # the old name can't be reused while it is an alias
        with mock.patch.object(sessions, "registry", lambda: regs):
            self.assertEqual(self.store.create("a", "/x", False)[0], 409)

    def test_hook_adapter_updates_the_renamed_entry(self):
        regs = {"jean": {"cwd": "/a", "aliases": ["a"], "claude_session_id": "OLD"}}
        import contextlib
        @contextlib.contextmanager
        def locked():
            yield regs
        out = io.StringIO()
        with mock.patch.object(sessions, "registry_locked", locked), mock.patch.object(client, "sock_request", lambda *a, **k: None), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(ev("SessionStart", sid="NEW")))), redirect_stdout(out):
            hook.cmd_hook("a")
        self.assertEqual(regs["jean"]["claude_session_id"], "NEW")



class TestOomGuard(StoreCase):
    """systemd-oomd killed whole tmux panes (Claude included) when another job ran the machine out of memory."""

    def setUp(self):
        super().setUp()
        f = self.f = type("F", (), {})()
        f.pids_now, f.cgroup, f.journal, f.moved = {}, {}, set(), []
        f.pids = lambda: dict(f.pids_now)
        f.scope = lambda pid: f.cgroup.get(pid)
        def protect(name, pid):
            f.moved.append((name, pid))
            f.cgroup[pid] = f"grovy-{name}-{pid}.scope"
            return f.cgroup[pid]
        f.protect = protect
        f.killed = lambda scopes: bool(set(scopes) & f.journal)
        self.notes = []
        self.store.notifier = type("N", (), {"send": lambda _, n, k, t: self.notes.append((n, k, t))})()
        self.store.oom = f

    def test_sessions_are_moved_once_into_an_avoid_scope(self):
        self.f.pids_now = {"a": 100, "b": 200}
        self.f.cgroup = {100: "tmux-spawn-x.scope", 200: "grovy-b-200.scope"}   # b: already shielded (restart)
        self.store.reconcile()
        self.store.reconcile()
        self.assertEqual(self.f.moved, [("a", 100)])
        self.assertEqual(self.store.sessions["a"]["scopes"], ["tmux-spawn-x.scope", "grovy-a-100.scope"])
        self.f.pids_now["a"] = 101    # resumed: a new Claude
        self.f.cgroup[101] = "tmux-spawn-y.scope"
        self.store.reconcile()
        self.assertEqual(self.f.moved[-1], ("a", 101))

    def test_oom_kill_is_reported(self):
        self.f.pids_now = {"a": 100, "b": 200}
        self.f.cgroup = {100: "tmux-spawn-x.scope", 200: "tmux-spawn-z.scope"}
        self.store.reconcile()
        self.f.journal = {"grovy-a-100.scope"}
        del self.live["a"], self.live["b"]
        self.f.pids_now = {}
        self.store.reconcile()
        types = lambda n: [e["type"] for e in self.store.events[n]]
        self.assertEqual(types("a")[-2:], ["Exited", "Killed"])
        self.assertNotIn("Killed", types("b"))              # b just ended
        self.assertEqual(self.store.sessions["a"]["activity"], "killed by the out-of-memory killer")
        self.assertEqual([(n, k) for n, k, _ in self.notes], [("a", "error")])
        self.store.reconcile()
        self.assertEqual(types("a").count("Killed"), 1)

    def test_failures_are_quiet(self):
        self.f.pids = lambda: (_ for _ in ()).throw(RuntimeError("tmux down"))
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.reconcile()                           # no exception
        self.f.pids = lambda: {"a": 100}
        self.f.cgroup = {100: "tmux-spawn-x.scope"}
        self.f.protect = lambda n, p: None                   # no systemd user manager
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.reconcile()
        self.assertEqual(self.store.sessions["a"]["scopes"], ["tmux-spawn-x.scope"])   # still checked at exit



class TestOomHelpers(unittest.TestCase):
    def test_proc_scope_and_journal_match(self):
        self.assertTrue(oom.proc_scope(os.getpid()) is None or oom.proc_scope(os.getpid()).endswith(".scope"))
        self.assertIsNone(oom.proc_scope(10**9))
        for line in ("tmux-spawn-9.scope: systemd-oomd killed 14 process(es) in this unit.",
                     "x.scope: Failed with result 'oom-kill'."):
            self.assertTrue(oom.OOM_LOG_RE.search(line))
        self.assertFalse(oom.OOM_LOG_RE.search("x.scope: Consumed 2min CPU time, 6.1M memory peak."))
        with mock.patch.object(subprocess, "run", side_effect=OSError("no journalctl")):
            self.assertFalse(oom.oom_killed(["x.scope"]))
            self.assertIsNone(oom.oom_protect("a", 1))



class TestBackgroundTasks(StoreCase):
    """The list of background work follows Claude Code's own (payloads as captured from 2.1.325)."""
    SUB = {"agent_id": "a51", "agent_type": "general-purpose"}
    SHELL = {"id": "bre", "type": "shell", "status": "running", "description": "Sleep for 70 seconds", "command": "sleep 70"}
    AGENT = {"id": "a51", "type": "subagent", "status": "running", "description": "sleeper", "agent_type": "general-purpose"}

    def tasks(self):
        return {t["id"]: t for t in self.store.summary("a")["tasks"]}

    def test_subagent_listed_until_it_has_reported(self):
        st = lambda: self.store.sessions["a"]["state"]
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.store.ingest("a", ev("PostToolUse", tool_name="Bash", tool_input={"command": "sleep 70",
                          "description": "Sleep for 70 seconds", "run_in_background": True},
                          tool_response={"stdout": "", "backgroundTaskId": "bre"}))
        self.store.ingest("a", ev("PostToolUse", tool_name="Agent", tool_input={"description": "sleeper",
                          "prompt": "p", "subagent_type": "general-purpose", "run_in_background": True},
                          tool_response={"isAsync": True, "status": "async_launched", "agentId": "a51",
                                         "description": "sleeper"}))
        self.store.ingest("a", ev("SubagentStart", **self.SUB))
        self.assertEqual(set(self.tasks()), {"bre", "a51"})                    # listed as soon as launched
        self.assertEqual(self.tasks()["a51"]["description"], "sleeper")
        self.store.ingest("a", ev("Stop", last_assistant_message="started", background_tasks=[self.SHELL, self.AGENT]))
        self.assertEqual(st(), "idle")                                         # Claude takes input: truthful
        self.assertEqual(self.store.events["a"][-1]["data"]["background_names"], ["Sleep for 70 seconds", "sleeper"])
        # the subagent works on: its tool calls show what it does, without making the session "working"
        self.store.ingest("a", ev("PostToolUse", **self.SUB, tool_name="Bash", tool_input={"command": "sleep 45",
                          "run_in_background": True, "description": "Wait"}, tool_response={"backgroundTaskId": "b5k"}))
        self.assertEqual(st(), "idle")
        self.assertEqual(self.tasks()["a51"]["last"], {"tool": "Bash", "arg": "sleep 45"})
        self.assertEqual(self.tasks()["a51"]["tools"], 1)
        self.assertIn("b5k", self.tasks())                                     # its own background shell
        n = len(self.store.events["a"])
        # it pauses on that shell: SubagentStop fires, but Claude Code still lists it as running
        self.store.ingest("a", ev("SubagentStop", **self.SUB, background_tasks=[self.SHELL, self.AGENT,
                          {"id": "b5k", "type": "shell", "status": "running", "description": "Wait"}]))
        self.assertIn("a51", self.tasks())                                     # not "done": it is still working
        self.assertEqual(len(self.store.events["a"]), n)                       # nothing in the conversation
        # its report: done
        self.store.ingest("a", ev("UserPromptSubmit", prompt='<agent-message from="a51">\n[Subagent hand-back] done'))
        self.assertNotIn("a51", self.tasks())
        # the shell's notification: done too
        self.store.ingest("a", ev("UserPromptSubmit", prompt="<task-notification>\n<task-id>bre</task-id>\n<status>completed"))
        self.assertNotIn("bre", self.tasks())
        self.store.ingest("a", ev("Stop", last_assistant_message="ok", background_tasks=[]))
        self.assertEqual(self.tasks(), {})
        self.assertEqual(self.store.summary("a")["background"], 0)
        # a late tool call of a finished subagent neither revives it nor touches the state
        self.store.ingest("a", ev("PostToolUse", **self.SUB, tool_name="Read", tool_input={"file_path": "/x"}))
        self.assertEqual((self.tasks(), st()), ({}, "idle"))

    def test_parallel_foreground_subagents_stay_listed_until_each_stops(self):
        # SubagentStop's background_tasks lists background work only: one reviewer finishing must not wipe the others
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="/code-review"))
        for i in ("r1", "r2", "r3"):
            self.store.ingest("a", ev("SubagentStart", agent_id=i, agent_type="general-purpose"))
        self.store.ingest("a", ev("SubagentStop", agent_id="r1", agent_type="general-purpose", background_tasks=[]))
        self.assertEqual(set(self.tasks()), {"r2", "r3"})
        self.assertEqual(self.store.summary("a")["background"], 2)
        self.store.ingest("a", ev("PostToolUse", agent_id="r2", agent_type="general-purpose", tool_name="Read",
                                  tool_input={"file_path": "/x"}))               # still counted after r1's stop
        self.assertEqual(self.tasks()["r2"]["tools"], 1)
        self.store.ingest("a", ev("SubagentStop", agent_id="r2", agent_type="general-purpose", background_tasks=[]))
        self.store.ingest("a", ev("Stop", last_assistant_message="ok", background_tasks=[]))
        self.assertEqual(self.tasks(), {})                                       # the turn's Stop clears the rest

    def test_an_interrupt_ends_the_foreground_subagents_but_not_background_work(self):
        # an interrupt sends no SubagentStop and no Stop: only the result frame (turn_ended) says the turn is over
        self.store.sessions["a"]["kind"] = "sdk"
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="/code-review"))
        self.store.ingest("a", ev("PostToolUse", tool_name="Agent", tool_input={"description": "sleeper", "prompt": "p",
                          "subagent_type": "general-purpose", "run_in_background": True},
                          tool_response={"isAsync": True, "status": "async_launched", "agentId": "bgx", "description": "sleeper"}))
        self.store.ingest("a", ev("PostToolUse", tool_name="Bash", tool_input={"command": "sleep 70", "run_in_background": True},
                          tool_response={"stdout": "", "backgroundTaskId": "bre"}))
        for i in ("r1", "r2", "r3"):
            self.store.ingest("a", ev("SubagentStart", agent_id=i, agent_type="general-purpose"))
        self.store.ingest("a", ev("SubagentStop", agent_id="r1", agent_type="general-purpose", background_tasks=[
            {"id": "bgx", "type": "subagent", "status": "running"}, {"id": "bre", "type": "shell", "status": "running"}]))
        self.assertEqual(set(self.tasks()), {"bgx", "bre", "r2", "r3"})
        self.store.turn_ended("a", {"reason": "interrupted"})
        self.assertEqual(set(self.tasks()), {"bgx", "bre"})
        self.assertEqual(self.store.summary("a")["background"], 2)

    def test_first_seen_time_kept_and_list_cleared_on_exit(self):
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.store.ingest("a", ev("Stop", background_tasks=[self.SHELL]))
        since = self.tasks()["bre"]["since"]
        self.store.ingest("a", ev("UserPromptSubmit", prompt="more"))
        self.store.ingest("a", ev("Stop", last_assistant_message="x", background_tasks=[self.SHELL, "junk"]))
        self.assertEqual(self.tasks()["bre"]["since"], since)                  # how long it has run, not since when re-listed
        self.assertEqual(self.store.summary("a")["background"], 2)             # malformed entries still count
        self.store.ingest("a", ev("SubagentStart", agent_id="zz", agent_type=""))   # unnamed internal agent
        self.assertNotIn("zz", self.tasks())
        self.store.ingest("a", ev("SessionEnd", reason="other"))
        self.assertEqual(self.tasks(), {})
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.assertEqual(self.tasks(), {})



class TestTurnTools(StoreCase):
    def test_stop_lists_the_turns_tools(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("PostToolUse", tool_name="Bash", tool_input={"command": "ls"}))   # before any turn
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.store.ingest("a", ev("PostToolUse", tool_name="Bash", tool_input={"command": "git  status\n-s"}))
        self.store.ingest("a", ev("PostToolUse", tool_name="Read", tool_input={"file_path": "/x/y.py", "limit": 5}))
        self.store.ingest("a", ev("PostToolUse", tool_name="TodoWrite", tool_input={"todos": []}))
        self.store.ingest("a", ev("Stop", last_assistant_message="done"))
        d = self.store.events["a"][-1]["data"]
        self.assertEqual(d["tools"], [{"tool": "Bash", "arg": "git status -s"}, {"tool": "Read", "arg": "/x/y.py"},
                                      {"tool": "TodoWrite", "arg": ""}])
        self.assertEqual(d["tool_count"], 3)
        self.assertGreaterEqual(d["worked"], 0)
        self.store.ingest("a", ev("Stop", last_assistant_message="again"))   # no new turn: nothing to report
        self.assertNotIn("worked", self.store.events["a"][-1]["data"])

    def test_long_turns_are_capped(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        for i in range(store.TURN_TOOLS + 5):
            self.store.ingest("a", ev("PostToolUse", tool_name="Bash", tool_input={"command": f"echo {i} " + "x" * 300}))
        self.store.ingest("a", ev("Stop", last_assistant_message="done"))
        d = self.store.events["a"][-1]["data"]
        self.assertEqual((len(d["tools"]), d["tool_count"]), (store.TURN_TOOLS, store.TURN_TOOLS + 5))
        self.assertEqual(len(d["tools"][0]["arg"]), 118)



class TestSteps(StoreCase):
    """A turn's steps, read from Claude's transcript (grovylib/steps.py)."""
    def setUp(self):
        super().setUp()
        self.tx = os.path.join(self.dir, "conv.jsonl")
        self.write({"type": "assistant", "message": {"content": [{"type": "text", "text": "from an earlier turn"}]}})

    def write(self, *recs, path=None, raw=b""):
        with open(path or self.tx, "ab") as f:
            for r in recs:
                f.write(json.dumps(r).encode() + b"\n")
            f.write(raw)

    def text(self, s, **kw):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": s}]}, **kw}

    def tool(self, name, inp):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}

    def hook(self, name, **kw):
        self.store.ingest("a", ev(name, transcript_path=kw.pop("path", self.tx), **kw))

    def steps(self):
        return [e["data"] for e in self.store.events["a"] if e["type"] == "Step"]

    def test_text_and_tools_in_order_from_where_the_turn_began(self):
        self.hook("SessionStart")
        self.hook("UserPromptSubmit", prompt="go")
        self.write({"type": "user", "message": {"content": "go"}},
                   {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}},
                   self.text("Let me look."), self.tool("Bash", {"command": "ls  -l"}),
                   {"type": "user", "message": {"content": [{"type": "tool_result", "content": "secret output"}]}},
                   self.text("inside a subagent", isSidechain=True),
                   {"type": "api-request-blob", "message": {"content": [{"type": "text", "text": "dup"}]}})
        self.assertEqual(self.store.tail_steps(), None)
        self.write(self.text("Done."), raw=b'{"type": "assistant", "message": {"content": [{"type": "te')  # half written
        self.hook("Stop", last_assistant_message="Done.")
        self.assertEqual(self.steps(), [{"kind": "text", "text": "Let me look."}, {"kind": "tool", "tool": "Bash", "arg": "ls -l"},
                                        {"kind": "text", "text": "Done."}])
        types = [e["type"] for e in self.store.events["a"]]
        self.assertEqual(types[-1], "Stop")          # the steps come before the answer
        self.assertNotIn("tx", self.store.summary("a"))
        self.write(self.text("after the turn"))
        self.store.tail_steps()
        self.assertEqual(len(self.steps()), 3)       # nothing is read between turns

    def test_tool_call_reads_at_once_and_readers_never_duplicate(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(self.text("one"))
        self.hook("PostToolUse", tool_name="Bash", tool_input={"command": "x"})
        self.assertEqual(self.steps(), [{"kind": "text", "text": "one"}])
        self.write(self.text("two"))
        ts = [threading.Thread(target=self.store.read_steps, args=("a",)) for _ in range(8)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual([s["text"] for s in self.steps()], ["one", "two"])

    def test_text_typed_mid_turn_keeps_the_turn_going(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(self.text("one"))
        self.hook("UserPromptSubmit", prompt="also this")   # queued by Claude Code while it works
        self.write(self.text("two"))
        self.store.tail_steps()
        self.assertEqual([s["text"] for s in self.steps()], ["one", "two"])

    def test_text_is_clipped(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(self.text("x" * 5000))
        self.store.read_steps("a")
        self.assertTrue(self.steps()[0]["text"].startswith("x" * steps.STEP_TEXT) and "truncated" in self.steps()[0]["text"])

    def test_long_turn_shows_the_latest_steps_and_counts_the_older(self):
        n = steps.TURN_STEPS
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[self.tool("Read", {"file_path": f"/f{i}"}) for i in range(n + 50)])
        self.store.read_steps("a")
        got = self.steps()
        self.assertEqual(len(got), n)                                   # a bound, but the newest end of the turn
        self.assertEqual(got[-1]["arg"], f"/f{n + 49}")
        self.assertEqual(got[0]["arg"], "/f50")
        self.assertEqual(self.store.summary("a")["steps_more"], 50)     # said while the turn runs, not only at its Stop
        self.write(self.tool("Read", {"file_path": "/last"}))
        self.store.read_steps("a")
        self.assertEqual(self.steps()[-1]["arg"], "/last")              # the 101st+ step is not dropped
        self.assertEqual(self.store.summary("a")["steps_more"], 51)
        self.hook("Stop", last_assistant_message="ok")
        self.assertEqual(self.store.events["a"][-1]["data"]["steps_more"], 51)
        self.assertEqual(self.store.summary("a")["steps_more"], 0)

    def test_older_steps_stay_in_the_log_but_not_in_the_views(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[self.tool("Read", {"file_path": f"/f{i}"}) for i in range(steps.TURN_STEPS + 5)])
        self.hook("Stop", last_assistant_message="ok")
        with open(self.store.log_path) as f:
            logged = [r for r in map(json.loads, f) if r["type"] == "Step"]
        self.assertEqual(len(logged), steps.TURN_STEPS + 5)             # the log is append-only
        last = self.store.events["a"][-1]["id"]
        hist = self.store.history("a", before=last + 1)
        self.assertEqual(len([e for e in hist if e["type"] == "Step"]), steps.TURN_STEPS)
        again = type(self.store)(self.dir)                              # a restart reads the log back
        self.assertEqual(len([e for e in again.events["a"] if e["type"] == "Step"]), steps.TURN_STEPS)

    def test_a_very_long_turn_does_not_push_the_conversation_out_of_memory(self):
        prompts = lambda s: [e["data"]["prompt"] for e in s.events["a"] if e["type"] == "UserPromptSubmit"]
        for i in range(30):
            self.hook("UserPromptSubmit", prompt=f"p{i}")
            self.hook("Stop", last_assistant_message=f"a{i}")
        self.hook("UserPromptSubmit", prompt="big")
        self.write(*[self.tool("Read", {"file_path": f"/f{i}"}) for i in range(store.HISTORY + 300)])
        self.store.read_steps("a")                                      # one read of more steps than `events` holds
        self.assertEqual(len(prompts(self.store)), 31)
        self.assertEqual(len(self.steps()), steps.TURN_STEPS)
        self.hook("Stop", last_assistant_message="ok")
        again = type(self.store)(self.dir)                              # a restart reads the log back: the same
        self.assertEqual(len(prompts(again)), 31)
        self.assertEqual(len([e for e in again.events["a"] if e["type"] == "Step"]), steps.TURN_STEPS)

    def test_restart_mid_long_turn_and_old_state_without_new_fields(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[self.tool("Read", {"file_path": f"/f{i}"}) for i in range(steps.TURN_STEPS + 3)])
        self.store.read_steps("a")
        tx = self.store.sessions["a"]["tx"]
        self.assertEqual((tx["n"], tx["more"]), (steps.TURN_STEPS + 3, 3))
        del tx["open"]                                                  # a state.json from before `open` existed
        self.write(self.tool("Read", {"file_path": "/next"}))
        self.store.read_steps("a")
        self.assertEqual(self.store.summary("a")["steps_more"], 4)
        self.assertEqual(self.store.summary("a")["running"], [])
        self.write(self.tool("Read", {"file_path": "/again"}))
        self.store.read_steps("a")
        self.assertEqual(self.store.summary("a")["steps_more"], 5)

    def test_running_call_is_one_written_and_not_answered(self):
        def use(i, name, inp, at="2026-12-16T10:00:00Z"):
            return {"type": "assistant", "timestamp": at,
                    "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
        def result(*ids):
            return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": "x"} for i in ids]}}
        self.hook("UserPromptSubmit", prompt="go")
        with mock.patch.object(steps.core, "now", return_value=1797415200.0 + 400):   # 2026-12-16T10:00:00Z + 400 s
            self.write(use("t1", "Read", {"file_path": "/a"}), result("t1"),
                       use("t2", "Bash", {"command": "sleep 900\necho done", "description": "wait"}))
            self.store.read_steps("a")
            run = self.store.summary("a")["running"]
            self.assertEqual([(r["id"], r["tool"]) for r in run], [("t2", "Bash")])
            self.assertNotIn("full", run[0])                            # the session list stays small
            self.assertEqual(run[0]["since"], 1797415200.0)             # when it was written, not when we read it
            full = self.store.detail("a", warm=False)["session"]["running"][0]
            self.assertEqual((full["full"], full["cut"]), ("sleep 900\necho done", 0))
            with open(self.store.state_path) as f:                      # a command can hold a secret: never on disk
                self.assertNotIn("\"full\"", f.read())
            self.write(use("t3", "Read", {"file_path": "/b"}))            # parallel calls: both are running
            self.store.read_steps("a")
            self.assertEqual([r["id"] for r in self.store.summary("a")["running"]], ["t2", "t3"])
            self.write(result("t2"))
            self.store.read_steps("a")
            self.assertEqual([r["id"] for r in self.store.summary("a")["running"]], ["t3"])
            self.write({"type": "user", "message": {"content": "[Request interrupted by user]"}})   # nothing is running after it
            self.store.read_steps("a")
            self.assertEqual(self.store.summary("a")["running"], [])
            self.write(use("t4", "Bash", {"command": "x"}), self.text("sub", isSidechain=True),
                       {**use("t5", "Bash", {"command": "y"}), "isSidechain": True})   # a subagent's calls are not the main turn's
            self.store.read_steps("a")
            self.assertEqual([r["id"] for r in self.store.summary("a")["running"]], ["t4"])
        self.hook("Stop", last_assistant_message="ok")
        self.assertEqual(self.store.summary("a")["running"], [])

    def test_running_call_input_is_bounded_and_says_so(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "x" * (steps.TOOL_FULL + 10)}}]}})
        self.store.read_steps("a")
        full = self.store.detail("a", warm=False)["session"]["running"][0]
        self.assertEqual((len(full["full"]), full["cut"]), (steps.TOOL_FULL, steps.TOOL_FULL + 10))
        self.assertEqual(len(self.steps()[0]["arg"]), 118)               # the Step event itself is unchanged

    def test_running_input_follows_a_rename_and_goes_with_the_turn(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep 9"}}]}})
        self.store.read_steps("a")
        with mock.patch.object(self.store.lifecycle, "rename", lambda o, n: None):
            self.assertEqual(self.store.rename("a", "c")[0], 200)
        self.assertEqual(self.store.detail("c", warm=False)["session"]["running"][0]["full"], "sleep 9")   # still tappable
        self.assertNotIn("a", self.store._full)                         # nothing is left under the old name
        self.store.ingest("c", ev("Stop", transcript_path=self.tx, last_assistant_message="ok"))
        self.assertEqual(self.store._full, {})                          # a command can hold a secret: not kept past its turn

    def test_running_calls_are_capped(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {}}]}}
                     for i in range(steps.MAX_OPEN + 5)])
        self.store.read_steps("a")
        self.assertEqual(len(self.store.summary("a")["running"]), steps.MAX_OPEN)

    def test_injected_text_and_an_unreadable_result_do_not_end_running_calls(self):
        def use(i):
            return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": "sleep 9"}}]}}
        self.hook("UserPromptSubmit", prompt="go")
        self.write(use("t1"), use("t2"),
                   {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "Base directory for this skill: /x"}]}},
                   {"type": "user", "message": {"content": [{"type": "tool_result", "content": "no id"}]}})
        self.store.read_steps("a")
        self.assertEqual([r["id"] for r in self.store.summary("a")["running"]], ["t1", "t2"])
        self.write({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}})
        self.store.read_steps("a")
        self.assertEqual([r["id"] for r in self.store.summary("a")["running"]], ["t2"])

    def test_window_goes_on_through_an_automatic_compaction_but_not_a_new_conversation(self):
        def evs(source):
            step = lambda i: {"id": i, "type": "Step", "data": {}}
            return [step(i) for i in range(1, 121)] + [{"id": 121, "type": "SessionStart", "data": {"source": source}}] \
                + [step(i) for i in range(122, 182)]
        count = lambda es: len([e for e in steps.window(es) if e["type"] == "Step"])
        self.assertEqual(count(evs("compact")), steps.TURN_STEPS)       # the same turn: read_steps keeps counting it (`more`)
        self.assertEqual(count(evs("clear")), steps.TURN_STEPS + 60)    # a new conversation: the turn before it ended

    def test_a_turn_stopped_from_the_phone_does_not_merge_with_the_next_one(self):
        # ■ sends Esc, which emits no Stop: the next prompt's turn counts from 0 (`tx`), so the window must not pool the two
        # either, or a restart (or "Load earlier") would drop the first turn's older steps with no "earlier steps" note
        self.hook("UserPromptSubmit", prompt="one")
        self.write(*[self.tool("Read", {"file_path": f"/a{i}"}) for i in range(60)])
        self.store.read_steps("a")
        self.store.key = lambda n, k: None
        self.assertEqual(self.store.interrupt("a")[0], 200)
        self.hook("UserPromptSubmit", prompt="two")
        self.write(*[self.tool("Read", {"file_path": f"/b{i}"}) for i in range(60)])
        self.store.read_steps("a")
        self.assertEqual(len(self.steps()), 120)
        again = type(self.store)(self.dir)                              # a restart reads the log back: the same
        self.assertEqual(len([e for e in again.events["a"] if e["type"] == "Step"]), 120)
        self.assertEqual(self.store.summary("a")["steps_more"], 0)

    def test_load_earlier_in_a_long_turn_leaves_out_what_the_latest_steps_already_cover(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[self.tool("Read", {"file_path": f"/a{i}"}) for i in range(80)])
        self.store.read_steps("a")
        self.hook("UserPromptSubmit", prompt="also this")               # typed mid-turn: the turn goes on
        cut = self.store.events["a"][-1]["id"]
        self.write(*[self.tool("Read", {"file_path": f"/b{i}"}) for i in range(70)])
        self.hook("Stop", last_assistant_message="ok")
        kept = [e["data"]["arg"] for e in self.store.events["a"] if e["type"] == "Step"]
        self.assertEqual(len(kept), steps.TURN_STEPS)                   # the turn's latest 100: /a50 on
        earlier = [e["data"]["arg"] for e in self.store.history("a", before=cut) if e["type"] == "Step"]
        self.assertEqual(earlier, [f"/a{i}" for i in range(50, 80)])    # 30 more before the cut, not all 80: 150 - 100 are hidden

    def test_too_long_line_is_skipped_whole(self):
        self.hook("UserPromptSubmit", prompt="go")
        with mock.patch.object(steps, "READ_MAX", 200):
            self.write(self.text("y" * 500), self.text("after"))
            for _ in range(10):
                self.store.read_steps("a")
        self.assertEqual(self.steps(), [{"kind": "text", "text": "after"}])

    def test_other_file_mid_turn_starts_at_its_end(self):
        self.hook("UserPromptSubmit", prompt="go")
        other = os.path.join(self.dir, "other.jsonl")
        self.write(self.text("old conversation copied by a resume"), path=other)
        self.hook("Notification", path=other, message="x", notification_type="other")
        self.write(self.text("new"), path=other)
        self.write(self.text("the old file is no longer followed"))
        self.store.tail_steps()
        self.assertEqual(self.steps(), [{"kind": "text", "text": "new"}])

    def test_missing_or_bad_transcript_shows_nothing(self):
        self.hook("UserPromptSubmit", prompt="go", path="relative.jsonl")
        self.store.tail_steps()
        self.hook("UserPromptSubmit", prompt="go", path=os.path.join(self.dir, "not-yet.jsonl"))
        self.write(path=os.path.join(self.dir, "not-yet.jsonl"),
                   raw=b"not json\n[1]\n" + json.dumps(self.text("first")).encode() + b"\n")
        self.store.tail_steps()
        self.assertEqual(self.steps(), [{"kind": "text", "text": "first"}])   # a new file is read from its start

    def test_restart_mid_turn_resumes_where_it_was(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(self.text("one"))
        self.store.tail_steps()
        self.write(self.text("two"))
        st2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=lambda *a, **k: None)
        st2.tail_steps()
        self.assertEqual([e["data"]["text"] for e in st2.events["a"] if e["type"] == "Step"], ["one", "two"])

    def test_detail_limit_does_not_count_steps(self):
        self.hook("UserPromptSubmit", prompt="go")
        self.write(*[self.text(str(i)) for i in range(50)])
        self.hook("Stop", last_assistant_message="ok")
        evs = self.store.detail("a", limit=2)["events"]
        self.assertEqual([e["type"] for e in evs][0], "UserPromptSubmit")
        self.assertEqual(len(evs), 52)



class TestLive(StoreCase):
    """Widgets that scripts in a session show and update in place (`import grovy`, `grovy progress`, ...)."""

    def lives(self, name="a"):
        return [e for e in self.store.events.get(name, ()) if e["type"] == "Live"]

    def test_update_in_place(self):
        spec = {"type": "progress", "items": [{"label": "x", "value": 1, "max": 3}]}
        code, r = self.store.live_update("a", "job", spec)
        self.assertEqual((code, r["rev"]), (200, 1))
        spec2 = {"type": "progress", "items": [{"label": "x", "value": 3, "max": 3}]}
        code, r2 = self.store.live_update("a", "job", spec2, "done", "all good")
        self.assertEqual((code, r2["id"], r2["rev"]), (200, r["id"], 2))
        [e] = self.lives()
        self.assertEqual((e["data"]["spec"], e["data"]["status"], e["data"]["message"]), (spec2, "done", "all good"))
        self.assertEqual(self.store.live_update("a", "other", spec)[0], 200)
        self.assertEqual(len(self.lives()), 2)
        self.assertEqual(self.store.live_update("b", "job", spec)[1]["rev"], 1)   # keys are per session

    def test_validation(self):
        ok = {"type": "note", "text": "hi"}
        self.assertEqual(self.store.live_update("zz", "k", ok)[0], 404)
        for key in ("", "-x", "a b", "a/b", "k" * 65, None, 3):
            self.assertEqual(self.store.live_update("a", key, ok)[0], 400, key)
        for spec in (None, [], "x", {"text": "no type"}, {"type": 3}):
            self.assertEqual(self.store.live_update("a", "k", spec)[0], 400, spec)
        self.assertEqual(self.store.live_update("a", "k", ok, "exploded")[0], 400)
        with mock.patch.object(live, "LIVE_MAX", 100):
            self.assertEqual(self.store.live_update("a", "k", {"type": "note", "text": "x" * 200})[0], 413)
        self.assertEqual(self.lives(), [])

    def test_new_cards_are_rate_limited_but_updates_are_not(self):
        with mock.patch.object(live, "LIVE_NEW_PER_MIN", 3):
            for i in range(3):
                self.assertEqual(self.store.live_update("a", f"k{i}", {"type": "note"})[0], 200)
            self.assertEqual(self.store.live_update("a", "k3", {"type": "note"})[0], 429)
            self.assertEqual(self.store.live_update("a", "k0", {"type": "note", "text": "again"})[0], 200)
            self.assertEqual(self.store.live_update("b", "k3", {"type": "note"})[0], 200)     # per session
        self.assertEqual(len(self.lives()), 3)

    def test_persisted_once_with_last_state(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        for v in range(5):    # running updates within LIVE_LOG_EVERY aren't each written
            self.store.live_update("a", "job", {"type": "progress", "items": [{"label": "", "value": v}]})
        with open(self.store.log_path) as f:
            self.assertEqual(sum('"Live"' in l for l in f), 1)
        self.store.flush_live()   # the reconcile loop's flush writes the latest state
        s2 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=None)
        [e] = [e for e in s2.events["a"] if e["type"] == "Live"]
        self.assertEqual((e["data"]["rev"], e["data"]["spec"]["items"][0]["value"]), (5, 4))
        self.store.live_update("a", "job", {"type": "note", "text": "end"}, "failed", "boom")   # final: written now
        s3 = store.Store(self.dir, tmux_live=lambda: dict(self.live), paste=None)
        lives = [e for e in s3.events["a"] if e["type"] == "Live"]
        self.assertEqual([(e["data"]["status"], e["data"]["rev"]) for e in lives], [("failed", 6)])
        self.assertEqual([e["type"] for e in s3.events["a"]], ["UserPromptSubmit", "Live"])   # position kept
        # history (Load earlier) shows each card once, in its last state
        hist = [e for e in s3.history("a", before=10**9) if e["type"] == "Live"]
        self.assertEqual([e["data"]["status"] for e in hist], ["failed"])
        # and after a restart the same key still updates the same card
        s3.reconcile()
        self.assertEqual(s3.live_update("a", "job", {"type": "note"})[1]["id"], lives[0]["id"])

    def test_card_scrolled_out_of_memory_comes_back_as_new(self):
        _, r = self.store.live_update("a", "job", {"type": "note"})
        with self.store.lock:
            for _ in range(store.HISTORY):
                self.store._record("a", "Notification", {})
        _, r2 = self.store.live_update("a", "job", {"type": "note", "text": "later"})
        self.assertNotEqual(r2["id"], r["id"])
        self.assertEqual(r2["rev"], 1)

    def test_browser_refreshes_are_throttled_and_the_last_one_comes(self):
        published = []
        self.store.publish = lambda name=None: published.append(time.monotonic())
        with mock.patch.object(live, "LIVE_PUBLISH_EVERY", 0.2):
            for v in range(20):
                self.store.live_update("a", "job", {"type": "note", "text": str(v)})
            self.assertEqual(len(published), 1)
            time.sleep(0.35)
        self.assertEqual(len(published), 2)   # the trailing refresh shows the last update

    def test_follows_rename_and_goes_with_forget(self):
        _, r = self.store.live_update("a", "job", {"type": "note"})
        with self.store.lock:   # what rename does to the live index
            self.store.sessions["c"] = self.store.sessions.pop("a")
            self.store.events["c"] = self.store.events.pop("a")
            self.store.live["c"] = self.store.live.pop("a")
        self.assertEqual(self.store.live_update("c", "job", {"type": "note"})[1]["id"], r["id"])



class TestLiveClient(unittest.TestCase):
    """The library scripts use. It must never fail or block the script, and its last state must arrive."""

    def setUp(self):
        self.sent = []
        self.fail = None
        def fake(msg, timeout=2.0, wait_reply=True):
            if self.fail:
                raise self.fail
            self.sent.append(msg)
            return {"ok": {}}
        self.patches = [mock.patch.object(client, "sock_request", fake),
                        mock.patch.dict(os.environ, {"GROVY_SESSION": "a"}),
                        mock.patch.object(scriptlib, "LIVE_EVERY", 0.1),
                        mock.patch.dict(scriptlib._live, {"off_until": 0.0, "open": {}, "crash": None, "warned": set()})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def last(self, key=None):
        return [m for m in self.sent if key is None or m["key"] == key][-1]

    def test_does_nothing_outside_grovy(self):
        with mock.patch.dict(os.environ, {"GROVY_SESSION": "", "CCS_SESSION": ""}):
            self.assertEqual(list(grovy.track(range(3), "t")), [0, 1, 2])
            grovy.note("x")
            p = grovy.progress("t", 3)
            p.set(2)
            p.done()
            print("x", file=grovy.log("l"))
        self.assertEqual(self.sent, [])

    def test_track(self):
        self.assertEqual(list(grovy.track(["a", "b", "c"], "Converting")), ["a", "b", "c"])
        m = self.last()
        self.assertEqual((m["type"], m["session"], m["status"]), ("live", "a", "done"))
        self.assertEqual(m["spec"]["items"], [{"label": "", "value": 3, "max": 3}])
        self.assertEqual(m["spec"]["title"], "Converting")
        self.assertEqual(self.sent[0]["spec"]["items"][0]["value"], 0)   # shown at once
        self.assertEqual(len({m["key"] for m in self.sent}), 1)

    def test_unknown_total_and_early_exit(self):
        for x in grovy.track(iter(range(10)), "gen"):
            if x == 4:
                break
        import gc
        gc.collect()
        m = self.last()
        self.assertEqual((m["status"], m["spec"]["items"][0]["value"]), ("stopped", 4))
        self.assertTrue(m["spec"]["items"][0]["indeterminate"])

    def test_updates_are_throttled_but_the_last_one_arrives(self):
        p = grovy.progress("t", total=1000)
        for i in range(1000):
            p.set(i + 1, note=f"item {i}")
        self.assertLess(len(self.sent), 10)
        time.sleep(0.4)   # no more calls: the background thread sends the last state
        m = self.last()
        self.assertEqual((m["status"], m["spec"]["items"][0]["value"], m["spec"]["items"][0]["note"]),
                         ("running", 1000, "item 999"))
        p.done()
        self.assertEqual(self.last()["status"], "done")
        n = len(self.sent)
        p.set(5)   # after done: ignored
        time.sleep(0.3)
        self.assertEqual(len(self.sent), n)

    def test_exception_marks_failed(self):
        with self.assertRaises(ZeroDivisionError):
            with grovy.progress("t", 3) as p:
                p.advance()
                1 / 0
        m = self.last()
        self.assertEqual(m["status"], "failed")
        self.assertIn("ZeroDivisionError", m["message"])

    def test_left_open_at_exit(self):
        p = grovy.progress("t", 3)
        q = grovy.progress("u", 2)
        q.set(2)
        scriptlib._live_exit()
        self.assertEqual(self.last(p.key)["status"], "stopped")
        self.assertEqual(self.last(q.key)["status"], "done")   # complete: just never closed
        r = grovy.show({"type": "stats", "items": []})
        scriptlib._live["crash"] = "KeyError: 'x'"
        scriptlib._live_exit()
        self.assertEqual((self.last(r.key)["status"], self.last(r.key)["message"]),
                         ("failed", "the script crashed: KeyError: 'x'"))

    def test_log_lines(self):
        lg = grovy.log("build", lines=3)
        lg.write("one\ntw")
        lg.write("o\r\n\x1b[31mred\x1b[0m\nprogress 10%\rprogress 90%\npart")
        print("x", "y", file=lg)
        lg.done()
        self.assertEqual(self.last()["spec"], {"type": "log", "title": "build", "lines": ["red", "progress 90%", "partx y"]})

    def test_note_and_show(self):
        grovy.note("**hi**", tone="ok")
        self.assertEqual((self.last()["spec"]["text"], self.last()["status"]), ("**hi**", "done"))
        w = grovy.show({"type": "stats", "items": [{"label": "a", "value": 1}]}, key="mystats")
        w.update({"type": "stats", "items": [{"label": "a", "value": 2}]})
        w.done()
        self.assertEqual((self.last()["key"], self.last()["spec"]["items"][0]["value"]), ("mystats", 2))

    def test_daemon_down_costs_one_try(self):
        self.fail = OSError("down")
        calls = []
        orig = client.sock_request
        def counting(*a, **k):
            calls.append(1)
            return orig(*a, **k)
        with mock.patch.object(client, "sock_request", counting):
            p = grovy.progress("t", 100)
            for i in range(100):
                p.set(i)
                time.sleep(0.002)
            p.done()
            grovy.note("x")
        self.assertEqual(len(calls), 1)

    def test_errors_are_reported_once(self):
        with mock.patch.object(client, "sock_request", lambda *a, **k: {"error": "too many"}), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            grovy.note("a")
            grovy.note("b")
        self.assertEqual(err.getvalue().count("too many"), 1)

    def test_guide_spells_out_the_path_for_old_sessions(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": claude.session_pythonpath()}):
            self.assertIn("(on PYTHONPATH;", claude.widget_guide())
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/elsewhere"}):
            self.assertIn(f"sys.path.insert(0, {core.HERE!r})", claude.widget_guide())
            self.assertEqual(claude.session_pythonpath(), "/elsewhere" + os.pathsep + core.HERE)



class TestLiveEndToEnd(unittest.TestCase):
    """The real socket path: the CLI in a subprocess talking to a real SockServer."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        self.reg.start()
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.store.reconcile()
        self.env = dict(os.environ, GROVY_STATE_DIR=self.sdir, GROVY_SESSION="a")
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.sock = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.sock.store = self.store
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()

    def tearDown(self):
        self.sock.shutdown()
        self.sock.server_close()
        self.reg.stop()

    def run_cli(self, *args, stdin=""):
        return subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), *args], input=stdin, env=self.env,
                              capture_output=True, text=True, timeout=20)

    def lives(self):
        return [e["data"] for e in self.store.events.get("a", ()) if e["type"] == "Live"]

    def test_tail_passes_output_through(self):
        text = "".join(f"line {i}\n" for i in range(100))
        r = self.run_cli("tail", "--title", "make", "--lines", "5", stdin=text)
        self.assertEqual((r.returncode, r.stdout), (0, text))
        [d] = self.lives()
        self.assertEqual((d["status"], d["spec"]["title"], d["spec"]["lines"]),
                         ("done", "make", [f"line {i}" for i in range(95, 100)]))

    def test_progress_note_show(self):
        self.assertEqual(self.run_cli("progress", "job", "3", "--max", "10", "--title", "T").returncode, 0)
        self.assertEqual(self.run_cli("progress", "job", "10", "--max", "10", "--done").returncode, 0)
        self.assertEqual(self.run_cli("note", "hello", "world", "--tone", "ok").returncode, 0)
        self.assertEqual(self.run_cli("show", "-", stdin='{"type":"stats","items":[]}').returncode, 0)
        r = self.run_cli("show", "{nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not valid JSON", r.stderr)
        job, note, stats = self.lives()
        self.assertEqual((job["status"], job["rev"], job["spec"]["items"][0]["value"]), ("done", 2, 10))
        self.assertEqual((note["spec"]["text"], note["status"]), ("hello world", "done"))
        self.assertEqual(stats["status"], "done")
        r2 = subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), "progress", "j", "1"],
                            env=dict(self.env, GROVY_SESSION="zz"), capture_output=True, text=True, timeout=20)
        self.assertEqual(r2.returncode, 0)   # a widget problem never fails the caller
        self.assertIn("unknown session", r2.stderr)

    def test_library_in_a_script(self):
        script = ("import grovy\nfor i in grovy.track(range(50), 'Steps'):\n    pass\n"
                  "p = grovy.progress('Left open', total=5)\np.set(2)\n")
        r = subprocess.run([sys.executable, "-c", script], env=dict(self.env, PYTHONPATH=ROOT),
                           capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        steps, left = self.lives()
        self.assertEqual((steps["status"], steps["spec"]["items"][0]["value"]), ("done", 50))
        self.assertEqual((left["status"], left["spec"]["items"][0]["value"]), ("stopped", 2))

    def test_x_share_through_the_socket(self):
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.plugins = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
        d = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(d, "out.log"), "w") as f:
            f.write("done\n")
        g = os.path.join(ROOT, "grovy.py")
        r = subprocess.run([sys.executable, g, "x", "share", "out.log"], cwd=d, env=self.env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"type": "file"', r.stdout)      # the widget block Claude puts in its reply
        self.assertRegex(r.stdout, r"/xfile/[0-9a-f]{32}")
        # a missing file is a real error: stderr, non-zero exit, no widget
        r2 = subprocess.run([sys.executable, g, "x", "share", "nope.txt"], cwd=d, env=self.env,
                            capture_output=True, text=True, timeout=20)
        self.assertEqual((r2.returncode, r2.stdout), (1, ""))
        self.assertIn("can't read nope.txt", r2.stderr)
        # an unknown plugin command
        r3 = subprocess.run([sys.executable, g, "x", "nope", "arg"], env=self.env,
                            capture_output=True, text=True, timeout=20)
        self.assertEqual(r3.returncode, 1)
        self.assertIn("no plugin command", r3.stderr)


if __name__ == "__main__":
    unittest.main()
