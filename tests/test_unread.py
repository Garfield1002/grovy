"""The Unread extension's plugin: which transitions are news, the marks, reading them, persistence."""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from _base import ROOT, TMP

spec = importlib.util.spec_from_file_location("unread_plugin", os.path.join(ROOT, "plugins", "unread.py"))
unread = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unread)


class Api:
    def __init__(self, folder, on=True):
        self.folder, self.enabled, self.handlers, self.routes, self.published, self.logged = folder, on, {}, {}, 0, []

    def data_dir(self):
        return self.folder

    def extension_on(self, name):
        return self.enabled

    def publish(self):
        self.published += 1

    def log(self, text):
        self.logged.append(text)

    def on(self, event, fn=None):
        if fn is None:
            return lambda f: self.on(event, f)
        self.handlers[event] = fn
        return fn

    def route(self, method, path, fn=None):
        if fn is None:
            return lambda f: self.route(method, path, f)
        self.routes[(method, path)] = fn
        return fn


class Req:
    def __init__(self, body=None):
        self.body = body


class TestNews(unittest.TestCase):
    def test_which_transitions_are_news(self):
        for old, new in [("working", "idle"), ("working", "error"), ("idle", "error"), ("working", "needs_input"),
                         ("idle", "exited"), ("unknown", "exited")]:
            self.assertTrue(unread.news(old, new), (old, new))
        for old, new in [("starting", "idle"), ("unknown", "idle"), ("idle", "working"), ("needs_input", "working"),
                         ("idle", "idle"), ("error", "error"), ("needs_input", "idle")]:
            self.assertFalse(unread.news(old, new), (old, new))

    def test_prune_drops_old_and_keeps_the_newest(self):
        now = time.time()
        self.assertEqual(unread.prune({"old": now - 31 * 86400, "new": now}, now), {"new": now})
        many = {str(i): now - i for i in range(unread.KEEP_MAX + 5)}
        kept = unread.prune(many, now)
        self.assertEqual(len(kept), unread.KEEP_MAX)
        self.assertIn("0", kept)


class TestPlugin(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.start()

    def start(self, on=True):
        self.api = Api(self.dir, on)
        unread.setup(self.api)
        self.state = self.api.handlers["state"]
        self.list = self.api.routes[("GET", "list")]
        self.seen = self.api.routes[("POST", "seen")]

    def test_a_finished_turn_is_unread_until_seen(self):
        self.assertEqual(self.list(Req()), {"unread": {}})   # existing sessions start read
        self.state("a", "working", "idle")
        marks = self.list(Req())["unread"]
        self.assertEqual(list(marks), ["a"])
        self.assertEqual(self.api.published, 1)
        self.assertEqual(self.seen(Req({"name": "a", "upto": marks["a"]})), {"ok": True})
        self.assertEqual(self.list(Req()), {"unread": {}})
        self.assertEqual(self.api.published, 2)

    def test_other_machines_sessions_are_tracked_by_their_hub_name(self):
        self.state("pc:a", "working", "needs_input")
        self.assertIn("pc:a", self.list(Req())["unread"])

    def test_no_news_no_mark(self):
        self.state("a", "idle", "working")
        self.state("a", "starting", "idle")
        self.assertEqual(self.list(Req()), {"unread": {}})
        self.assertEqual(self.api.published, 0)

    def test_news_that_arrived_after_the_page_looked_stays_unread(self):
        self.state("a", "working", "idle")
        looked = self.list(Req())["unread"]["a"]
        time.sleep(0.01)
        self.state("a", "idle", "working")
        self.state("a", "working", "idle")   # a newer turn finished before the page's "seen" arrived
        self.seen(Req({"name": "a", "upto": looked}))
        self.assertIn("a", self.list(Req())["unread"])

    def test_seen_with_a_bad_body_is_refused(self):
        for body in (None, {}, {"name": "a"}, {"name": 1, "upto": 1}, {"name": "a", "upto": "x"}, {"name": "a", "upto": True}):
            self.assertEqual(self.seen(Req(body))[0], 400, body)

    def stop_event(self, name):
        self.api.handlers["event"](name, {"type": "Idle stop", "data": {"why": "idle for 30 min"}})

    def test_an_idle_stop_is_not_news_whichever_comes_first(self):
        self.state("a", "idle", "exited")      # the exit first, then grovy's record of why
        self.stop_event("a")
        self.stop_event("b")                   # the record first
        self.state("b", "idle", "exited")
        self.assertEqual(self.list(Req()), {"unread": {}})

    def test_an_idle_stop_keeps_an_answer_you_hadnt_read(self):
        self.state("a", "working", "idle")
        self.state("a", "idle", "exited")
        self.stop_event("a")
        self.state("b", "working", "idle")
        self.stop_event("b")
        self.state("b", "idle", "exited")
        self.assertEqual(sorted(self.list(Req())["unread"]), ["a", "b"])

    def test_other_exits_and_events_are_still_news(self):
        self.api.handlers["event"]("a", {"type": "Stop", "data": {}})
        self.state("a", "idle", "exited")
        self.assertIn("a", self.list(Req())["unread"])

    def test_marks_survive_a_restart(self):
        self.state("a", "working", "idle")
        before = self.list(Req())
        self.start()
        self.assertEqual(self.list(Req()), before)

    def test_a_damaged_file_starts_everything_read(self):
        with open(os.path.join(self.dir, "unread.json"), "w") as f:
            f.write("{nope")
        self.start()
        self.assertEqual(self.list(Req()), {"unread": {}})
        with open(os.path.join(self.dir, "unread.json"), "w") as f:
            json.dump(["not", "a", "dict"], f)
        self.start()
        self.assertEqual(self.list(Req()), {"unread": {}})

    def test_a_disk_that_wont_take_the_marks_costs_neither_the_mark_nor_the_page_its_update(self):
        os.chmod(self.dir, 0o500)   # (a root user writes anyway: then there is nothing to check)
        try:
            self.state("a", "working", "idle")
            self.assertEqual(list(self.list(Req())["unread"]), ["a"])
            self.assertEqual(self.api.published, 1)
            marks = self.list(Req())["unread"]
            self.assertEqual(self.seen(Req({"name": "a", "upto": marks["a"]})), {"ok": True})
            self.assertEqual(self.list(Req()), {"unread": {}})
        finally:
            os.chmod(self.dir, 0o700)

    def test_nothing_is_marked_or_listed_while_the_extension_is_off(self):
        self.api.enabled = False
        self.state("a", "working", "idle")
        self.assertEqual(self.list(Req()), {"unread": {}})
        self.api.enabled = True
        self.assertEqual(self.list(Req()), {"unread": {}})   # nor later: it never happened


class TestPage(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_extension_in_plain_node(self):
        """tests/unread_check.js: extensions/unread.js with a fake grovy: marks, chip, reading, no loop."""
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "unread_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)
        self.assertIn("PASS", r.stdout)


if __name__ == "__main__":
    unittest.main()
