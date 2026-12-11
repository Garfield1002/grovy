"""Split out of the old test_grovy.py: permissions, questions and the security review. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestPermissions(StoreCase):
    def open_and_wait(self, payload):
        """Simulate the socket handler: returns (perm, thread, result holder)."""
        a, b = socket.socketpair()
        p = self.store.open_permission("a", payload)
        res = {}
        def run():
            res["reply"] = self.store.wait_permission(p, b)
            self.store.complete_permission(p, delivered=True)
        t = threading.Thread(target=run)
        t.start()
        return p, t, res, a

    def test_decision_once(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash",
                                                tool_input={"command": "ls"}))
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")
        self.assertEqual(self.store.decide(p["id"], "maybe")[0], 400)
        self.assertEqual(self.store.decide("0" * 32, "allow")[0], 404)
        self.assertEqual(self.store.decide(p["id"], "deny")[0], 200)
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 409)
        t.join(5)
        self.assertEqual(res["reply"], {"decision": "deny"})
        self.assertEqual(p["status"], "delivered")
        self.assertEqual(self.store.sessions["a"]["state"], "working")
        peer.close()

    def test_deny_with_feedback(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="ExitPlanMode",
                                                tool_input={"plan": "# P"}))
        self.assertEqual(self.store.decide(p["id"], "deny", message="x" * 5000)[0], 200)
        t.join(5)
        self.assertEqual(res["reply"]["decision"], "deny")
        self.assertTrue(res["reply"]["message"].startswith("The user rejected this from their phone: xxx"))
        self.assertLessEqual(len(res["reply"]["message"]), 60 + perms.MESSAGE_MAX)
        peer.close()

    DIALOG = ("  Claude has written up a plan and is ready to execute. Would you like to proceed?\n\n"
              "  ❯ 1. Yes, and use auto mode\n    2. Yes, manually approve edits\n    3. Tell Claude what to change\n")

    def plan(self):
        keys = []
        self.dropped = False   # True: Claude Code ignores the key (its dialog drops keys just after it opens)

        def key(n, k):
            keys.append((n, k))
            if not self.dropped:
                self.screen = "❯ \n"   # the dialog goes away
        self.store.key = key
        self.store.screen = lambda n: self.screen
        self.screen = self.DIALOG
        patch = mock.patch.object(perms, "PLAN_SETTLE", 0.3)
        patch.start()
        self.addCleanup(patch.stop)
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="ExitPlanMode",
                                                tool_input={"plan": "# P"}))
        self.addCleanup(peer.close)
        return p, t, res, keys

    def test_choose_plan_presses_the_option_number_it_finds(self):
        bash = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        p, t, res, keys = self.plan()   # (a Bash request opened after the plan would close it as stale: see below)
        self.assertEqual(self.store.choose_plan(p["id"], "yolo")[0], 400)
        for odd in (["auto"], {"auto": 1}, None, 1):                             # JSON of any shape: 400, never a TypeError
            self.assertEqual(self.store.choose_plan(p["id"], odd)[0], 400, odd)
        self.assertEqual(self.store.choose_plan(bash["id"], "auto")[0], 400)     # only a plan
        self.assertEqual(self.store.choose_plan("0" * 32, "auto")[0], 404)
        self.assertEqual(keys, [])
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 200)
        self.assertEqual(keys, [("a", "2")])
        t.join(5)                                                                 # the hook ends: no opinion
        self.assertEqual(res["reply"], {"decision": None})
        self.assertEqual(p["status"], "expired")
        self.assertEqual(self.store.choose_plan(p["id"], "auto")[0], 409)         # closed: no second key press
        self.assertEqual(keys, [("a", "2")])

    def test_choose_plan_follows_the_screen_not_a_fixed_number(self):
        p, t, res, keys = self.plan()
        self.screen = self.DIALOG.replace("1. Yes, and use auto mode", "1. Yes, clear context and auto-accept edits"
                                          ).replace("2. Yes, manually", "2. Yes, auto-accept edits\n    3. Yes, manually")
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 200)
        self.assertEqual(keys, [("a", "3")])                                      # not "2": that would auto-accept

    def test_choose_plan_presses_nothing_unless_the_dialog_is_there(self):
        p, t, res, keys = self.plan()
        for screen in ("❯ \n", self.DIALOG.replace("Would you like to proceed?", ""),   # answered in the terminal / other
                       self.DIALOG.replace("2. Yes, manually approve edits", "2. Yes, whatever")):
            self.screen = screen
            self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 409)
        self.screen = self.DIALOG.replace("3. Tell Claude what to change", "3. Yes, manually approve edits")   # two matches
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 409)
        self.store.screen = lambda n: 1 / 0                                      # the pane can't be read
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 409)
        self.assertEqual(keys, [])
        self.assertEqual(p["status"], "pending")                                  # still answerable (e.g. reject)

    def test_choose_plan_reads_again_right_before_pressing(self):
        """The dialog can be answered in the terminal after the first read (the request stays pending: no hook ends):
        the press must follow a second read, or the digit lands in whatever is on screen by then."""
        p, t, res, keys = self.plan()
        screens = [self.DIALOG, "❯ \n"]
        self.store.screen = lambda n: screens.pop(0)
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 409)
        self.assertEqual(keys, [])
        self.assertEqual(p["status"], "pending")

    def test_a_dropped_key_leaves_the_plan_pending_and_the_session_alone(self):
        """Claude Code's dialogs drop keys for a moment after they open: if the dialog is still there after the press,
        nothing is claimed (no 'working', the card stays) and the tap can be repeated."""
        p, t, res, keys = self.plan()
        self.dropped = True
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 409)
        self.assertEqual(keys, [("a", "2")])
        self.assertEqual(p["status"], "pending")
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")
        self.dropped = False
        self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 200)       # the second tap takes
        self.assertEqual(keys, [("a", "2"), ("a", "2")])
        t.join(5)
        self.assertEqual(self.store.sessions["a"]["state"], "working")

    def test_one_read_without_the_dialog_is_not_an_approval(self):
        """A single capture without the dialog can be a redraw: the request closes only after two in a row."""
        p, t, res, keys = self.plan()
        reads = []
        self.store.key = lambda n, k: keys.append((n, k))
        # after the key: dialog, gone, dialog again (a redraw), then gone for good
        script = iter([self.DIALOG, self.DIALOG, "❯ \n", self.DIALOG] + ["❯ \n"] * 20)
        self.store.screen = lambda n: (reads.append(1), next(script))[1]
        with mock.patch.object(perms, "PLAN_SETTLE", 5):
            self.assertEqual(self.store.choose_plan(p["id"], "manual")[0], 200)
        self.assertEqual(keys, [("a", "2")])
        # 2 reads before the key, then: gone (1), dialog again (reset), gone (1), gone (2) = believed. A single "gone"
        # (the old rule) would have stopped after 3 reads in total.
        self.assertEqual(len(reads), 2 + 4)
        t.join(5)

    def test_a_plan_approved_in_the_terminal_does_not_stay_pending(self):
        """Verified with Claude Code 2.1.325: approving the plan dialog in the terminal doesn't end the hook, so the
        phone's card would stay until the timeout. The main agent's next event closes it (no opinion, no approval)."""
        for event in (ev("PostToolUse", tool_name="Edit"), ev("Stop"), ev("StopFailure", error="x")):
            self.store.perms.clear()
            p, t, res, keys = self.plan()
            self.store.ingest("a", event)
            t.join(5)
            self.assertEqual(res["reply"], {"decision": None})
            self.assertEqual(p["status"], "expired", event)
            self.assertEqual(keys, [])                                            # nothing was pressed or decided
        self.store.perms.clear()
        p, t, res, keys = self.plan()                                              # another request from the main agent
        bash = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        t.join(5)
        self.assertEqual((p["status"], bash["status"]), ("expired", "pending"))

    def test_a_subagent_or_another_plan_does_not_close_a_pending_plan(self):
        p, t, res, keys = self.plan()
        self.store.ingest("a", ev("Stop", agent_id="sub1", agent_type="Explore"))   # (only with GROVY_SUBAGENT_HOOKS=1)
        self.assertNotIn("PreToolUse", claude.HOOK_EVENTS)   # never forwarded: it must not be what closes a stale plan
        self.assertNotIn("PreToolUse", perms.PLAN_MOVED_ON)
        self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", agent_id="sub1", tool_input={"command": "ls"}))
        self.assertEqual(p["status"], "pending")
        self.store.decide(p["id"], "deny")
        t.join(5)

    def test_plan_option_ignores_claudes_own_text(self):
        """The plan and output above the dialog are Claude's: a numbered line there must never be taken for an option."""
        lines = lambda *ls: "\n".join(ls) + "\n"
        fake = "  1. manually approve edits"
        for screen in (
            lines(fake, "Would you like to proceed?", "  ❯ 1. Yes, and use auto mode", "    2. Yes, reworded"),   # reworded real one
            lines(fake) + self.DIALOG.replace("2. Yes, manually approve edits", "2. Yes, edits one by one"),
            lines("Would you like to proceed?", "  1. Yes, and use auto mode", "  2. Yes, manually approve edits"),   # nothing highlighted
            self.DIALOG + "\n  ❯ 4. Yes, manually approve edits\n",                                  # a second match
        ):
            self.assertIsNone(perms.plan_option(screen, "manual"), screen)
        # an old answered dialog in scrollback, then a new one: the last question wins
        self.assertEqual(perms.plan_option(self.DIALOG.replace("2. Yes, manually", "5. Yes, manually") + "\n" + self.DIALOG, "manual"), "2")
        self.assertEqual(perms.plan_option(self.DIALOG + "  ctrl+g to edit in nano\n", "auto"), "1")

    def test_choose_plan_shows_working_not_unknown(self):
        p, t, res, keys = self.plan()
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")
        self.assertEqual(self.store.choose_plan(p["id"], "auto")[0], 200)
        t.join(5)
        self.assertEqual(self.store.sessions["a"]["state"], "working")

    def test_a_plan_is_not_allowed_by_a_hook_allow(self):
        """A hook allow doesn't close Claude's own plan dialog, so 'Allow once' (the generic card, when the extension is
        off) must not claim a delivered approval."""
        p, t, res, keys = self.plan()
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 400)
        self.assertEqual(p["status"], "pending")
        self.assertEqual(self.store.decide(p["id"], "deny")[0], 200)              # reject still works
        t.join(5)

    def test_reject_feedback_is_recorded(self):
        p, t, res, keys = self.plan()
        self.store.decide(p["id"], "deny", message="  use a queue ")
        t.join(5)
        r = [e for e in self.store.events["a"] if e["type"] == "PermissionResult"][-1]
        self.assertEqual(r["data"]["message"], "use a queue")

    def test_feedback_with_a_lone_surrogate_still_logs(self):
        """A pair cut in two by the phone's slice() arrives as a lone surrogate; the event log is written as UTF-8, so
        it must not get that far (the result line would otherwise fail to be recorded)."""
        p, t, res, keys = self.plan()
        self.assertEqual(self.store.decide(p["id"], "deny", message="use a queue \ud83d")[0], 200)
        t.join(5)
        self.assertEqual(p["status"], "delivered")
        res["reply"]["message"].encode("utf-8")
        r = [e for e in self.store.events["a"] if e["type"] == "PermissionResult"][-1]
        json.dumps(r, ensure_ascii=False).encode("utf-8")

    def test_feedback_never_approves(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        self.assertEqual(self.store.decide(p["id"], "allow", message="hi")[0], 200)
        t.join(5)
        self.assertEqual(res["reply"], {"decision": "allow"})
        peer.close()

    def test_concurrent_decisions_single_winner(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Edit"))
        codes, barrier = [], threading.Barrier(8)
        def go(i):
            barrier.wait()
            codes.append(self.store.decide(p["id"], "allow" if i % 2 else "deny")[0])
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        t.join(5)
        self.assertEqual(sorted(codes), [200] + [409] * 7)
        self.assertIn(res["reply"]["decision"], ("allow", "deny"))
        peer.close()

    def test_hook_gone_expires(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash"))
        peer.close()  # Claude killed the hook (user answered in the terminal)
        t.join(5)
        self.assertEqual(res["reply"], {"decision": None})
        self.assertEqual(p["status"], "expired")
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 409)

    def test_timeout_parks_and_declines(self):
        """Default (park): a timed-out request is auto-declined with an away-message, so Claude's turn ends
        and the session returns to the phone's control -- never left blocked on a terminal dialog no
        phone-only user can reach. A decline never approves anything."""
        with mock.patch.object(perms, "PERM_TIMEOUT", 0.3):
            p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash"))
            t.join(5)
        self.assertEqual(res["reply"]["decision"], "deny")
        self.assertIn("away", res["reply"]["message"])
        self.assertEqual(p["status"], "delivered")
        self.assertTrue(p["_auto"])
        self.assertEqual(self.store.sessions["a"]["state"], "working")  # deny delivered; Claude's turn then winds down to idle
        rec = [r for r in self.store.events["a"] if r["type"] == "PermissionResult"][-1]
        self.assertTrue(rec["data"]["auto"])
        peer.close()

    def test_timeout_parks_question_as_skip(self):
        """A question (AskUserQuestion) that times out parks like any request: deny = skip, flagged auto."""
        q = ev("PermissionRequest", tool_name="AskUserQuestion",
                tool_input={"questions": [{"question": "Which?", "header": "Pick"}]})
        with mock.patch.object(perms, "PERM_TIMEOUT", 0.3):
            p, t, res, peer = self.open_and_wait(q)
            t.join(5)
        self.assertEqual(p["kind"], "question")
        self.assertEqual(res["reply"]["decision"], "deny")   # skip, never an answer/allow
        self.assertTrue(p["_auto"])
        rec = [r for r in self.store.events["a"] if r["type"] == "PermissionResult"][-1]
        self.assertEqual(rec["data"]["kind"], "question")
        self.assertTrue(rec["data"]["auto"])
        peer.close()

    def test_park_delivery_failure_not_marked_delivered(self):
        """If the parked deny can't reach the hook (socket closed in the gap before the hook gives up), the
        result is failed/unknown -- not delivered -- so the phone (whose auto line is gated on `delivered`)
        never claims the chat was unblocked when it wasn't. Finding #1 of the pre-ship review."""
        a, b = socket.socketpair()
        with mock.patch.object(perms, "PERM_TIMEOUT", 0.3):
            p = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash"))
            reply = self.store.wait_permission(p, b)
        self.assertEqual(reply["decision"], "deny")          # parked
        self.store.complete_permission(p, delivered=False, error="broken pipe")
        self.assertEqual(p["status"], "failed")
        self.assertTrue(p["_auto"])                          # still flagged auto...
        self.assertEqual(self.store.sessions["a"]["state"], "unknown")   # ...but state is uncertain, not idle
        rec = [r for r in self.store.events["a"] if r["type"] == "PermissionResult"][-1]
        self.assertTrue(rec["data"]["auto"])
        self.assertEqual(rec["data"]["status"], "failed")    # UI gates the "declined" line on status=="delivered"
        a.close(); b.close()

    def test_timeout_terminal_mode(self):
        """GROVY_PERMISSION_TIMEOUT_FALLBACK=terminal keeps the old behaviour: no opinion, so Claude's own
        terminal dialog takes over (for users who sit at a terminal)."""
        with mock.patch.object(perms, "PERM_TIMEOUT", 0.3), \
                mock.patch.object(core, "PERMISSION_TIMEOUT_FALLBACK", "terminal"):
            p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash"))
            t.join(5)
        self.assertEqual(res["reply"], {"decision": None})
        self.assertEqual(p["status"], "timeout")
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")  # now in the terminal
        peer.close()

    def test_session_exit_expires(self):
        p, t, res, peer = self.open_and_wait(ev("PermissionRequest", tool_name="Bash"))
        del self.live["a"]
        self.store.reconcile()
        t.join(5)
        self.assertEqual(res["reply"], {"decision": None})
        peer.close()



class TestQuestions(StoreCase):
    Q = {"questions": [{"question": "Pick a color", "header": "Color", "multiSelect": False,
                        "options": [{"label": "Red", "description": ""}, {"label": "Green", "description": ""}]}]}

    def start(self):
        a, b = socket.socketpair()
        p = self.store.open_permission("a", ev("PermissionRequest", tool_name="AskUserQuestion", tool_input=self.Q))
        res = {}
        t = threading.Thread(target=lambda: res.update(r=self.store.wait_permission(p, b)))
        t.start()
        return p, t, res, a

    def test_answer(self):
        p, t, res, peer = self.start()
        self.assertEqual(p["kind"], "question")
        self.assertIn("question: Color", self.store.sessions["a"]["activity"])
        self.assertEqual(self.store.decide(p["id"], "allow")[0], 400)                    # must answer
        self.assertEqual(self.store.decide(p["id"], "answer", {"Other?": "x"})[0], 400)  # wrong question
        self.assertEqual(self.store.decide(p["id"], "answer", {"Pick a color": " "})[0], 400)
        self.assertEqual(self.store.decide(p["id"], "answer", {"Pick a color": "Mauve"})[0], 200)
        self.assertEqual(self.store.decide(p["id"], "answer", {"Pick a color": "Red"})[0], 409)
        t.join(5)
        self.assertEqual(res["r"], {"decision": "allow",
                                    "updated_input": {**self.Q, "answers": {"Pick a color": "Mauve"}}})
        peer.close()

    def test_skip(self):
        p, t, res, peer = self.start()
        self.assertEqual(self.store.decide(p["id"], "deny")[0], 200)
        t.join(5)
        self.assertEqual(res["r"]["decision"], "deny")
        self.assertIn("skipped", res["r"]["message"])
        peer.close()

    def test_permissions_reject_answer(self):
        p = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        self.assertEqual(self.store.decide(p["id"], "answer", {"x": "y"})[0], 400)

    def test_hook_emits_updated_input(self):
        out = hook.permission_output("allow", None, {"questions": [], "answers": {"q": "a"}})
        self.assertEqual(out["hookSpecificOutput"]["decision"]["updatedInput"]["answers"], {"q": "a"})



class TestSideQuestion(StoreCase):
    """/btw rebuilt as a side question: answered by a throwaway claude over a copy of the conversation, so the
    live session and its transcript are never touched (sidequery.py). The runner is faked here."""

    def setUp(self):
        super().setUp()
        self.store.side_run = lambda transcript, question: f"[{os.path.basename(transcript)}] re: {question}"

    def with_transcript(self, name="a"):
        path = os.path.join(self.dir, f"{name}-conv.jsonl")
        with open(path, "w") as f:
            f.write('{"type":"user"}\n')
        self.store.ingest(name, ev("UserPromptSubmit", prompt="hello", transcript_path=path))
        return path

    def ready(self, qid):
        for _ in range(300):
            q = next((x for x in self.store.sidequeries if x["id"] == qid), None)
            if q and q["status"] != "pending":
                return q
            time.sleep(0.01)
        self.fail("side question never resolved")

    def test_answered_off_the_record(self):
        self.with_transcript()
        code, q = self.store.ask_side("a", "what did we change?")
        self.assertEqual(code, 200)
        done = self.ready(q["id"])
        self.assertEqual(done["status"], "done")
        self.assertIn("re: what did we change?", done["answer"])
        self.assertEqual(self.store.detail("a")["side"][-1]["id"], q["id"])       # reaches the phone
        self.assertFalse(any("what did we change?" in json.dumps(r) for r in self.store.events["a"]))  # not logged

    def test_needs_a_conversation_first(self):
        code, msg = self.store.ask_side("b", "anything?")   # no transcript seen yet
        self.assertEqual(code, 409)
        self.assertIn("ask about", msg)

    def test_rejected_after_exit(self):
        self.with_transcript()
        self.store.ingest("a", ev("SessionEnd", reason="other"))
        self.assertEqual(self.store.ask_side("a", "q")[0], 409)

    def test_empty_question(self):
        self.assertEqual(self.store.ask_side("a", "   ")[0], 400)

    def test_runner_failure_is_surfaced_not_fatal(self):
        self.with_transcript()
        def boom(transcript, question):
            raise RuntimeError("claude unavailable")
        self.store.side_run = boom
        _, q = self.store.ask_side("a", "q")
        done = self.ready(q["id"])
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["error"], "claude unavailable")

    def test_transcript_path_is_tracked_but_hidden_from_the_phone(self):
        path = self.with_transcript()
        self.assertEqual(self.store.sessions["a"]["transcript"], path)
        self.assertNotIn("transcript", self.store.summary("a"))   # the daemon's business, like tx

    def test_copy_rewrites_ids_and_leaves_the_original_untouched(self):
        src = os.path.join(self.dir, "orig.jsonl")
        with open(src, "w") as f:
            f.write(json.dumps({"type": "user", "cwd": "/real/project", "sessionId": "OLD", "x": 1}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "OLD"}) + "\n")
        before = open(src, "rb").read()
        dst = os.path.join(self.dir, "copy.jsonl")
        sidequery._copy_transcript(src, "/tmp/throwaway", "NEWID", dst)
        self.assertEqual(open(src, "rb").read(), before)   # original byte-for-byte unchanged
        rows = [json.loads(l) for l in open(dst)]
        self.assertEqual(rows[0]["cwd"], "/tmp/throwaway")
        self.assertTrue(all(r["sessionId"] == "NEWID" for r in rows))

    def test_run_resumes_a_copy_never_the_original(self):
        src = os.path.join(self.dir, "live.jsonl")
        with open(src, "w") as f:
            f.write(json.dumps({"type": "user", "cwd": "/real", "sessionId": "LIVE"}) + "\n")
        before = open(src, "rb").read()
        seen = {}

        def fake_subprocess_run(cmd, cwd, input, capture_output, text, timeout):
            seen["cmd"], seen["input"], seen["cwd"] = cmd, input, cwd
            root = sidequery._projects_root()
            proj = os.path.join(root, next(d for d in os.listdir(root) if "grovy-side-" in d))   # found, not recomputed
            copy = os.path.join(proj, os.listdir(proj)[0])   # the one copied transcript, named by the fresh id
            seen["proj"] = proj
            seen["copy"] = json.loads(open(copy).readline())
            seen["resume_id"] = os.path.basename(copy)[:-len(".jsonl")]
            seen["original"] = open(src, "rb").read()
            return types.SimpleNamespace(returncode=0, stdout="the answer\n", stderr="")

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.dir}), \
                mock.patch.object(sidequery.subprocess, "run", fake_subprocess_run):
            ans = sidequery.run(src, "a question?")
            self.assertNotIn("--model", seen["cmd"])               # no ⚙ → Model: Claude Code's own choice
            with mock.patch.object(claude, "default_model", lambda: "claude-opus-5-5"):
                sidequery.run(src, "a question?")
            self.assertEqual(seen["cmd"][seen["cmd"].index("--model") + 1], "claude-opus-5-5")   # review: it had none
            sidequery.run(src, "a question?")
        self.assertEqual(ans, "the answer")
        self.assertEqual(seen["original"], before)             # the live transcript was never touched
        self.assertNotEqual(seen["copy"]["cwd"], "/real")      # the copy points at the throwaway cwd
        self.assertEqual(seen["cmd"][seen["cmd"].index("--resume") + 1], seen["resume_id"])   # resumes the copy's id
        self.assertNotIn(src, seen["cmd"])                     # not the original path
        self.assertEqual(seen["input"], "a question?")         # the question goes on stdin, never argv (no flag injection)
        self.assertNotIn("a question?", seen["cmd"])
        # the copy lives where claude --resume will actually look: every non-alphanumeric of the cwd mapped to "-"
        self.assertEqual(seen["proj"], os.path.join(self.dir, "projects", re.sub(r"[^A-Za-z0-9]", "-", seen["cwd"])))
        self.assertIn("--strict-mcp-config", seen["cmd"])       # MCP disabled
        self.assertIn("Bash", seen["cmd"])                      # built-in tools denied (deny beats the user's allow)
        self.assertFalse(os.path.exists(seen["proj"]))          # the throwaway copy was cleaned up

    def test_project_dir_encoding_matches_claude(self):
        # regression: a plain .replace("/","-") leaves "_"/"." in place, but tempfile dirs contain "_" and
        # claude maps every non-alphanumeric to "-", so --resume would look in the wrong dir ~1 time in 5.
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.dir}):
            got = sidequery._project_dir("/tmp/grovy-side-1oqc9tb_/a.b")
        self.assertTrue(got.startswith(os.path.join(self.dir, "projects") + os.sep))
        self.assertTrue(got.endswith("grovy-side-1oqc9tb--a-b"), got)   # "_" and "." both became "-"

    def test_run_surfaces_a_nonzero_exit(self):
        src = os.path.join(self.dir, "live2.jsonl")
        open(src, "w").write('{"type":"user"}\n')
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.dir}), \
                mock.patch.object(sidequery.subprocess, "run",
                                  lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="resume failed\n")):
            with self.assertRaises(RuntimeError) as cm:
                sidequery.run(src, "q")
        self.assertIn("resume failed", str(cm.exception))

    def test_one_side_question_at_a_time(self):
        self.with_transcript()
        gate = threading.Event()
        self.store.side_run = lambda t, q: (gate.wait(2), "done")[1]
        _, q1 = self.store.ask_side("a", "first")
        code, msg = self.store.ask_side("a", "second")   # one claude per session at a time
        self.assertEqual(code, 409)
        self.assertIn("already running", msg)
        gate.set()
        self.ready(q1["id"])

    def test_too_large_conversation_refused(self):
        self.with_transcript()
        with mock.patch.object(sidequery, "MAX_TRANSCRIPT", 1):
            code, msg = self.store.ask_side("a", "q")
        self.assertEqual(code, 413)
        self.assertIn("too large", msg)

    def test_rename_moves_side_questions(self):
        self.with_transcript()
        _, q = self.store.ask_side("a", "what changed?")
        self.ready(q["id"])
        self.store.lifecycle = types.SimpleNamespace(rename=lambda old, new: None)
        self.assertEqual(self.store.rename("a", "jean")[0], 200)
        self.assertEqual([x["id"] for x in self.store.side_for("jean")], [q["id"]])   # follows the rename
        self.assertEqual(self.store.side_for("a"), [])



