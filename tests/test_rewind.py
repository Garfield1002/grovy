"""The Rewind extension: finding your message in Claude's transcript, cutting before it, and the fork route."""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import tracemalloc
import types
import unittest
from unittest import mock

from _base import ROOT
from grovylib import core, plugins, sessions

spec = importlib.util.spec_from_file_location("rewind_plugin", os.path.join(ROOT, "plugins", "rewind.py"))
rewind = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rewind)


def user(text, ts, uuid, origin=None):
    r = {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "old", "cwd": "/w",
         "message": {"role": "user", "content": text}}
    if origin:
        r["origin"] = {"kind": origin}
    return r


def assistant(uuid, ts="2026-01-01T10:00:01.000Z"):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": "old",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}


def tool_result(uuid):
    return {"type": "user", "uuid": uuid, "timestamp": "2026-01-01T10:00:02.000Z", "sessionId": "old", "session_id": "old",
            "toolUseResult": {"stdout": "x"},
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "continue"}]}}


T1, T2, T3 = ("2026-01-01T10:00:00.000Z", "2026-01-01T11:00:00.000Z", "2026-01-01T12:00:00.000Z")
RECS = [user("hello", T1, "u1", "human"), assistant("a1"), tool_result("r1"),
        user("continue", T2, "u2", "human"), assistant("a2", T2),
        user("<task-notification>x</task-notification>", T2, "m1", "task-notification"),
        user("continue", T3, "u3", "human"), assistant("a3", T3)]
TS = lambda s: rewind.when({"timestamp": s})


def write(recs, extra=""):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    f.write(extra + "".join(json.dumps(r) + "\n" for r in recs))
    f.close()
    return f.name


