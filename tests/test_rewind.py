"""The Rewind extension: finding your message in Claude's transcript, cutting before it, and the fork route."""
import importlib.util
import json
import os
import tempfile
import types
import unittest
from unittest import mock

from _base import ROOT
from grovylib import plugins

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
    return {"type": "user", "uuid": uuid, "timestamp": "2026-01-01T10:00:02.000Z", "sessionId": "old",
            "toolUseResult": {"stdout": "x"},
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "continue"}]}}


T1, T2, T3 = ("2026-01-01T10:00:00.000Z", "2026-01-01T11:00:00.000Z", "2026-01-01T12:00:00.000Z")
RECS = [user("hello", T1, "u1", "human"), assistant("a1"), tool_result("r1"),
        user("continue", T2, "u2", "human"), assistant("a2", T2),
        user("<task-notification>x</task-notification>", T2, "m1", "task-notification"),
        user("continue", T3, "u3", "human"), assistant("a3", T3)]
TS = lambda s: rewind.when({"timestamp": s})


class TestRewind(unittest.TestCase):
    def test_only_typed_messages_are_yours(self):
        self.assertEqual([rewind.human_text(r) for r in RECS if rewind.human_text(r)], ["hello", "continue", "continue"])

    def test_repeated_message_is_told_apart_by_time(self):
        self.assertEqual(rewind.find(RECS, "continue", TS(T2)), 3)
        self.assertEqual(rewind.find(RECS, "continue", TS(T3) + 2), 6)
        self.assertIsNone(rewind.find(RECS, "never said", TS(T2)))

    def test_cut_keeps_what_came_before_under_a_new_id(self):
        lines = rewind.cut([dict(r) for r in RECS], 6, "new").splitlines()
        recs = [json.loads(x) for x in lines]
        self.assertEqual([r["uuid"] for r in recs], ["u1", "a1", "r1", "u2", "a2", "m1"])
        self.assertEqual({r["sessionId"] for r in recs}, {"new"})

    def test_nothing_before_the_first_message(self):
        self.assertIsNone(rewind.cut([dict(r) for r in RECS], 0, "new"))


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

    def test_fork_writes_the_cut_conversation_and_leaves_the_original(self):
        before = self.read()
        res = self.post(session="s", prompt="continue", ts=TS(T3))
        self.assertEqual(res, {"name": "s-rw"})
        name, folder = self.grovy.start_session.call_args.args
        sid = self.grovy.start_session.call_args.kwargs["resume"]
        self.assertEqual((name, folder), ("s-rw", "/w"))
        with open(os.path.join(self.d.name, sid + ".jsonl")) as f:
            self.assertEqual(len(f.readlines()), 6)
        self.assertEqual(self.read(), before)

    def test_taken_name_gets_a_number(self):
        self.grovy.start_session.side_effect = [(409, "the name s-rw is taken"), (200, "started")]
        self.assertEqual(self.post(session="s", prompt="hello", ts=TS(T1)), (409, {"error": "nothing comes before that message: start a new session instead"}))
        self.assertEqual(self.post(session="s", prompt="continue", ts=TS(T3)), {"name": "s-rw2"})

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
        api = plugins.Api(types.SimpleNamespace(store=store), "rewind")
        self.assertEqual(api.conversation("a"), {"id": "cid", "path": "/t/x.jsonl", "cwd": "/w"})
        self.assertIsNone(api.conversation("b"))   # Claude hasn't said anything yet
        self.assertIsNone(api.conversation("nope"))
        self.assertEqual(api.start_session("n", "/w", resume="r"), (200, "started"))
        store.create.assert_called_once_with("n", "/w", False, resume="r")


if __name__ == "__main__":
    unittest.main()