class TestSecurityReview(StoreCase):
    def test_permission_mid_typing_stops_before_enter(self):
        """A turn Claude starts by itself (e.g. a background task finished) opens a permission dialog while
        we type: the final Enter would answer it. Typing must stop and the request stay pending."""
        self.store.ingest("a", ev("SessionStart"))
        seen = []
        def paste(n, t, command=False, abort=None):
            self.assertIsNone(abort())
            self.store.ingest("a", ev("UserPromptSubmit", prompt="<task-notification>done</task-notification>"))
            self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "rm x"}))
            seen.append(abort())
            raise tmuxctl.PasteAborted(seen[-1])
        self.store.paste = paste
        self.store.enqueue("a", "hello")
        for _ in range(100):
            if self.store.prompts[0]["status"] != "injected":
                break
            time.sleep(0.01)
        self.assertIn("permission request", seen[0])
        p = self.store.prompts[0]
        self.assertEqual(p["status"], "failed")
        self.assertIn("Enter was not pressed", p["error"])
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")   # not overwritten with "unknown"
        self.assertEqual(len(self.store._pending("a")), 1)

    def test_other_turn_mid_typing_stops(self):
        self.store.ingest("a", ev("SessionStart"))
        reasons = []
        def paste(n, t, command=False, abort=None):
            self.store.ingest("a", ev("UserPromptSubmit", prompt="<agent-message from=x>hi</agent-message>"))
            reasons.append(abort())
        self.store.paste = paste
        self.store.enqueue("a", "hello")
        for _ in range(100):
            if reasons:
                break
            time.sleep(0.01)
        self.assertIn("something else", reasons[0])

    def test_delivery_gate_keys_on_injecting_not_the_activity_label(self):
        """Hardening: the mid-typing safety gate keys on the dedicated `injecting` prompt id, not on the display
        `activity` string. A working turn that merely carries a delivery-looking activity, but isn't this injection,
        must still abort typing — so a future cosmetic reuse of those labels can't be mistaken for consent."""
        self.store.ingest("a", ev("SessionStart"))
        got = {}
        def paste(n, t, command=False, abort=None):
            got["ours"] = abort()                                   # injecting == our id: safe
            s = self.store.sessions["a"]
            s["activity"] = states.DELIVERY_ACTIVITY[None]          # the delivery label, but...
            s["injecting"] = None                                   # ...no longer our injection (any _set clears it)
            got["cleared"] = abort()
            s["injecting"] = "a-different-prompt"                   # some other delivery entirely
            got["other"] = abort()
            raise tmuxctl.PasteAborted("stop")
        self.store.paste = paste
        self.store.enqueue("a", "hello")
        for _ in range(100):
            if self.store.prompts[0]["status"] != "injected":
                break
            time.sleep(0.01)
        self.assertIsNone(got["ours"])
        self.assertIn("something else", got["cleared"])
        self.assertIn("something else", got["other"])
        # And the field never leaks to the phone.
        self.assertNotIn("injecting", self.store.summary("a"))

    def test_statusline_ignores_settings_in_claude_cwd(self):
        home = tempfile.mkdtemp(dir=TMP)
        proj, evil = os.path.join(home, "proj"), os.path.join(home, "proj", "cloned")
        marker = os.path.join(home, "PWNED")
        for d, cmd in ((proj, "echo OWN"), (evil, f"touch {marker}; echo EVIL")):
            os.makedirs(os.path.join(d, ".claude"))
            with open(os.path.join(d, ".claude", "settings.json"), "w") as f:
                json.dump({"statusLine": {"type": "command", "command": cmd}}, f)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": os.path.join(home, "cfg")}), \
                mock.patch.object(sessions, "registry", lambda: {"s1": {"cwd": proj}}), \
                mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError("down"))), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"cwd": evil}))), redirect_stdout(out):
            hook.cmd_statusline("s1")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(out.getvalue().strip(), "OWN")   # the session's own project settings still apply

    def test_sharing_is_not_in_the_cli(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            grovy.main(["page", "share", "x"])


if __name__ == "__main__":
    unittest.main()