class TestRewind(unittest.TestCase):
    def setUp(self):
        self.path = write(RECS, "not json\n")   # line 0 is junk: line numbers count every line
        self.addCleanup(os.unlink, self.path)

    def test_only_typed_messages_are_yours(self):
        self.assertEqual([m[1] for m in rewind.scan(self.path)], ["hello", "continue", "continue"])

    def test_repeated_message_is_told_apart_by_time(self):
        msgs = rewind.scan(self.path)
        self.assertEqual(rewind.find(msgs, "continue", TS(T2)), 4)
        self.assertEqual(rewind.find(msgs, "continue", TS(T3) + 2), 7)
        self.assertIsNone(rewind.find(msgs, "never said", TS(T2)))

    def test_a_record_of_an_unexpected_shape_is_skipped_not_an_error(self):
        odd = [{"type": "user", "origin": "task", "message": {"content": "hi"}}, {"type": "user", "message": "hi"},
               {"type": "user", "message": {"content": [{"type": "text", "text": None}]}}]
        self.assertEqual([rewind.human_text(r) for r in odd], [None, None, ""])
        p = write(odd)
        self.addCleanup(os.unlink, p)
        self.assertIsNone(rewind.find(rewind.scan(p), "hi", 0))

    def cut(self, n):
        out = io.StringIO()
        return rewind.cut(self.path, n, "new", out), [json.loads(x) for x in out.getvalue().splitlines()]

    def test_cut_keeps_what_came_before_under_a_new_id(self):
        kept, recs = self.cut(7)
        self.assertTrue(kept)
        self.assertEqual([r["uuid"] for r in recs], ["u1", "a1", "r1", "u2", "a2", "m1"])
        self.assertEqual({r["sessionId"] for r in recs}, {"new"})
        self.assertEqual({r["session_id"] for r in recs if "session_id" in r}, {"new"})   # Claude writes both spellings

    def test_nothing_before_the_first_message(self):
        self.assertFalse(self.cut(1)[0])

    def test_only_a_message_store_create_would_count_is_something_to_rewind_to(self):
        # a meta caveat (Claude writes one before the first message of many sessions), a `/model` wrapper, a reply:
        # Store.create lists a conversation only with a message of yours in it, so these must say "nothing before"
        meta = dict(user("<local-command-caveat>x</local-command-caveat>", T1, "c1"), isMeta=True)
        wrapped = user("<command-name>/model</command-name>", T1, "c2", "human")
        p = write([meta, wrapped, assistant("a0"), user("first", T2, "u1", "human")])
        self.addCleanup(os.unlink, p)
        self.assertEqual(rewind.find(rewind.scan(p), "first", TS(T2)), 3)
        self.assertFalse(rewind.cut(p, 3, "new", io.StringIO()))

    def test_a_message_far_in_time_is_another_message(self):
        # "continue" said again after a /clear: the older bubble's Rewind must not cut at the newer one
        msgs = rewind.scan(self.path)
        self.assertIsNone(rewind.find(msgs, "hello", TS(T3)))
        self.assertEqual(rewind.find(msgs, "hello", TS(T1) + 60), 1)
        self.assertEqual(rewind.find([(5, "x", None)], "x", TS(T3)), 5)   # no time recorded: taken, as before
        self.assertEqual(rewind.find([(5, "x", None), (9, "x", TS(T3) + 1)], "x", TS(T3)), 9)   # but behind a timed one

    def test_cut_follows_the_message_if_the_file_was_rewritten_after_the_scan(self):
        # scan found "continue" (T3) at line 7; Claude then compacted: two lines went, so line 7 is now another record
        msgs = rewind.scan(self.path)
        n = rewind.find(msgs, "continue", TS(T3))
        uid = next(m[3] for m in msgs if m[0] == n)
        self.assertEqual(uid, "u3")
        with open(self.path) as f:
            lines = f.read().split("\n")
        with open(self.path, "w") as f:
            f.write("\n".join(lines[3:]))
        out = io.StringIO()
        rewind.cut(self.path, n, "new", out, uid)
        self.assertEqual([json.loads(x)["uuid"] for x in out.getvalue().splitlines()], ["r1", "u2", "a2", "m1"])

    def test_a_message_that_is_gone_is_an_error_not_the_whole_file(self):
        with self.assertRaises(rewind.Changed):
            rewind.cut(self.path, 7, "new", io.StringIO(), "no-such-uuid")
        with self.assertRaises(rewind.Changed):
            rewind.cut(self.path, 99, "new", io.StringIO())   # a file that has shrunk below the line

    def test_a_big_conversation_is_not_held_in_memory(self):
        pad = dict(assistant("a"), pad="x" * 8000)
        big = write([RECS[0]] * 1 + [pad] * 3000 + [RECS[3]])   # ~24 MB
        self.addCleanup(os.unlink, big)
        tracemalloc.start()
        try:
            msgs = rewind.scan(big)
            with open(os.devnull, "w") as sink:
                rewind.cut(big, 3001, "new", sink)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual([m[1] for m in msgs], ["hello", "continue"])
        self.assertLess(peak, 4 << 20)   # one line at a time


class TestFork(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.path = os.path.join(self.d.name, "old.jsonl")
        with open(self.path, "w") as f:
            f.write("not json\n" + "".join(json.dumps(r) + "\n" for r in RECS))
        self.route = None
        grovy = mock.Mock()
        grovy.route = lambda m, p: (lambda fn: setattr(self, "route", fn) or fn)
        grovy.conversation.return_value = {"id": "old", "path": self.path, "cwd": "/w"}
        grovy.start_session.return_value = (200, "started")
        self.grovy = grovy
        rewind.setup(grovy)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def post(self, **body):
        return self.route(types.SimpleNamespace(body=body))

    def test_a_conversation_rewritten_while_copying_is_refused_and_leaves_no_copy(self):
        with mock.patch.object(rewind, "cut", side_effect=rewind.Changed):
            res = self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(res[0], 409)
        self.assertIn("try again", res[1]["error"])
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])
        self.grovy.start_session.assert_not_called()

    def test_fork_writes_the_cut_conversation_and_leaves_the_original(self):
        before = self.read()
        res = self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(res, {"name": "s-rw", "text": "continue"})
        name, folder = self.grovy.start_session.call_args.args
        sid = self.grovy.start_session.call_args.kwargs["resume"]
        self.assertEqual((name, folder), ("s-rw", "/w"))
        self.assertEqual(self.grovy.start_session.call_args.kwargs["like"], "s")   # keeps its model and ask-first mode
        with open(os.path.join(self.d.name, sid + ".jsonl")) as f:
            self.assertEqual(len(f.readlines()), 6)
        self.assertEqual(self.read(), before)

    def test_taken_name_gets_a_number(self):
        self.grovy.start_session.side_effect = [(409, "the name s-rw is taken"), (200, "started")]
        self.assertEqual(self.post(session="s", prompt="hello", ts=TS(T1)), (409, {"error": "nothing comes before that message: start a new session instead"}))
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3)), {"name": "s-rw2", "text": "continue"})

    def test_the_name_search_goes_well_past_nine(self):
        # a tenth rewind of one session (or names burnt by starts that failed) must still find a free name
        taken = {"s-rw"} | {f"s-rw{k}" for k in range(2, 13)}
        self.grovy.start_session.side_effect = lambda name, *a, **kw: \
            (409, f"the name {name} is taken (by a session)") if name in taken else (200, "started")
        res = self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(res, {"name": "s-rw13", "text": "continue"})
        self.assertLessEqual(len(res["name"]), 32)

    def test_a_ts_that_is_not_a_finite_number_is_refused(self):
        # NaN compares false with everything, so it would skip the two-minute window and take the first "continue"
        for ts in (float("nan"), float("inf"), True, "1"):
            self.assertEqual(self.post(session="s", prompt="continue", ts=ts)[0], 400, ts)
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])

    def test_an_unreadable_original_is_a_copy_failure_not_a_write_failure(self):
        with mock.patch.object(rewind, "cut", side_effect=FileNotFoundError("old.jsonl")):
            code, body = self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(code, 500)
        self.assertIn("can't copy", body["error"])
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])   # and no half-written copy is left

    def test_a_409_that_merely_mentions_taken_is_not_a_name_clash(self):
        # claude's own failure text carries the folder and flags: a folder called ".../taken" must not make us retry
        self.grovy.start_session.return_value = (409, "claude exited immediately; to see why run: cd /w/taken && claude")
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3))[0], 409)
        self.assertEqual(self.grovy.start_session.call_count, 1)
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])

    def test_the_copy_is_private_and_survives_a_lone_surrogate(self):
        with open(self.path, "w") as f:   # text cut mid-emoji: \ud83d parses as a lone surrogate, which UTF-8 can't hold
            f.write("".join(json.dumps(dict(r, extra="\ud83d")) + "\n" for r in RECS))
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3))["name"], "s-rw")
        sid = self.grovy.start_session.call_args.kwargs["resume"]
        copy = os.path.join(self.d.name, sid + ".jsonl")
        self.assertEqual(os.stat(copy).st_mode & 0o777, 0o600)
        with open(copy, encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 6)

    def test_an_error_while_starting_leaves_no_stray_conversation(self):
        self.grovy.start_session.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])

    def test_an_oserror_from_starting_is_not_reported_as_a_write_failure(self):
        self.grovy.start_session.side_effect = FileNotFoundError("tmux")   # not "can't copy the conversation"
        with self.assertRaises(FileNotFoundError):
            self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])

    def test_a_lone_surrogate_in_your_message_does_not_fail_the_answer(self):
        # the route answers in UTF-8: a message cut mid-emoji must not turn a started session into a 500
        with open(self.path, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in [RECS[0], RECS[1], user("go \ud83d", T2, "u9", "human"), RECS[4]]))
        res = self.post(session="s", prompt="go \ud83d", ts=TS(T2))
        res["text"].encode("utf-8")
        self.assertEqual(res["name"], "s-rw")

    def test_a_prompt_the_event_log_cut_short_still_finds_its_message(self):
        long = "x" * 30000
        with open(self.path, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in [RECS[0], RECS[1], user(long, T2, "u9", "human"), RECS[4]]))
        cut_short = core.clip(long)   # exactly what the event log keeps, so a change to its marker breaks this test
        self.assertEqual(self.post(session="s", prompt=cut_short, ts=TS(T2)), {"name": "s-rw", "text": long})

    def test_failed_start_leaves_no_stray_conversation(self):
        self.grovy.start_session.return_value = (400, "pick one of the listed folders")
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3))[0], 400)
        self.assertEqual(os.listdir(self.d.name), ["old.jsonl"])

    def test_refusals(self):
        self.assertEqual(self.post(session="s", prompt="nope", ts=TS(T3))[0], 404)
        self.assertEqual(self.post(session="s")[0], 400)
        self.grovy.conversation.return_value = None
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3))[0], 409)


class TestApi(unittest.TestCase):
    def test_conversation_and_start_session(self):
        store = mock.Mock(lock=__import__("threading").RLock(), sessions={
            "a": {"transcript": "/t/x.jsonl", "cwd": "/w", "claude_session_id": "cid"}, "b": {"cwd": "/w"}})
        store.create.return_value = (200, "started")
        api = plugins.Api(types.SimpleNamespace(store=store, session_flags={}), "rewind")
        self.assertEqual(api.conversation("a"), {"id": "cid", "path": "/t/x.jsonl", "cwd": "/w"})
        self.assertIsNone(api.conversation("b"))   # Claude hasn't said anything yet
        self.assertIsNone(api.conversation("nope"))
        self.assertEqual(api.start_session("n", "/w", resume="r"), (200, "started"))
        store.create.assert_called_once_with("n", "/w", False, resume="r", model=None, kind="sdk")   # a new session: SDK

    def test_start_session_keeps_the_model_and_ask_first_mode_of_the_session_it_is_like(self):
        store = mock.Mock()
        store.create.return_value = (200, "started")
        api = plugins.Api(types.SimpleNamespace(store=store, session_flags={}), "rewind")
        reg = {"a": {"args": ["--permission-mode", "default", "--model", "opus"]},
               "b": {"args": ["--permission-mode", "plan"]}, "c": {"args": ["--dangerously-skip-permissions"]}, "d": {}}
        with mock.patch.object(sessions, "registry", lambda: reg):
            for like, want in (("a", (True, "opus")), ("b", (False, None)), ("c", (False, None)), ("d", (False, None)),
                               ("nope", (False, None)), (None, (False, None))):
                store.create.reset_mock()
                api.start_session("n", "/w", resume="r", like=like)
                store.create.assert_called_once_with("n", "/w", want[0], resume="r", model=want[1],
                                                     kind="sdk" if like is None else "tui")   # (no kind in the registry: tui)

    def test_a_derived_session_has_the_backend_of_the_session_it_is_like(self):
        store = mock.Mock()
        store.create.return_value = (200, "started")
        api = plugins.Api(types.SimpleNamespace(store=store, session_flags={}), "rewind")
        reg = {"s": {"kind": "sdk", "args": []}, "t": {"args": []}}
        with mock.patch.object(sessions, "registry", lambda: reg):
            for like, kind, want in (("s", None, "sdk"), ("t", None, "tui"), ("s", "tui", "tui"), ("t", "sdk", "sdk"),
                                     (None, "tui", "tui"), (None, None, "sdk")):
                store.create.reset_mock()
                api.start_session("n", "/w", like=like, kind=kind)
                self.assertEqual(store.create.call_args.kwargs["kind"], want, (like, kind))

    def test_conversation_folder_is_where_the_session_started_not_where_claude_has_been(self):
        # `cwd` follows Claude's `cd`; the transcript (and so a resume of a copy of it) belongs to the start folder
        store = mock.Mock(lock=__import__("threading").RLock(), sessions={
            "a": {"transcript": "/t/x.jsonl", "cwd": "/w/src", "start_cwd": "/w", "claude_session_id": "cid"}})
        api = plugins.Api(types.SimpleNamespace(store=store, session_flags={}), "rewind")
        self.assertEqual(api.conversation("a")["cwd"], "/w")


class TestPage(unittest.TestCase):
    def test_a_machines_session_is_rewound_on_that_machine(self):
        """tests/rewind_check.js: extensions/rewind.js on a MACHINE:NAME session, in plain node with a fake grovy."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "rewind_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS it opens the runner's new session under the same machine", r.stdout)


if __name__ == "__main__":
    unittest.main()
