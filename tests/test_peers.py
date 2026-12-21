"""Peers (grovylib/peers.py): a hub showing another machine's grovy. Run: python3 -m unittest discover -s tests

The "peer" is a real grovyd HTTP server on 127.0.0.1 with a fake tmux; the SSH reverse tunnel is stood in for by a
small forwarder from a Unix socket to it, which the tests stop and restart to cut the link.
"""
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import _base as base   # shared bootstrap (private state, config, tmux) + slow

import grovyd  # noqa: E402
from grovylib import appearance, core, graft, pages, peers, plugins, remote, sessions, store, terminal, tmuxctl, tunnel  # noqa: E402

TMP = base.TMP
PEER_TOKEN = "peer-token-0123456789"


def graft_ssh_argv():
    seen = []
    graft.ssh("hub", "true", run=lambda argv, **k: seen.append(argv) or mock.Mock(returncode=0))
    return seen[0]


def ev(name, **kw):
    return {"hook_event_name": name, "session_id": kw.pop("sid", "S1"), **kw}


class Forwarder:
    """A Unix socket that forwards every connection to a TCP port: what `ssh -R sock:localhost:port` does."""

    def __init__(self, path, port):
        self.path, self.port, self.conns, self.lock = path, port, [], threading.Lock()
        self.start()

    def start(self):
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.srv.bind(self.path)
        finally:
            os.umask(old)
        self.srv.listen(16)
        threading.Thread(target=self._accept, args=(self.srv,), daemon=True).start()

    def _accept(self, srv):
        while True:
            try:
                a, _ = srv.accept()
            except OSError:
                return
            try:
                b = socket.create_connection(("127.0.0.1", self.port))
            except OSError:
                a.close()
                continue
            with self.lock:
                self.conns += [a, b]
            for x, y in ((a, b), (b, a)):
                threading.Thread(target=self._pump, args=(x, y), daemon=True).start()

    @staticmethod
    def _pump(x, y):
        try:
            while True:
                d = x.recv(65536)
                if not d:
                    break
                y.sendall(d)
        except OSError:
            pass
        for s in (x, y):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stop(self):
        self.srv.close()
        with self.lock:
            for c in self.conns:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                c.close()
            self.conns = []
        try:
            os.unlink(self.path)
        except OSError:
            pass


class Recorder:
    def __init__(self):
        self.sent = []

    def send(self, name, kind, text):
        self.sent.append((name, kind, text))


def serve(st, token):
    httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
    httpd.store, httpd.token = st, token
    httpd.page = grovyd.load_index()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def wait_for(cond, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@base.slow   # each test spins up two real HTTP servers + a forwarder; skipped under GROVY_FAST
class PeerLink(unittest.TestCase):
    """A hub and a peer, linked through a forwarder."""

    def setUp(self):
        self.reg = mock.patch.object(sessions, "registry", lambda: {})
        self.reg.start()
        self.dir = tempfile.mkdtemp(dir=TMP)
        os.chmod(self.dir, 0o700)
        self.keys = []
        self.life = mock.Mock()
        self.life.resume.return_value = "resumed"
        self.life.trusted_projects.return_value = ["/x"]
        self.life.conversations.return_value = []
        quiet = mock.patch.object(peers, "log", lambda msg: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.peer = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"},
                                paste=lambda *a, **k: None, key=lambda n, k: self.keys.append((n, k)), lifecycle=self.life)
        self.peer.reconcile()
        self.peer.ingest("a", ev("SessionStart", source="startup", cwd="/pc/a"))
        self.phttpd = serve(self.peer, PEER_TOKEN)
        self.sock = os.path.join(self.dir, "pc.sock")
        self.fwd = Forwarder(self.sock, self.phttpd.server_address[1])
        self.hub = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%9"}, paste=lambda *a, **k: None)
        self.hub.reconcile()
        self.hub.notifier = Recorder()
        self.conf = os.path.join(self.dir, "peers.json")
        peers.write_config({"pc": {"socket": self.sock, "token": PEER_TOKEN, "tls": False}}, self.conf)
        self.hub.peers = peers.Peers(self.hub, path=self.conf)
        self.hub.peers.reload()
        self.httpd = serve(self.hub, "")
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "online"), self.pc().status())

    def tearDown(self):
        self.hub.peers.close()
        self.fwd.stop()
        for h in (self.httpd, self.phttpd):
            h.stopping = True
            h.shutdown()
            h.server_close()
        self.reg.stop()

    def pc(self):
        return self.hub.peers.get("pc")

    def req(self, path, body=None, headers=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": ctype} if data is not None else {}
        h.update(headers or {})
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def get(self, path, **kw):
        code, body, _ = self.req(path, **kw)
        return code, json.loads(body)

    def post(self, path, body):
        code, raw, _ = self.req(path, body)
        return code, json.loads(raw)

    def subscribe(self):
        q = grovyd.Subscriber(maxlen=100)
        self.hub.subscribers.add(q)
        self.addCleanup(self.hub.subscribers.discard, q)
        return q

    def wait_msg(self, q, session):
        return wait_for(lambda: any(json.loads(m).get("session") == session for m in list(q)))


class TestPeerLink(PeerLink):
    def test_list_shows_both_machines(self):
        code, d = self.get("/api/sessions")
        self.assertEqual(code, 200)
        names = {s["name"]: s for s in d["sessions"]}
        self.assertIn("a", names)          # the hub's own "a"
        self.assertIn("pc:a", names)       # the peer's, never confused with it
        self.assertEqual(names["pc:a"]["machine"], "pc")
        self.assertEqual(names["pc:a"]["state"], "idle")
        self.assertNotIn("machine", names["a"])
        self.assertEqual(d["peers"][0]["name"], "pc")
        self.assertEqual(d["peers"][0]["state"], "online")

    def test_detail_history_and_local_untouched(self):
        code, d = self.get("/api/sessions/pc:a")
        self.assertEqual(code, 200)
        self.assertEqual(d["session"]["name"], "pc:a")
        self.assertEqual(d["session"]["cwd"], "/pc/a")
        self.assertTrue(d["events"] and all(e["session"] == "pc:a" for e in d["events"]))
        code, d2 = self.get("/api/sessions/pc%3Aa")   # what encodeURIComponent sends
        self.assertEqual(code, 200)
        self.assertEqual(d2["session"]["name"], "pc:a")
        code, h = self.get(f"/api/sessions/pc:a/history?before={d['events'][-1]['id'] + 1}")
        self.assertEqual(code, 200)
        self.assertTrue(all(e["session"] == "pc:a" for e in h["events"]))
        code, local = self.get("/api/sessions/a")
        self.assertEqual(code, 200)
        self.assertEqual(local["session"]["name"], "a")
        self.assertEqual(self.get("/api/sessions/mac:a")[0], 404)       # no such machine
        self.assertEqual(self.get("/api/sessions/pc:..%2Fx")[0], 404)   # not a session name

    def test_have_is_answered_by_the_hub(self):
        """A peer's session sends the phone only what changed too: the hub works it out, on the rewritten answer."""
        asked, real = [], peers.Peer.call
        with mock.patch.object(peers.Peer, "call", lambda p, m, path, *a, **k: asked.append(path) or real(p, m, path, *a, **k)):
            full = self.get("/api/sessions/pc:a?have=")[1]
            self.peer.ingest("a", ev("UserPromptSubmit", prompt="busy"))
            self.peer.enqueue("a", "later")
            d = self.get("/api/sessions/pc%3Aa?have=" + full["tag"])[1]
        self.assertFalse([p for p in asked if "have" in p])
        self.assertEqual([e["data"].get("prompt") for e in d["events"]], ["busy"])
        self.assertEqual(d["delta"]["events"], [e["id"] for e in full["events"]] + [d["events"][0]["id"]])
        self.assertEqual(d["delta"]["prompts"], [p["id"] for p in d["prompts"]])
        self.assertTrue(d["prompts"][0]["id"].startswith("pc:"))
        self.assertEqual({"tag", "delta"} & set(self.get("/api/sessions/pc:a")[1]), set())

    def test_a_peers_own_delta_fields_are_dropped(self):
        d = peers.rewrite_detail("pc", {"session": {"name": "a"}, "tag": "t", "delta": {"events": [1]}})
        self.assertEqual({"tag", "delta"} & set(d), set())
        self.assertEqual(peers.Peers.query("have=t&peer=pc&x=1"), "?x=1")
        self.assertEqual(peers.Peers.query("have=t", plugin=True), "?have=t")   # a plugin's own param

    def test_token_never_reaches_the_phone(self):
        for path in ("/api/sessions", "/api/sessions/pc:a", "/api/pages"):
            self.assertNotIn(PEER_TOKEN.encode(), self.req(path)[1])

    def test_prompt_reaches_the_peer(self):
        pasted = []
        self.peer.paste = lambda n, t, *a, **k: pasted.append((n, t))
        code, p = self.post("/api/sessions/pc:a/prompts", {"text": "hello from the hub"})
        self.assertEqual(code, 200, p)
        self.assertTrue(p["id"].startswith("pc:"))
        self.assertEqual(p["session"], "pc:a")
        self.assertTrue(wait_for(lambda: pasted))
        self.assertEqual(pasted[0][0], "a")
        self.assertIn("hello from the hub", pasted[0][1])

    def test_queued_prompt_cancel(self):
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="busy"))   # working: a prompt queues
        code, p = self.post("/api/sessions/pc:a/prompts", {"text": "later"})
        self.assertEqual(code, 200)
        self.assertEqual(p["status"], "queued")
        code, r = self.post(f"/api/prompts/{p['id']}/cancel", {})
        self.assertEqual(code, 200, r)
        self.assertEqual([x["status"] for x in self.peer.prompts if x["text"] == "later"], ["cancelled"])

    def test_permission_answered_through_the_hub(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        p = self.peer.open_permission("a", ev("PermissionRequest", tool_name="Bash",
                                              tool_input={"command": "rm -rf pc:" + "0" * 32}))
        res = {}
        t = threading.Thread(target=lambda: res.update(r=self.peer.wait_permission(p, b)))
        t.start()
        code, d = self.get("/api/sessions/pc:a")
        perm = d["permissions"][0]
        self.assertEqual(perm["id"], "pc:" + p["id"])
        self.assertEqual(perm["tool_input"], {"command": "rm -rf pc:" + "0" * 32})   # shown exactly as sent
        self.assertTrue(wait_for(lambda: self.get("/api/sessions")[1]["sessions"][0]["name"] == "pc:a"))   # waiting on you: first
        code, r = self.post(f"/api/permissions/{perm['id']}/decision", {"decision": "allow"})
        self.assertEqual(code, 200, r)
        t.join(5)
        self.assertEqual(res["r"], {"decision": "allow"})
        code, r = self.post(f"/api/permissions/{perm['id']}/decision", {"decision": "deny"})
        self.assertEqual(code, 409)
        self.assertTrue(r["error"].startswith("pc: "))

    def test_plan_approved_and_rejected_through_the_hub(self):
        """/choose and a deny's feedback `message` are routed to the peer that owns the request."""
        dialog = "Would you like to proceed?\n ❯ 1. Yes, and use auto mode\n   2. Yes, manually approve edits\n"
        self.peer.screen = lambda n: dialog if not self.keys else "❯ \n"   # the key closes the dialog
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        for choice, deny in (("manual", False), (None, True)):
            p = self.peer.open_permission("a", ev("PermissionRequest", tool_name="ExitPlanMode", tool_input={"plan": "# P"}))
            res = {}
            t = threading.Thread(target=lambda: res.update(r=self.peer.wait_permission(p, b)))
            t.start()
            pid = "pc:" + p["id"]
            if deny:
                code, r = self.post(f"/api/permissions/{pid}/decision", {"decision": "deny", "message": "use a queue"})
                t.join(5)
                self.assertEqual(res["r"]["message"], "The user rejected this from their phone: use a queue")
            else:
                code, r = self.post(f"/api/permissions/{pid}/choose", {"choice": choice})
                t.join(5)
                self.assertEqual(self.keys[-1], ("a", "2"))
            self.assertEqual(code, 200, r)

    def test_lifecycle_verbs(self):
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="work"))
        self.assertEqual(self.post("/api/sessions/pc:a/interrupt", {})[0], 200)
        self.assertEqual(self.keys, [("a", "Escape")])
        self.assertEqual(self.post("/api/sessions/pc:a/kill", {})[0], 200)
        self.life.kill.assert_called_with("a")
        self.assertEqual(self.post("/api/sessions/pc:a/resume", {})[0], 200)
        self.life.resume.assert_called_with("a")
        self.assertEqual(self.post("/api/sessions", {"name": "pc:new", "path": "/x"})[0], 200)
        self.assertEqual(self.life.start.call_args[0][:2], ("new", "/x"))
        self.assertEqual(self.life.start.call_args.kwargs["kind"], "sdk")   # the field's absence: the machine's own default
        self.assertEqual(self.post("/api/sessions", {"name": "pc:new2", "path": "/x", "kind": "tui"})[0], 200)
        self.assertEqual(self.life.start.call_args.kwargs["kind"], "tui")   # forwarded as sent
        self.assertEqual(self.post("/api/sessions", {"name": "pc:new3", "path": "/x", "kind": "x"})[0], 400)

    def test_a_peers_session_kind_survives_the_rewrite_and_is_never_anything_else(self):
        for sent, want in (("sdk", "sdk"), ("tui", "tui"), (None, "tui"), ("x", "tui"), (5, "tui")):
            got = peers.rewrite_summary("pc", {"name": "a", **({} if sent is None else {"kind": sent})})["kind"]
            self.assertEqual(got, want, sent)

    def test_rename_stays_on_its_machine(self):
        with mock.patch.object(sessions, "rename_session"):
            self.life.rename.side_effect = None
            code, r = self.post("/api/sessions/pc:a/rename", {"name": "mac:b"})
            self.assertEqual(code, 400)
            code, r = self.post("/api/sessions/pc:a/rename", {"name": "b"})
            self.assertEqual(code, 200, r)
            self.assertEqual(r["status"], "pc:b")
            self.life.rename.assert_called_with("a", "b")

    def test_live_updates_are_prefixed(self):
        q = self.subscribe()
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.assertTrue(self.wait_msg(q, "pc:a"), list(q))
        # the list was refreshed before the phone was told
        self.assertEqual({s["name"]: s["state"] for s in self.get("/api/sessions")[1]["sessions"]}["pc:a"], "working")

    def test_notifications_are_passed_on(self):
        seen = []
        self.hub.plugins = mock.Mock()
        self.hub.plugins.emit.side_effect = lambda *a, **k: seen.append(a)
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.peer.ingest("a", ev("Stop", last_assistant_message="all done"))
        self.assertTrue(wait_for(lambda: self.hub.notifier.sent))
        self.assertEqual(self.hub.notifier.sent[0][:2], ("pc:a", "done"))
        self.assertIn(("notify", "pc:a", "done", self.hub.notifier.sent[0][2]), seen)   # plugins' notify callbacks see it

    def test_a_peers_state_changes_reach_the_hubs_plugins(self):
        seen = []
        self.hub.plugins = mock.Mock()
        self.hub.plugins.emit.side_effect = lambda *a, **k: seen.append(a)
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.assertTrue(wait_for(lambda: ("state", "pc:a", "idle", "working") in seen), seen)
        self.peer.ingest("a", ev("Stop", last_assistant_message="all done"))
        self.assertTrue(wait_for(lambda: ("state", "pc:a", "working", "idle") in seen), seen)
        self.assertFalse([a for a in seen if a[0] == "state" and a[1] == "a"])   # only the peer's, under its hub name

    def test_a_state_change_while_the_link_was_down_reaches_the_hubs_plugins_once_it_is_back(self):
        seen = []
        self.hub.plugins = mock.Mock()
        self.hub.plugins.emit.side_effect = lambda *a, **k: seen.append(a)
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.assertTrue(wait_for(lambda: ("state", "pc:a", "idle", "working") in seen), seen)
        self.fwd.stop()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "offline"))
        self.peer.ingest("a", ev("Stop", last_assistant_message="all done"))
        self.fwd.start()
        self.assertTrue(wait_for(lambda: ("state", "pc:a", "working", "idle") in seen, 15), seen)

    def test_a_followed_graft_runs_its_own_notifier_but_leaves_push_to_the_hub(self):
        """With the hub's ?notify=1 stream attached the hub pushes (the graft skips the built-in push) and tells the
        event itself, once; the graft's own notifier (explicit per-machine config) still runs, so the same command on
        both machines notifies twice."""
        self.peer.notifier = Recorder()
        self.peer.plugins = mock.Mock(loaded=[])
        self.assertTrue(wait_for(lambda: any(getattr(q, "notify", False) for q in list(self.peer.subscribers))))
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.peer.ingest("a", ev("Stop", last_assistant_message="all done"))
        self.assertTrue(wait_for(lambda: self.hub.notifier.sent))
        time.sleep(0.3)
        self.assertEqual(len(self.hub.notifier.sent), 1)
        self.assertEqual(self.peer.notifier.sent, [("a", "done", "finished: all done")])
        emits = [c for c in self.peer.plugins.emit.call_args_list if c.args[0] == "notify"]
        self.assertTrue(emits)
        self.assertTrue(all(c.kwargs.get("skip") == ("push",) for c in emits))   # others still get it, push doesn't

    def test_a_followed_hub_still_tells_its_peers_events(self):
        """A hub that is itself followed (a gateway in front of it) streams only its own sessions' events: the follower
        drops a peer's pc:NAME, so the hub must notify it itself or it is lost."""
        follower = grovyd.Subscriber(maxlen=10)
        follower.notify = True
        self.hub.subscribers.add(follower)
        self.addCleanup(self.hub.subscribers.discard, follower)
        n = len(self.hub.notifier.sent)
        self.hub._notify("pc:a", "done", "finished")
        self.assertEqual(self.hub.notifier.sent[n:], [("pc:a", "done", "finished")])
        self.assertFalse(any('"notify"' in m for m in follower))

    def test_the_graft_notifies_itself_when_no_hub_follows(self):
        """G-17: the link is down (no ?notify=1 subscriber): the event isn't lost, it is told locally; a browser's
        stream doesn't count as a hub."""
        self.peer.notifier = Recorder()
        self.peer.plugins = mock.Mock(loaded=[])
        for q in list(self.peer.subscribers):
            if getattr(q, "notify", False):
                self.peer.subscribers.discard(q)
        browser = grovyd.Subscriber(maxlen=10)
        self.peer.subscribers.add(browser)
        self.peer._notify("a", "done", "finished")
        self.assertEqual(self.peer.notifier.sent, [("a", "done", "finished")])
        self.peer.plugins.emit.assert_called_with("notify", "a", "done", "finished", skip=())

    def test_offline_then_recovery(self):
        q = self.subscribe()
        self.fwd.stop()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "offline"))
        s = {x["name"]: x for x in self.get("/api/sessions")[1]["sessions"]}["pc:a"]
        self.assertEqual(s["state"], "unknown")     # never "idle" while we can't know
        self.assertFalse(s["accepts_input"])
        self.assertIn("offline", s["activity"])
        code, d = self.get("/api/sessions/pc:a")
        self.assertEqual(code, 502)
        self.assertIn("pc is offline", d["error"])
        self.assertIn("is `grovy peer tunnel` running on pc?", d["error"])
        code, d = self.post("/api/sessions/pc:a/prompts", {"text": "x"})
        self.assertEqual(code, 503)
        self.assertTrue(any(json.loads(m).get("session") is None for m in q))   # phones re-fetch everything
        # while the link is down a permission request opens: after reconnecting the hub notifies it
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        p = self.peer.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        threading.Thread(target=lambda: self.peer.wait_permission(p, b), daemon=True).start()
        self.hub.notifier.sent.clear()
        self.fwd.start()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "online", 15))
        s = {x["name"]: x for x in self.get("/api/sessions")[1]["sessions"]}["pc:a"]
        self.assertEqual(s["state"], "needs_input")
        self.assertEqual(s["pending_permissions"], 1)
        self.assertTrue(wait_for(lambda: ("pc:a", "input") in [x[:2] for x in self.hub.notifier.sent]))
        self.peer.decide(p["id"], "deny")

    def test_stale_refresh_never_shows_offline_peer_as_idle(self):
        """A list fetched just before the link dropped must not bring the sessions back as idle."""
        pc = self.pc()
        with pc.lock:
            gen = pc.gen
        pc._offline("test")
        with pc.lock:
            self.assertNotEqual(gen, pc.gen)
            pc.dirty.add("a")
        pc.wake.set()
        time.sleep(0.3)
        self.assertEqual(pc.listed()[0]["state"], "unknown")

    def test_pages_keep_the_hubs_sandbox(self):
        _, p = self.peer.publish_page("a", "r", "Report", "<!doctype html><p>hi")
        self.assertTrue(wait_for(lambda: any(x["id"] == "pc:" + p["id"] for x in self.get("/api/pages")[1]["pages"])))
        code, d = self.get("/api/sessions/pc:a")
        self.assertIn("pc:" + p["id"], d["pages"])
        page_ev = [e for e in d["events"] if e["type"] == "Page"]
        self.assertTrue(page_ev and page_ev[-1]["data"]["page"] == "pc:" + p["id"])
        code, body, h = self.req(f"/p/pc:{p['id']}?v=1")
        self.assertEqual(code, 200)
        self.assertEqual(h["Content-Security-Policy"], pages.PAGE_CSP)
        self.assertEqual(h["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn(b"<p>hi", body)
        code, r = self.post(f"/api/pages/pc:{p['id']}/share", {"shared": True})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["page"]["share"].startswith("pc:"))
        code, body, h = self.req("/s/" + r["page"]["share"])
        self.assertEqual(code, 200)
        self.assertEqual(h["Content-Security-Policy"], pages.PAGE_CSP)
        self.assertEqual(self.req("/s/pc:" + "0" * 32)[0], 404)
        self.assertEqual(self.post(f"/api/pages/pc:{p['id']}/delete", {})[0], 200)
        self.assertEqual(self.req(f"/p/pc:{p['id']}")[0], 404)

    def test_shared_page_needs_no_login_but_peer_pages_do(self):
        self.httpd.token = "hubtoken-123456"
        try:
            _, p = self.peer.publish_page("a", "r2", "R", "<!doctype html><p>x")
            _, sp = self.peer.share_page(p["id"], True)
            self.assertEqual(self.req(f"/p/pc:{p['id']}")[0], 401)
            self.assertEqual(self.req(f"/api/sessions/pc:a")[0], 401)
            self.assertEqual(self.req(f"/s/pc:{sp['share']}")[0], 200)
        finally:
            self.httpd.token = ""

    def test_upload_streams_to_the_peer(self):
        code, raw, _ = self.req("/api/sessions/pc:a/attachments", raw=b"\x89PNG fake", ctype="application/octet-stream",
                                headers={"X-Filename": "shot%20one.png"})
        r = json.loads(raw)
        self.assertEqual(code, 200, r)
        self.assertEqual(r["size"], 9)
        with open(r["path"], "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG fake")
        self.addCleanup(os.unlink, r["path"])
        sess, fname = r["path"].split("/")[-2:]
        code, body, h = self.req(f"/api/attachments/pc%3A{sess}/{fname}")
        self.assertEqual(code, 200)
        self.assertEqual(h["Content-Security-Policy"], "default-src 'none'")

    def test_plugin_routes_follow_the_session(self):
        code, body, _ = self.req("/api/x/git/graph?session=pc%3Aa")
        self.assertEqual(code, 403)   # a navigation can't reach a peer's plugin either
        code, body, _ = self.req("/api/x/git/graph?session=pc%3Aa", headers={"X-Grovy": "1"})
        self.assertIn(b"pc: plugins", body)   # answered by the peer (its plugins aren't loaded in this test)

    def test_side_question_reaches_the_peer(self):
        asked = []
        self.peer.ask_side = lambda n, q: (asked.append((n, q)) or (200, {"id": "x"}))
        code, d = self.post("/api/sessions/pc:a/side", {"question": "why?"})
        self.assertEqual((code, d), (200, {"id": "x"}))
        self.assertEqual(asked, [("a", "why?")])

    def test_plugin_routes_get_a_longer_timeout_than_the_core_api(self):
        class Slow:
            def handle(self, method, plugin, path, query, body):
                time.sleep(0.8)
                return 200, {"ok": True}
        self.peer.plugins = Slow()
        self.peer.ask_side = lambda n, q: (time.sleep(0.8) or (200, {"ok": True}))
        with mock.patch.object(peers, "REQUEST_TIMEOUT", 0.3), mock.patch.object(peers, "PLUGIN_TIMEOUT", 3):
            code, d = self.post("/api/x/slow/go", {"session": "pc:a"})
            self.assertEqual((code, d), (200, {"ok": True}))
            code, d = self.post("/api/sessions/pc:a/side", {"question": "q"})
            self.assertEqual(code, 502, d)

    def test_a_post_to_an_offline_peer_fails_at_once(self):
        self.fwd.stop()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "offline"))
        t = time.time()
        code, d = self.post("/api/sessions/pc:a/prompts", {"text": "x"})
        self.assertEqual((code, d), (503, {"error": "pc is offline"}))
        self.assertLess(time.time() - t, 2)
        code, body, _ = self.req("/p/pc:" + "a" * 32)
        self.assertEqual(code, 503)
        self.assertIn(b"pc is offline", body)

    def test_problems_with_peers_json_reach_the_page(self):
        self.hub.peers.problems = ["peers.json is readable by others"]
        code, d = self.get("/api/sessions")
        self.assertEqual(d["problems"], ["peers.json is readable by others"])
        with mock.patch.object(self.hub.peers, "peers", {}):   # a refused file leaves no peer at all
            code, d = self.get("/api/sessions")
        self.assertEqual((d["peers"], d["problems"]), ([], ["peers.json is readable by others"]))

    def test_a_stale_peer_is_still_asked(self):
        pc = self.pc()
        with pc.lock:
            pc.state = "stale"   # its stream is up, only the lists fail: an action may still get through
        with mock.patch.object(pc, "call", return_value=(200, {"status": "interrupted"})) as call:
            code, d = self.post("/api/sessions/pc:a/interrupt", {})
        self.assertEqual((code, d), (200, {"status": "interrupted"}))
        self.assertTrue(call.called)

    def test_sdk_settings_and_commands_go_to_the_machine_and_a_sessions_mode_survives_the_rewrite(self):
        pc = self.pc()
        with mock.patch.object(pc, "call", return_value=(200, {"mode": "plan"})) as call:
            self.assertEqual(self.post("/api/sessions/pc:a/settings", {"mode": "plan"}), (200, {"mode": "plan"}))
            self.assertEqual(self.get("/api/sessions/pc:a/settings")[0], 200)
        self.assertEqual([c.args[:3] for c in call.call_args_list][0], ("POST", "/api/sessions/a/settings", {"mode": "plan"}))
        self.assertEqual(call.call_args_list[1].args[:2], ("GET", "/api/sessions/a/settings"))
        s = peers.rewrite_summary("pc", {"name": "a", "state": "idle", "meta": {"mode": "plan", "fast": False}})
        self.assertEqual(s["meta"]["mode"], "plan")
        self.assertIsNone(peers.rewrite_summary("pc", {"name": "a", "meta": {"mode": 5}})["meta"]["mode"])

    def test_a_peers_absolute_context_size_survives_the_rewrite_checked(self):
        m = peers.rewrite_summary("pc", {"name": "a", "meta": {"context": 60, "tokens": 243000, "max": 400000}})["meta"]
        self.assertEqual((m["tokens"], m["max"]), (243000, 400000))
        m = peers.rewrite_summary("pc", {"name": "a", "meta": {"tokens": "x", "max": float("nan")}})["meta"]
        self.assertEqual((m["tokens"], m["max"]), (None, None))
        m = peers.rewrite_summary("pc", {"name": "a", "meta": json.loads('{"tokens": 1' + "0" * 400 + ', "max": 5}')})["meta"]
        self.assertEqual((m["tokens"], m["max"]), (None, 5))
        m = peers.rewrite_summary("pc", {"name": "a", "meta": {"context": 3}})["meta"]   # an older peer sends neither
        self.assertEqual((m["tokens"], m["max"]), (None, None))

    def test_wrong_token_is_a_readable_error(self):
        conf = {"pc": {"socket": self.sock, "token": "wrong-token-123456", "tls": False}}
        peers.write_config(conf, self.conf)
        os.utime(self.conf, ns=(1, 1))
        self.hub.peers.reload()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "offline"))
        self.assertIn("wrong token", self.pc().status()["error"])
        code, d = self.get("/api/sessions/pc:a")
        self.assertEqual(code, 502)
        self.assertIn("grovy peer token", d["error"])

    def test_bad_names_from_a_peer_are_dropped(self):
        pc = self.pc()
        with mock.patch.object(pc, "call", side_effect=[(200, {"sessions": [
                {"name": "../x", "state": "idle"}, {"name": "ok", "state": "weird", "pending_permissions": "9",
                                                    "last_event": 1}]}), (200, {"pages": [{"id": "nope"}]}),
                (404, {})]):   # and no /api/info
            with pc.lock:
                pc.full = True
            pc.wake.set()
            self.assertTrue(wait_for(lambda: [s["name"] for s in pc.listed()] == ["pc:ok"]))
        s = pc.listed()[0]
        self.assertEqual((s["state"], s["pending_permissions"]), ("unknown", 0))
        self.assertEqual(pc.listed_pages(), [])

    def test_removing_a_peer(self):
        peers.write_config({}, self.conf)
        os.utime(self.conf, ns=(2, 2))
        self.hub.peers.reload()
        self.assertFalse(self.hub.peers)
        code, d = self.get("/api/sessions")
        self.assertNotIn("peers", d)
        self.assertEqual([s["name"] for s in d["sessions"]], ["a"])


ECHO = ("def setup(grovy):\n"
        "    grovy.route('GET', 'hello', lambda r: {'where': WHERE, 'query': r.query})\n"
        "    grovy.route('POST', 'echo', lambda r: {'where': WHERE, 'body': r.body})\n")


def install_echo(st, where):
    """A user plugin `echo` on a store that says where it ran (WHERE), to tell the machines apart."""
    folder = tempfile.mkdtemp(dir=TMP)
    with open(os.path.join(folder, "echo.py"), "w") as f:
        f.write(f"WHERE = {where!r}\n" + ECHO)
    st.plugins = plugins.Plugins(st, folder).load()


class TestPluginRouteByMachine(PeerLink):
    """An `X-Grovy-Machine: NAME` header sends a plugin route that names no session to that machine."""

    def setUp(self):
        super().setUp()
        install_echo(self.peer, "pc")
        install_echo(self.hub, "hub")
        self.X = {"X-Grovy": "1", "X-Grovy-Machine": "pc"}

    def hdr(self, name):
        return {"X-Grovy": "1", "X-Grovy-Machine": name}

    def test_get_goes_to_the_machine_asked_for(self):
        code, raw, _ = self.req("/api/x/echo/hello?a=1", headers=self.X)
        self.assertEqual((code, json.loads(raw)), (200, {"where": "pc", "query": {"a": "1"}}))
        code, raw, _ = self.req("/api/x/echo/hello?a=1", headers={"X-Grovy": "1"})   # no machine: the hub's own
        self.assertEqual(json.loads(raw)["where"], "hub")

    def test_post_goes_to_the_machine_asked_for(self):
        code, raw, _ = self.req("/api/x/echo/echo", {"n": 2}, headers=self.X)
        self.assertEqual((code, json.loads(raw)), (200, {"where": "pc", "body": {"n": 2}}))
        code, raw, _ = self.req("/api/x/echo/echo", {"n": 2}, headers={"X-Grovy": "1"})
        self.assertEqual(json.loads(raw)["where"], "hub")

    def test_a_plugins_own_peer_param_passes_through_untouched_locally_and_on_a_peer(self):
        for hdrs, where in (({"X-Grovy": "1"}, "hub"), (self.X, "pc")):
            code, raw, _ = self.req("/api/x/echo/hello?peer=alice", headers=hdrs)
            self.assertEqual((code, json.loads(raw)), (200, {"where": where, "query": {"peer": "alice"}}))
            code, raw, _ = self.req("/api/x/echo/echo", {"peer": "alice"}, headers=hdrs)
            self.assertEqual((code, json.loads(raw)), (200, {"where": where, "body": {"peer": "alice"}}))

    def test_a_session_of_that_machine_may_come_with_or_without_the_prefix(self):
        code, raw, _ = self.req("/api/x/echo/hello?session=pc:a", headers=self.X)
        self.assertEqual(json.loads(raw)["query"], {"session": "a"})
        code, raw, _ = self.req("/api/x/echo/hello?session=a", headers=self.X)
        self.assertEqual(json.loads(raw)["query"], {"session": "a"})
        code, raw, _ = self.req("/api/x/echo/echo", {"session": "pc:a"}, headers=self.X)
        self.assertEqual(json.loads(raw)["body"], {"session": "a"})

    def test_get_needs_the_x_grovy_header(self):
        self.assertEqual(self.req("/api/x/echo/hello", headers={"X-Grovy-Machine": "pc"})[0], 403)

    def test_an_unknown_machine_is_a_404_and_a_conflict_a_400(self):
        for code, raw, _ in (self.req("/api/x/echo/hello", headers=self.hdr("nope")),
                             self.req("/api/x/echo/echo", {}, headers=self.hdr("nope"))):
            self.assertEqual(code, 404)
            self.assertIn("no machine named 'nope'", json.loads(raw)["error"])
        self.assertEqual(self.req("/api/x/echo/hello?session=pc:a", headers=self.hdr("pd"))[0], 404)   # unknown first
        p = peers.Peer("pd", {"socket": self.sock, "token": PEER_TOKEN, "tls": False}, None)
        self.hub.peers.peers["pd"] = p
        self.addCleanup(self.hub.peers.peers.pop, "pd", None)
        self.assertEqual(self.req("/api/x/echo/hello?session=pc:a", headers=self.hdr("pd"))[0], 400)
        self.assertEqual(self.req("/api/x/echo/echo", {"session": "pc:a"}, headers=self.hdr("pd"))[0], 400)

    def test_a_machine_header_a_hub_cannot_proxy_is_refused_not_run_here(self):
        with mock.patch.object(self.hub, "peers", None):
            code, raw, _ = self.req("/api/x/echo/hello", headers=self.X)
            self.assertEqual(code, 404)
            code, raw, _ = self.req("/api/x/echo/echo", {}, headers=self.X)
            self.assertEqual(code, 404)

    def test_a_machine_without_the_plugin_says_so_with_a_code_that_survives_the_proxy(self):
        code, raw, _ = self.req("/api/x/nope/hello", headers=self.X)
        self.assertEqual((code, json.loads(raw)["code"]), (404, "no-plugin"))
        self.assertTrue(json.loads(raw)["error"].startswith("pc: "))
        code, raw, _ = self.req("/api/x/echo/missing", headers=self.X)   # a missing route is not a missing plugin
        self.assertEqual(code, 404)
        self.assertNotIn("code", json.loads(raw))


class TestWorktreesThroughPeer(PeerLink):
    """The worktrees plugin runs on the machine with the repository; the hub only routes (`X-Grovy-Machine`)."""

    def setUp(self):
        super().setUp()
        self.X = {"X-Grovy": "1"}
        self.repo = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.cfg = tempfile.mkdtemp(dir=TMP)
        env = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="a@x", GIT_COMMITTER_NAME="Ada", GIT_COMMITTER_EMAIL="a@x")
        self.git = lambda *a, cwd=None: subprocess.run(["git", *a], cwd=cwd or self.repo, env=env, check=True,
                                                        capture_output=True, text=True).stdout.strip()
        self.git("init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("one\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "First")
        self.life.trusted_projects.return_value = [self.repo]
        p = mock.patch.object(core, "config_dir", lambda: self.cfg)
        p.start()
        self.addCleanup(p.stop)
        self.peer.plugins = plugins.Plugins(self.peer, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()

    def wt(self, route, body=None):
        if body is None:
            code, raw, _ = self.req(f"/api/x/worktrees/{route}", headers=dict(self.X, **{"X-Grovy-Machine": "pc"}))
        else:
            code, raw, _ = self.req(f"/api/x/worktrees/{route}", body, headers=dict(self.X, **{"X-Grovy-Machine": "pc"}))
        return code, json.loads(raw)

    def test_list_create_and_remove_run_on_the_graft(self):
        code, info = self.wt("list?path=" + urllib.parse.quote(self.repo))
        self.assertEqual(code, 200, info)
        self.assertEqual((info["repo"], info["worktrees"]), (self.repo, []))
        code, made = self.wt("create", {"path": self.repo, "name": "feat"})
        self.assertEqual(code, 200, made)
        self.assertTrue(os.path.isdir(made["path"]))   # made on the graft's disk
        code, info = self.wt("list?path=" + urllib.parse.quote(self.repo))
        self.assertEqual([w["name"] for w in info["worktrees"]], ["feat"])
        code, c = self.wt("remove", {"path": made["path"], "check": True})
        self.assertEqual((code, c["sessions"], c["branch"]), (200, [], "feat"))
        code, r = self.wt("remove", {"path": made["path"], "confirm": c["risks"], "seen": c["seen"]})
        self.assertEqual(code, 200, r)
        self.assertFalse(os.path.exists(made["path"]))

    def test_check_then_confirm_is_enforced_by_the_graft(self):
        made = self.wt("create", {"path": self.repo, "name": "feat"})[1]
        with open(os.path.join(made["path"], "new.txt"), "w") as f:
            f.write("x")
        c = self.wt("remove", {"path": made["path"], "check": True})[1]
        self.assertEqual(c["risks"], {"uncommitted": 1})
        code, err = self.wt("remove", {"path": made["path"], "confirm": {}, "seen": c["seen"]})   # not what was shown
        self.assertEqual(code, 409)
        self.assertTrue(os.path.exists(made["path"]))
        self.assertEqual(self.wt("remove", {"path": made["path"], "confirm": c["risks"], "seen": c["seen"]})[0], 200)

    def test_a_running_session_on_the_graft_refuses_the_removal_and_is_named_as_the_graft_knows_it(self):
        made = self.wt("create", {"path": self.repo, "name": "feat"})[1]
        self.peer.ingest("a", ev("SessionStart", source="startup", cwd=made["path"]))
        c = self.wt("remove", {"path": made["path"], "check": True})[1]
        self.assertEqual(c["sessions"], ["a"])   # the page prefixes pc: itself
        code, err = self.wt("remove", {"path": made["path"], "confirm": c["risks"], "seen": c["seen"]})
        self.assertEqual(code, 409)
        self.assertIn("a session is running in it", err["error"])   # (the proxy passes the message, not the extras: the page doesn't use them)
        self.assertTrue(os.path.exists(made["path"]))

    def test_projects_main_hides_a_grafts_linked_worktrees_only_when_asked(self):
        made = self.wt("create", {"path": self.repo, "name": "feat"})[1]
        self.life.trusted_projects.return_value = [self.repo, made["path"]]
        paths = lambda q: [p["path"] for p in self.get("/api/projects" + q)[1]["projects"]]
        self.assertEqual(paths("?peer=pc&main=1"), [self.repo])
        self.assertEqual(paths("?peer=pc"), [self.repo, made["path"]])

    def test_a_graft_without_the_plugin_answers_no_plugin(self):
        self.peer.plugins = plugins.Plugins(self.peer, "/nonexistent", builtin="/nonexistent").load()
        code, err = self.wt("list?path=" + urllib.parse.quote(self.repo))
        self.assertEqual((code, err["code"]), (404, "no-plugin"))


class TestInfo(PeerLink):
    """/api/info and the hub's copy of a peer's (version, api, plugins, skew)."""
    X = {"X-Grovy": "1"}

    def resync(self):
        self.pc().full = True
        self.pc()._refresh()

    def test_a_normal_daemon_answers_with_names_and_booleans(self):
        install_echo(self.hub, "hub")
        code, res = self.get("/api/info", headers=self.X)
        self.assertEqual(code, 200)
        self.assertEqual((res["api"], res["role"]), (1, "trunk"))
        self.assertEqual(res["version"], core.version())
        self.assertEqual(res["plugins"], [{"name": "echo", "builtin": False}])
        self.assertIn({"name": "machines", "on": True}, res["extensions"])
        self.assertIsInstance(res["terminal"], bool)
        self.assertEqual(res["features"], ["sdk-settings", "sdk-sessions"])
        self.assertEqual(self.req("/api/info")[0], 403)   # like the other API reads: X-Grovy

    def test_the_hub_learns_the_peers_info(self):
        install_echo(self.peer, "pc")
        self.resync()
        st = self.pc().status()
        self.assertEqual((st["api"], st["version"], st["skew"]), (1, core.version(), False))
        peers_ = self.get("/api/sessions")[1]["peers"]
        self.assertEqual(peers_[0]["plugins"], ["echo"])
        self.assertEqual(peers_[0]["features"], ["sdk-settings", "sdk-sessions"])   # the page gates the pickers (and New session's SDK choice) on it

    def test_an_older_peer_without_info_is_api_0_and_still_works(self):
        real = peers.Peer.call

        def call(p, method, path, *a, **k):
            return (404, {"error": "not found"}) if path == "/api/info" else real(p, method, path, *a, **k)
        with mock.patch.object(peers.Peer, "call", call):
            self.pc().info = None
            self.resync()
            st = self.pc().status()
        self.assertEqual((st["api"], st["version"], st["state"], st["skew"]), (0, None, "online", True))

    def test_info_read_while_the_peers_plugins_load_is_asked_again(self):
        install_echo(self.peer, "pc")
        self.pc().info = {"api": 1, "version": core.version(), "plugins": [], "plugins_loading": True}
        self.pc().dirty = {"a"}   # a hint for one session, not a full resync: asked again since they were loading
        self.pc()._refresh()
        self.assertEqual(self.pc().status()["plugins"], ["echo"])

    def test_a_different_version_is_skew(self):
        self.pc().info = {"api": 1, "version": "v0.0.1", "plugins": []}
        st = self.pc().status()
        self.assertEqual((st["version"], st["skew"]), ("v0.0.1", True))
        self.pc().info = {"api": 1, "version": core.version(), "plugins": []}
        self.assertFalse(self.pc().status()["skew"])

    def test_a_hostile_info_never_breaks_the_list(self):
        for bad in ({"api": 1, "plugins": 5, "version": 7}, {"api": 1, "plugins": "x", "version": "a" * 9999},
                    {"api": True, "plugins": [{"name": "../x"}]}):
            with mock.patch.object(self.pc(), "call", return_value=(200, bad)):
                self.pc().info = self.pc()._learn()
            st = self.pc().status()
            self.assertIsNone(st["version"])
            self.assertIn(st["plugins"], ([], None))
            self.assertEqual(self.get("/api/sessions")[0], 200)

    def test_a_peers_features_are_only_short_names(self):
        for feats, want in ((["sdk-settings", "../x", 5, "A" * 99], ["sdk-settings"]), ("x", []), (None, [])):
            with mock.patch.object(self.pc(), "call", return_value=(200, {"api": 1, "features": feats})):
                self.pc().info = self.pc()._learn()
            self.assertEqual(self.pc().status()["features"], want)

    def test_plugins_are_unknown_until_read(self):
        for i in (None, {"api": 0}, {"api": 1, "plugins": ["git"], "plugins_loading": True}):
            self.pc().info = i
            self.assertIsNone(self.pc().status()["plugins"])

    def test_peer_ls_shows_the_version(self):
        live = {"peers": [{"name": "pc", "state": "online", "version": "v1.2.3", "api": 1, "skew": True}]}
        out = io.StringIO()
        with mock.patch.object(peers, "read_config", lambda: ({"pc": {"socket": "/s"}}, [])), \
                mock.patch.object(tunnel, "_sock_request", lambda msg: live), mock.patch("sys.stdout", out):
            tunnel.cmd_ls(None)
        self.assertEqual(out.getvalue(), "pc\t/s\tonline, v1.2.3 (differs from this trunk)\n")


class TestHeadlessPeer(PeerLink):
    """The peer runs as a headless graft (both daemons are this process, so the hub is refused its page too: the
    hub is only asked for API routes here). Everything the hub's phone page needs still works through it."""

    def setUp(self):
        for name in ("HEADLESS", "GRAFT"):
            p = mock.patch.object(grovyd, name, True)
            p.start()
            self.addCleanup(p.stop)
        super().setUp()
        install_echo(self.peer, "pc")

    def test_everything_the_hub_needs_still_works(self):
        names = {s["name"] for s in self.get("/api/sessions")[1]["sessions"]}
        self.assertIn("pc:a", names)
        code, raw, _ = self.req("/api/x/echo/hello", headers={"X-Grovy": "1", "X-Grovy-Machine": "pc"})
        self.assertEqual((code, json.loads(raw)["where"]), (200, "pc"))
        _, p = self.peer.publish_page("a", "r", "Report", "<!doctype html><p>hi")
        self.assertEqual(self.req(f"/p/pc:{p['id']}")[0], 200)
        _, sp = self.peer.share_page(p["id"], True)
        self.assertEqual(self.req(f"/s/pc:{sp['share']}")[0], 200)   # pre-login, proxied with the Bearer token
        r = urllib.request.Request(f"http://127.0.0.1:{self.phttpd.server_address[1]}/api/info",
                                   headers={"Authorization": "Bearer " + PEER_TOKEN, "X-Grovy": "1"})
        with urllib.request.urlopen(r, timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["role"], "graft")
        self.assertEqual(self.get("/api/config?peer=pc", headers={"X-Grovy": "1"})[0], 200)

    def test_the_graft_itself_refuses_its_page(self):
        r = urllib.request.Request(f"http://127.0.0.1:{self.phttpd.server_address[1]}/")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(e.exception.code, 403)


class TestConfigThroughPeer(PeerLink):
    """/api/config and /api/model by machine: validated on the peer, which keeps the setting; and a peer= that nothing
    proxied is refused instead of running on the hub."""
    X = {"X-Grovy": "1"}

    def setUp(self):
        super().setUp()
        self.calls = []
        real = peers.Peer.call

        def call(p, method, path, body=None, *a, **k):
            self.calls.append((method, path, body))
            return real(p, method, path, body, *a, **k)
        m = mock.patch.object(peers.Peer, "call", call)
        m.start()
        self.addCleanup(m.stop)
        self.state = tempfile.mkdtemp(dir=TMP)
        e = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.state})   # both daemons are this process: one state dir
        e.start()
        self.addCleanup(e.stop)

    def test_the_document_comes_from_the_peer_and_a_change_lands_there(self):
        code, doc = self.get("/api/config?peer=pc", headers=self.X)
        self.assertEqual(code, 200)
        self.assertEqual({s["key"] for s in doc["settings"]}, {"idle.on", "idle.minutes", "model.default"})
        self.assertIn(("GET", "/api/config", None), self.calls)   # peer= is not passed on
        code, raw, _ = self.req("/api/config", {"peer": "pc", "values": {"idle.on": True, "idle.minutes": 7}}, headers=self.X)
        self.assertEqual(code, 200)
        self.assertEqual({s["key"]: s["value"] for s in json.loads(raw)["settings"]}["idle.minutes"], 7)
        self.assertIn(("POST", "/api/config", {"values": {"idle.on": True, "idle.minutes": 7}}), self.calls)
        self.assertNotIn("idle", appearance.extensions_off())
        with open(os.path.join(self.state, "plugins", "idle", "config.json")) as f:
            self.assertEqual(json.load(f), {"minutes": 7})

    def test_the_peers_validation_answers_with_its_name(self):
        for body in ({"key": "idle.minutes", "value": 0}, {"key": "terminal", "value": True}):
            code, raw, _ = self.req("/api/config", dict(body, peer="pc"), headers=self.X)
            self.assertEqual(code, 400)
            self.assertTrue(json.loads(raw)["error"].startswith("pc: "))

    def test_without_a_machine_it_is_the_hubs_own(self):
        self.get("/api/config", headers=self.X)
        self.assertNotIn("/api/config", [c[1] for c in self.calls])
        self.assertEqual(self.req("/api/config")[0], 403)   # X-Grovy, like /api/info

    def test_a_machines_settings_need_x_grovy_too(self):   # the peer gets it from the hub: the hub must check it
        self.assertEqual(self.req("/api/config?peer=pc")[0], 403)
        self.assertNotIn("/api/config", [c[1] for c in self.calls])

    def test_an_unknown_machine_is_a_404_and_an_older_peer_is_too(self):
        self.assertEqual(self.req("/api/config?peer=nope", headers=self.X)[0], 404)
        self.assertEqual(self.req("/api/config", {"peer": "nope", "key": "idle.on", "value": True}, headers=self.X)[0], 404)
        real = peers.Peer.call
        with mock.patch.object(peers.Peer, "call", lambda p, m, path, *a, **k: (404, {"error": "not found"})
                               if path == "/api/config" else real(p, m, path, *a, **k)):
            code, raw, _ = self.req("/api/config?peer=pc", headers=self.X)
        self.assertEqual((code, json.loads(raw)["error"]), (404, "pc: not found"))

    def test_the_model_choices_and_default_are_the_peers(self):
        code, res = self.get("/api/model?peer=pc")
        self.assertEqual((code, res["model"]), (200, None))
        self.assertTrue(res["choices"])
        code, res = self.post("/api/model", {"peer": "pc", "model": "claude-haiku-5-5"})
        self.assertEqual((code, res["model"]), (200, "claude-haiku-5-5"))
        self.assertIn(("POST", "/api/model", {"model": "claude-haiku-5-5"}), self.calls)
        self.assertEqual(self.get("/api/model?peer=nope")[0], 404)
        self.assertEqual(self.post("/api/model", {"peer": "pc", "model": "-x"})[0], 400)

    def test_a_peer_nothing_proxied_is_never_run_on_the_hub(self):
        """Any route, not a list of them: the generic check in the dispatch."""
        for path in ("/api/sessions?peer=pc", "/api/pages?peer=pc", "/api/update?peer=pc", "/api/permissions?peer=nope"):
            code, raw, _ = self.req(path, headers=self.X)
            self.assertEqual(code, 404, path)
            self.assertIn("no machine named" if "nope" in path else "can't be sent to another machine (pc)",
                          json.loads(raw)["error"])
        for path, body in (("/api/extensions", {"name": "git", "on": False}), ("/api/theme", {"theme": None}),
                           ("/api/restart", {}), ("/api/sessions/a/interrupt", {})):
            code, raw, _ = self.req(path, dict(body, peer="pc"), headers=self.X)
            self.assertEqual(code, 404, path)
            self.assertIn("can't be sent to another machine (pc)", json.loads(raw)["error"])
        self.assertNotIn("git", appearance.extensions_off())
        kept, self.hub.peers = self.hub.peers, None   # no peers at all: the same refusal
        try:
            self.assertEqual(self.req("/api/projects?peer=pc", headers=self.X)[0], 404)
            self.assertEqual(self.req("/api/extensions", {"name": "git", "on": False, "peer": "pc"})[0], 404)
        finally:
            self.hub.peers = kept


class TestIssuesThroughPeer(PeerLink):
    """New issue, New project and Report by machine (peer=): the peer makes the session, the hub shows it as pc:NAME;
    uploads without a session yet go to the machine they name; nothing named a machine is ever run on the hub."""
    X = {"X-Grovy": "1"}

    def setUp(self):
        super().setUp()
        self.dev = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        e = mock.patch.dict(os.environ, {"GROVY_PROJECTS_DIR": self.dev})
        e.start()
        self.addCleanup(e.stop)
        self.calls = []
        real = peers.Peer.call

        def call(p, method, path, body=None, *a, **k):
            self.calls.append((method, path, body, k.get("timeout") or (a[1] if len(a) > 1 else None)))
            return real(p, method, path, body, *a, **k)
        m = mock.patch.object(peers.Peer, "call", call)
        m.start()
        self.addCleanup(m.stop)

    def test_the_peers_projects_and_projects_folder_are_listed(self):
        with mock.patch.object(store.Store, "issue_projects", lambda s: (200, [{"path": "/x", "base": "main", "recent": 0}])):
            code, d = self.get("/api/issues/projects?peer=pc", headers=self.X)
        self.assertEqual((code, d["projects"][0]["path"]), (200, "/x"))
        self.assertIn(("GET", "/api/issues/projects", None, None), self.calls)   # peer= is not passed on
        code, d = self.get("/api/projects/new?peer=pc", headers=self.X)
        self.assertEqual((code, d), (200, {"dir": self.dev}))
        self.assertEqual(self.get("/api/issues/projects?peer=nope", headers=self.X)[0], 404)

    def test_a_new_issue_is_made_on_the_peer_and_named_there(self):
        made = []
        self.peer.create_issue = lambda folder, text, ask=False, **k: made.append((folder, text, ask)) or (200, {"name": "issue-fix", "queued": True})
        code, r = self.post("/api/issues", {"peer": "pc", "path": "/x", "text": "fix it", "ask": True})
        self.assertEqual((code, r), (200, {"name": "pc:issue-fix", "queued": True}))
        self.assertEqual(made, [("/x", "fix it", True)])
        self.assertNotIn("peer", self.calls[-1][2])
        self.assertEqual(self.post("/api/issues", {"peer": "nope", "path": "/x", "text": "x"})[0], 404)
        self.peer.create_issue = lambda *a, **k: (409, "too many issues with this name")
        code, r = self.post("/api/issues", {"peer": "pc", "path": "/x", "text": "fix it"})
        self.assertEqual((code, r["error"]), (409, "pc: too many issues with this name"))
        self.peer.create_issue = lambda *a, **k: (200, {"name": "../x"})   # a hostile answer
        self.assertEqual(self.post("/api/issues", {"peer": "pc", "path": "/x", "text": "fix it"})[0], 502)

    def test_without_a_machine_an_issue_is_the_hubs_own(self):
        with mock.patch.object(store.Store, "create_issue", lambda *a, **k: (200, {"name": "issue-here", "queued": False})):
            self.assertEqual(self.post("/api/issues", {"path": "/x", "text": "fix it"})[1]["name"], "issue-here")
        self.assertEqual(self.calls, [])

    def test_issue_and_report_uploads_go_to_the_named_machine(self):
        for path, body in (("/api/issues/attachments", b"hello"), ("/api/report/screenshot", b"\x89PNG\r\n\x1a\n....")):
            code, raw, _ = self.req(path + "?peer=pc", raw=body, ctype="application/octet-stream",
                                    headers={"X-Filename": "a%20b.png"})
            r = json.loads(raw)
            self.assertEqual((code, r["size"]), (200, len(body)), r)
            with open(r["path"], "rb") as f:
                self.assertEqual(f.read(), body)
            self.addCleanup(os.unlink, r["path"])
        code, raw, _ = self.req("/api/issues/attachments?peer=nope", raw=b"x", ctype="application/octet-stream")
        self.assertEqual(code, 404)
        code, raw, _ = self.req("/api/issues/attachments?peer=pc", raw=b"x", ctype="text/plain")
        self.assertEqual(code, 415)
        with mock.patch.object(peers.Peer, "upload", side_effect=AssertionError("proxied")):
            self.assertEqual(self.req("/api/issues/attachments", raw=b"x", ctype="application/octet-stream")[0], 200)   # the hub's own
        kept, self.hub.peers = self.hub.peers, None   # no peers: never staged here instead
        try:
            self.assertEqual(self.req("/api/issues/attachments?peer=pc", raw=b"x", ctype="application/octet-stream")[0], 404)
            self.assertEqual(self.req("/api/report/screenshot?peer=pc", raw=b"x", ctype="application/octet-stream")[0], 404)
        finally:
            self.hub.peers = kept

    def test_the_report_screenshot_shows_through_the_hub(self):
        code, raw, _ = self.req("/api/report/screenshot?peer=pc", raw=b"\x89PNG\r\n\x1a\n" + b"0" * 8,
                                ctype="application/octet-stream")
        r = json.loads(raw)
        self.addCleanup(os.unlink, r["path"])
        fname = r["path"].split("/")[-1]
        self.assertEqual(r["path"].split("/")[-2], ".report")
        code, body, h = self.req(f"/api/attachments/pc%3A.report/{fname}")
        self.assertEqual((code, h["Content-Type"]), (200, "image/png"))

    def test_a_new_project_is_made_started_and_discarded_on_the_peer(self):
        code, made = self.post("/api/projects/new", {"peer": "pc", "kind": "blank", "name": "fresh"})
        self.assertEqual((code, made["path"]), (200, os.path.join(self.dev, "fresh")))
        self.assertEqual(self.calls[-1][3], peers.CLONE_TIMEOUT)   # a clone may take minutes there
        self.assertTrue(os.path.isdir(os.path.join(made["path"], ".git")))
        self.peer.start_project = lambda path, token, text="", ask=False, trust=False: (200, {"name": "fresh", "queued": True})
        code, r = self.post("/api/projects/start", {"peer": "pc", "path": made["path"], "token": made["token"]})
        self.assertEqual((code, r["name"]), (200, "pc:fresh"))
        code, again = self.post("/api/projects/new", {"peer": "pc", "kind": "blank", "name": "second"})
        code, r = self.post("/api/projects/discard", {"peer": "pc", "path": again["path"], "token": "wrong"})
        self.assertEqual(code, 404)
        code, r = self.post("/api/projects/discard", {"peer": "pc", "path": again["path"], "token": again["token"]})
        self.assertEqual((code, r), (200, {"message": "deleted"}))
        self.assertFalse(os.path.lexists(again["path"]))
        self.assertEqual(self.post("/api/projects/new", {"peer": "nope", "kind": "blank", "name": "x"})[0], 404)

    def test_a_report_runs_on_the_chosen_machine_even_when_that_one_is_grafted(self):
        """The graft refuses a report from its own page (its repo isn't the trunk's); sent by the trunk's page, the
        user chose it, so only the repo checks remain (here the grovy repo isn't trusted there: a clear error)."""
        with mock.patch.object(remote, "trunk_host", lambda: "the-trunk"):
            code, r = self.post("/api/report", {"note": "x"})   # the hub's own run (no peer): graft refusal
            self.assertEqual(code, 409)
            self.assertIn("pick this machine", r["error"])
            code, r = self.post("/api/report", {"peer": "pc", "note": "the button is off"})
        self.assertEqual(code, 409)
        self.assertNotIn("grafted", r["error"])
        self.assertTrue(r["error"].startswith("pc: "), r)
        self.assertIn(self.calls[-1][2].get("routed"), (True,))
        made = []
        self.peer.report_grovy_issue = lambda note, ctx="", ask=False, routed=False: made.append((note, routed)) or (200, {"name": "issue-r", "queued": True})
        code, r = self.post("/api/report", {"peer": "pc", "note": "n", "context": "c"})
        self.assertEqual((code, r["name"], made), (200, "pc:issue-r", [("n", True)]))
        made.clear()   # a page on the graft itself can't claim it came through a hub: only the hub's Bearer request can
        base = f"http://127.0.0.1:{self.phttpd.server_address[1]}"
        for auth, want in (({"Cookie": f"grovy_token={PEER_TOKEN}"}, False), ({"Authorization": f"Bearer {PEER_TOKEN}"}, True)):
            r = urllib.request.Request(base + "/api/report", data=json.dumps({"note": "m", "routed": True}).encode(),
                                       headers={"Content-Type": "application/json", **auth}, method="POST")
            urllib.request.urlopen(r, timeout=10).close()
            self.assertEqual(made[-1], ("m", want), auth)


class TestMachinesPage(unittest.TestCase):
    def test_machines_list_and_sheet(self):
        """tests/machines_check.js: extensions/machines.js in plain node with a fake grovy."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        r = subprocess.run(["node", os.path.join(base.ROOT, "tests", "machines_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class TestRewindThroughPeer(PeerLink):
    """Rewind on a session of another machine (or behind a gateway): the hub sends the plugin POST on with `session`
    rewritten to the peer's own name; the peer's plugin and transcript do the work and it answers with a local name."""

    def test_fork_runs_on_the_machine_that_has_the_conversation(self):
        tdir = tempfile.mkdtemp(dir=TMP)
        src = os.path.join(tdir, "old.jsonl")
        recs = [{"type": "user", "uuid": "u1", "timestamp": "2026-01-01T10:00:00.000Z", "sessionId": "old",
                 "message": {"role": "user", "content": "hello"}},
                {"type": "assistant", "uuid": "a1", "timestamp": "2026-01-01T10:00:01.000Z", "sessionId": "old",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}},
                {"type": "user", "uuid": "u2", "timestamp": "2026-01-01T10:05:00.000Z", "sessionId": "old",
                 "message": {"role": "user", "content": "second"}}]
        with open(src, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in recs))
        with open(src) as f:
            before = f.read()
        self.peer.ingest("a", ev("SessionStart", source="startup", cwd="/x", transcript_path=src))
        self.life.conversations.side_effect = lambda path: [{"id": n[:-6]} for n in os.listdir(tdir)]
        self.life.live_conversations.return_value = set()
        builtin = tempfile.mkdtemp(dir=TMP)
        os.symlink(os.path.join(base.ROOT, "plugins", "rewind.py"), os.path.join(builtin, "rewind.py"))
        self.peer.plugins = plugins.Plugins(self.peer, tempfile.mkdtemp(dir=TMP), builtin=builtin).load()
        ts = 1767261900.0   # 2026-01-01T10:05:00Z
        code, raw, _ = self.req("/api/x/rewind/fork", {"session": "pc:a", "prompt": "second", "ts": ts},
                                headers={"X-Grovy": "1"})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw), {"name": "a-rw", "text": "second"})   # the peer's own name, not pc:a-rw
        name, folder, extra = self.life.start.call_args.args
        self.assertEqual((name, folder), ("a-rw", "/x"))
        sid = extra[extra.index("--resume") + 1]
        with open(os.path.join(tdir, sid + ".jsonl")) as f:   # the copy is on the peer: the messages before "second"
            self.assertEqual([json.loads(x)["uuid"] for x in f], ["u1", "a1"])
        with open(src) as f:
            self.assertEqual(f.read(), before)   # the original is untouched


class TestRemoteCli(PeerLink):
    """`grovy attach/logs/ls pc:NAME` on the trunk: straight to the graft's grovy through its socket. The terminal
    is real: a tmux session on a private server, relayed by the graft's grovyd, driven from a pseudo-terminal."""

    def setUp(self):
        super().setUp()
        TestRemoteCli.n = getattr(TestRemoteCli, "n", 0) + 1
        self.tsock = f"grovy-term-{os.getpid()}-{TestRemoteCli.n}"   # one server per test: kill-server is async
        real_tmux = tmuxctl.tmux
        for p in (mock.patch.object(terminal, "TMUX", ["tmux", "-L", self.tsock]),
                  mock.patch.object(tmuxctl, "tmux_alive", lambda n: n == "t1"),
                  mock.patch.object(tmuxctl, "tmux", lambda *a, **k: real_tmux("-L", self.tsock, *a, **k)),
                  mock.patch.object(peers, "config_path", lambda: self.conf)):
            p.start()
            self.addCleanup(p.stop)
        subprocess.run(["tmux", "-L", self.tsock, "-f", "/dev/null", "new-session", "-d", "-s", "grovy-t1", "-x", "80",
                        "-y", "24", "cat"], check=True)
        self.addCleanup(subprocess.run, ["tmux", "-L", self.tsock, "kill-server"], capture_output=True)
        self.peerc = peers.Peer("pc", {"socket": self.sock, "token": PEER_TOKEN, "tls": False}, None)

    def attach_in_pty(self, keys, until, env_on=True, name="t1"):
        """Run terminal.attach in a child on a pseudo-terminal; send `keys` once `until` shows; return the output.
        The graft's server runs here, in the parent: GROVY_TERMINAL is set for it, for the whole call."""
        import pty
        env = mock.patch.dict(os.environ, {"GROVY_TERMINAL": "on" if env_on else "off"})
        env.start()
        self.addCleanup(env.stop)
        pid, fd = pty.fork()
        if pid == 0:
            code = 1
            try:
                code = terminal.attach(self.peerc, name)
            except Exception as e:
                os.write(2, f"ERR {e}\n".encode())
            os._exit(code)
        out, sent, end = b"", False, time.time() + 15
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                out += data
            if not sent and until in out:
                for k in keys:
                    os.write(fd, k)
                    time.sleep(0.3)
                sent = True
        done, status = os.waitpid(pid, os.WNOHANG)
        if not done:   # still attached at the deadline: a failure, never a hang
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
        os.close(fd)
        return out, os.waitstatus_to_exitcode(status)

    def test_attach_types_and_detaches(self):
        out, code = self.attach_in_pty([b"hello-from-trunk\r", b"\x02d"], b"")
        self.assertIn(b"hello-from-trunk", out)
        self.assertEqual(code, 0, out[-400:])
        shown = tmuxctl.tmux("capture-pane", "-p", "-t", "=grovy-t1:").stdout
        self.assertIn("hello-from-trunk", shown)          # it reached the session itself

    def test_shell_opens_a_login_shell_in_its_own_tmux_session_and_rejoins_it(self):
        # sent at once (no wait for a prompt: whatever yours looks like); the pty keeps it until the shell reads it.
        # A bare shell: a real login shell's startup files (e.g. mise's "trust this config?" question, asked because
        # the sandbox hides its trust state) can read the typed line instead of the shell. Not a login shell either:
        # tmux starts default-shell as one, and even /bin/sh would then read the real ~/.profile.
        tmuxctl.tmux("set-option", "-g", "default-shell", "/bin/sh")
        tmuxctl.tmux("set-option", "-g", "default-command", "exec /bin/sh")
        out, code = self.attach_in_pty([b"echo shell-$((6*7))\r", b"\x02d"], b"", name=None)
        self.assertEqual(code, 0, out[-400:])
        self.assertTrue(wait_for(lambda: "shell-42" in tmuxctl.tmux(   # the shell ran it, and it's still there
            "capture-pane", "-p", "-t", "=" + terminal.SHELL_SESSION + ":").stdout))
        out, code = self.attach_in_pty([b"\x02d"], b"shell-42", name=None)   # the next one joins it
        self.assertEqual(code, 0, out[-400:])
        self.assertIn(b"shell-42", out)
        self.assertNotIn(terminal.SHELL_SESSION, tmuxctl.tmux_managed() if hasattr(tmuxctl, "tmux_managed") else [])

    def test_shell_is_refused_unless_the_graft_allows_it(self):
        out, code = self.attach_in_pty([], b"", env_on=False, name=None)
        self.assertNotEqual(code, 0)
        self.assertIn(b"the terminal is off on this computer", out)
        with mock.patch.dict(os.environ, {"GROVY_TERMINAL": "on"}):
            code, obj = self.peerc.call("POST", "/api/shell", {})   # no Upgrade: a browser can't
        self.assertEqual(code, 400)

    def test_shell_on_the_trunk_is_ssh_into_tmux(self):
        with mock.patch.object(remote, "trunk_host", lambda: "me@hub"), mock.patch.object(os, "execvp") as ex, \
                mock.patch.object(peers, "read_config", lambda: ({}, [])):
            remote.cmd_shell(types.SimpleNamespace(machine="trunk"))
        argv = ex.call_args[0][1]
        self.assertEqual(argv[:2], ["ssh", "-t"])
        self.assertIn("RemoteCommand=none", argv)
        self.assertEqual(argv[-2:], ["me@hub", f"exec tmux new-session -A -s {terminal.SHELL_SESSION}"])
        with mock.patch.object(remote, "trunk_host", lambda: None), mock.patch.object(peers, "read_config",
                                                                                       lambda: ({}, [])):
            with self.assertRaises(SystemExit):
                remote.cmd_shell(types.SimpleNamespace(machine=None))

    def test_attach_is_refused_unless_the_graft_allows_it(self):
        out, code = self.attach_in_pty([], b"", env_on=False)
        self.assertNotEqual(code, 0)
        self.assertIn(b"the terminal is off on this computer", out)

    def test_a_browser_cant_open_a_terminal(self):
        """Without the Upgrade header (which fetch() can't send) the endpoint refuses."""
        with mock.patch.dict(os.environ, {"GROVY_TERMINAL": "on"}):
            code, obj = self.peerc.call("POST", "/api/sessions/t1/terminal", {})
        self.assertEqual(code, 400)

    def test_logs_and_ls_through_the_socket(self):
        tmuxctl.tmux("send-keys", "-t", "=grovy-t1:", "visible-line", "Enter")
        time.sleep(0.3)
        code, obj = self.peerc.call("GET", "/api/sessions/t1/screen?lines=50")
        self.assertEqual(code, 200)
        self.assertIn("visible-line", obj["text"])
        rows, notes = remote.peer_lines()
        self.assertIn(("pc:a", "/pc/a"), [(r[0], r[2]) for r in rows], (rows, notes))

    def test_names_pick_the_machine(self):
        self.assertEqual(remote.split("pc:a"), ("pc", "a"))
        self.assertEqual(remote.split("a"), (None, "a"))
        kind, p = remote.resolve("pc")
        self.assertEqual((kind, p.name), ("peer", "pc"))
        with self.assertRaises(SystemExit):
            remote.resolve("nope")

    def test_ls_doesnt_wait_on_a_graft_that_never_answers(self):
        """Review: a graft asleep behind its tunnel (the socket accepts, nothing answers) made `grovy ls` wait 20s
        per graft before printing even the local sessions."""
        dead = os.path.join(self.dir, "dead.sock")
        srv = socket.socket(socket.AF_UNIX)
        old = os.umask(0o177)
        srv.bind(dead)
        os.umask(old)
        srv.listen(8)
        self.addCleanup(srv.close)
        peers.write_config({"pc": {"socket": self.sock, "token": PEER_TOKEN, "tls": False},
                            "sleepy": {"socket": dead, "token": PEER_TOKEN, "tls": False},
                            "sleepy2": {"socket": dead, "token": PEER_TOKEN, "tls": False}}, self.conf)
        t = time.monotonic()
        rows, notes = remote.peer_lines()
        self.assertLess(time.monotonic() - t, remote.LS_TIMEOUT + 2)    # in parallel, short timeout
        self.assertIn("pc:a", [r[0] for r in rows])
        self.assertEqual(sorted(n.split(":")[0] for n in notes), ["sleepy", "sleepy2"])
        t = time.monotonic()
        rows, notes = remote.peer_lines("pc")                        # one graft: only that one is asked
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(notes, [])

    def serve_raw(self, handler):
        """A graft socket that answers with `handler(conn)` (a hostile or broken grovy)."""
        path = os.path.join(self.dir, f"raw{len(os.listdir(self.dir))}.sock")
        srv = socket.socket(socket.AF_UNIX)
        old = os.umask(0o177)
        srv.bind(path)
        os.umask(old)
        srv.listen(8)
        self.addCleanup(srv.close)

        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=handler, args=(c,), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()
        return path

    def test_a_graft_trickling_its_answer_or_sending_junk_doesnt_hold_or_break_ls(self):
        """Second review: one byte a second kept ls going forever (the timeout was per read); a deeply nested
        answer raised RecursionError, which dropped every graft's rows."""
        def trickle(c):
            c.recv(4096)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n")
            try:
                for _ in range(100):
                    c.sendall(b" ")
                    time.sleep(1)
            except OSError:
                pass

        def nested(c):
            c.recv(4096)
            body = b"[" * 100000
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            c.close()
        peers.write_config({"pc": {"socket": self.sock, "token": PEER_TOKEN, "tls": False},
                            "slow": {"socket": self.serve_raw(trickle), "token": PEER_TOKEN, "tls": False},
                            "deep": {"socket": self.serve_raw(nested), "token": PEER_TOKEN, "tls": False}}, self.conf)
        t = time.monotonic()
        rows, notes = remote.peer_lines()
        self.assertLess(time.monotonic() - t, remote.LS_TIMEOUT + 2)
        self.assertIn("pc:a", [r[0] for r in rows])
        self.assertEqual(sorted(n.split(":")[0] for n in notes), ["deep", "slow"])

    def test_what_a_graft_says_is_cleaned_before_it_is_printed(self):
        """Review: a hostile graft's cwd reached the trunk's terminal raw (OSC 52 could write the clipboard)."""
        evil = "/x\x1b]52;c;cHduZWQ=\x07\x1b[2Kfake"
        with mock.patch.object(peers.Peer, "open") as op:
            r = mock.Mock(status=200)
            r.read1.side_effect = [json.dumps({"sessions": [{"name": "a", "state": "\x1b[31midle", "cwd": evil}]}).encode(),
                                   b""]
            op.return_value = (mock.Mock(), r)
            rows, _ = remote.peer_lines("pc")
        self.assertNotIn("\x1b", "".join(rows[0]))
        self.assertNotIn("\x07", "".join(rows[0]))
        with mock.patch.object(peers.Peer, "open") as op:   # a made-up row, and a lone surrogate print can't encode
            r = mock.Mock(status=200)
            r.read1.side_effect = [json.dumps({"sessions": [{"name": "a", "cwd": "/x\nlaptop:prod   idle   /home",
                                                             "state": "\ud800"}]}).encode(), b""]
            op.return_value = (mock.Mock(), r)
            rows, _ = remote.peer_lines("pc")
        self.assertNotIn("\n", rows[0][2])
        "".join(rows[0]).encode("utf-8")      # would raise on a lone surrogate

    def test_an_unknown_term_falls_back(self):
        """Review: a TERM the graft had no terminfo for (kitty, ghostty...) made tmux refuse, and attach said 0."""
        self.assertEqual(terminal.pick_term("xterm-ghostty-nope"), "xterm-256color")
        self.assertEqual(terminal.pick_term(".."), "xterm-256color")     # a folder, not an entry
        self.assertEqual(terminal.pick_term("bad/term"), "xterm-256color")
        if terminal.has_terminfo("xterm"):
            self.assertEqual(terminal.pick_term("xterm"), "xterm")

    def test_tilde_dot_ends_it_from_here_and_resets_the_terminal(self):
        out, code = self.attach_in_pty([b"typed-before\r~.", b""], b"")   # one read: what came first still goes
        self.assertEqual(code, 0, out[-300:])
        self.assertIn(b"closed with ~.", out)
        self.assertIn(terminal.RESET, out)
        self.assertTrue(wait_for(lambda: "typed-before" in tmuxctl.tmux("capture-pane", "-p", "-t", "=grovy-t1:").stdout))

    def test_odd_size_headers_dont_break_the_relay(self):
        """Review: a latin-1 digit passed isdigit() but not int(), after the 101 was sent."""
        with mock.patch.dict(os.environ, {"GROVY_TERMINAL": "on"}):
            c = self.peerc.connection()
            c.connect()
            c.sock.sendall(("POST /api/sessions/t1/terminal HTTP/1.1\r\nHost: localhost\r\n"
                            f"Authorization: Bearer {PEER_TOKEN}\r\nX-Grovy: 1\r\nUpgrade: grovy-terminal\r\n"
                            "X-Rows: \xb2\r\nContent-Length: 0\r\n\r\n").encode("latin-1"))
            got, end = b"", time.time() + 5
            while time.time() < end and (b" 101 " not in got or len(got.partition(b"\r\n\r\n")[2]) < 10):
                r, _, _ = select.select([c.sock], [], [], 0.2)
                if r:
                    d = c.sock.recv(4096)
                    if not d:
                        break
                    got += d
            c.close()
        self.assertIn(b" 101 ", got)
        self.assertGreater(len(got.partition(b"\r\n\r\n")[2]), 10)   # and then the terminal itself (tmux drew)

    def test_rename_and_new_guard_against_machine_mixups(self):
        """Review: `rename pc:a lap:b` quietly renamed on pc; `new pc:x .` was resolved on the other machine."""
        with self.assertRaises(SystemExit):
            remote.run(types.SimpleNamespace(cmd="rename", name="pc:a", new="lap:b"))
        with self.assertRaises(SystemExit):
            remote.run(types.SimpleNamespace(cmd="new", name="pc:x", path=".", claude_args=[]))

    def test_trunk_commands_go_over_ssh(self):
        with mock.patch.object(remote, "trunk_host", lambda: "me@hub"), mock.patch.object(os, "execvp") as ex:
            remote.run(types.SimpleNamespace(cmd="attach", name="trunk:Grovy"))
        argv = ex.call_args[0][1]
        self.assertEqual(argv[:2], ["ssh", "-t"])
        self.assertEqual(argv[-3:-1], ["--", "me@hub"])
        self.assertIn("RemoteCommand=none", argv)   # a RemoteCommand in your ssh config would make ssh refuse
        self.assertIn("exec \"$g\" attach Grovy", argv[-1])


class TestHostilePeer(PeerLink):
    """A peer that sends what grovy never would. Review findings, each checked against the code before the fix."""
    EVIL = "x/../../sessions/main/kill?"
    HX = "d" * 32

    def detail(self, **over):
        d = {"session": {"name": "a", "state": "idle", "pending_permissions": 1, "last_event": 1},
             "events": [{"id": 1, "ts": 1, "session": "a", "type": "Page", "data": {"page": self.EVIL}},
                        {"id": 2, "ts": 2, "session": "a", "type": "Page", "data": {"page": self.HX}}],
             "permissions": [{"id": self.EVIL, "session": "a"}, {"id": self.HX + "\n", "session": "a"},
                             {"id": self.HX, "session": "a", "tool_input": {"command": "ls"}}],
             "prompts": [{"id": self.EVIL, "session": "a"}, {"id": self.HX, "session": "../b"}],
             "pages": {self.EVIL: {"version": 1}, self.HX: {"version": 1, "share": self.EVIL}}}
        d.update(over)
        return d

    def test_non_list_side_questions_never_reach_the_page(self):   # the page runs `for (const q of d.side || [])`
        with mock.patch.object(self.pc(), "call", return_value=(200, self.detail(side={"x": 1}))):
            code, d = self.get("/api/sessions/pc:a")
        self.assertEqual((code, d["side"]), (200, []))
        with mock.patch.object(self.pc(), "call", return_value=(200, self.detail(side=[3, {"id": self.HX}]))):
            self.assertEqual(self.get("/api/sessions/pc:a")[1]["side"], [
                {"id": self.HX, "status": "failed", "question": "", "answer": None, "error": None, "created": None}])

    def test_side_question_fields_are_checked_one_by_one(self):   # the page runs md(q.answer) and h(.., q.question)
        bad = {"id": self.HX, "status": "done", "question": {"x": 1}, "answer": ["a"], "error": 5,
               "created": "soon", "session": "a", "extra": "<script>"}
        with mock.patch.object(self.pc(), "call", return_value=(200, self.detail(side=[bad]))):
            self.assertEqual(self.get("/api/sessions/pc:a")[1]["side"], [
                {"id": self.HX, "status": "done", "question": "", "answer": None, "error": None, "created": None}])

    def test_hostile_ids_are_dropped(self):
        with mock.patch.object(self.pc(), "call", return_value=(200, self.detail())):
            code, d = self.get("/api/sessions/pc:a")
        self.assertEqual(code, 200)
        self.assertEqual([p["id"] for p in d["permissions"]], ["pc:" + self.HX])
        self.assertEqual([(p["id"], p["session"]) for p in d["prompts"]], [("pc:" + self.HX, None)])
        self.assertEqual(list(d["pages"]), ["pc:" + self.HX])
        self.assertIsNone(d["pages"]["pc:" + self.HX]["share"])
        self.assertEqual([e["data"]["page"] for e in d["events"]], [None, "pc:" + self.HX])
        self.assertNotIn("..", json.dumps(d))

    def test_hostile_ids_in_action_answers(self):
        for verb, ans in (("prompts", {"id": self.EVIL, "session": "a"}), ("rename", {"status": "../x"})):
            with mock.patch.object(self.pc(), "call", return_value=(200, ans)):
                code, d = self.post(f"/api/sessions/pc:a/{verb}", {"text": "x", "name": "b"})
            self.assertEqual(code, 502, verb)
            self.assertIn("unexpected", d["error"])
        with mock.patch.object(self.pc(), "call", return_value=(200, {"page": {"id": self.EVIL, "share": "x"}})):
            self.assertEqual(self.post(f"/api/pages/pc:{self.HX}/share", {"shared": True})[0], 502)
        with mock.patch.object(self.pc(), "call", side_effect=[(200, {"sessions": []}),
                                                               (200, {"pages": [{"id": self.EVIL}, {"id": self.HX}]}),
                                                               (404, {})]):   # and no /api/info
            with self.pc().lock:
                self.pc().full = True
            self.pc().wake.set()
            self.assertTrue(wait_for(lambda: [p["id"] for p in self.pc().listed_pages()] == ["pc:" + self.HX]))

    def test_malformed_types_never_break_the_hub(self):
        pc = self.pc()
        with pc.lock:   # what the refresher keeps is checked on the way in; this is the belt to those braces
            pc.sessions = [{"name": "a", "state": ["x"], "meta": "y", "issue": 3, "tasks": {}, "background": "2"},
                           {"name": "b", "state": {"k": 1}, "pending_permissions": -4}]
        code, d = self.get("/api/sessions")
        self.assertEqual(code, 200)
        names = {s["name"]: s for s in d["sessions"]}
        self.assertIn("a", names)   # the hub's own session is still listed
        self.assertEqual(names["pc:a"]["state"], "unknown")
        self.assertEqual((names["pc:a"]["meta"], names["pc:a"]["issue"], names["pc:a"]["tasks"]), (None, None, []))
        self.assertEqual(names["pc:b"]["pending_permissions"], 0)
        for bad in (self.detail(events=5, permissions={"a": 1}, prompts="x", pages=[1]),):
            with mock.patch.object(pc, "call", return_value=(200, bad)):
                code, d = self.get("/api/sessions/pc:a")
            self.assertEqual(code, 200)
            self.assertEqual((d["events"], d["permissions"], d["prompts"], d["pages"]), ([], [], [], {}))
        with mock.patch.object(pc, "call", return_value=(200, self.detail(session=[1]))):
            code, d = self.get("/api/sessions/pc:a")
        self.assertEqual((code, d["error"]), (502, "pc answered something unexpected"))
        with mock.patch.object(pc, "call", return_value=(200, {"conversations": 7})):
            self.assertEqual(self.get("/api/conversations?path=/x&peer=pc"), (200, {"conversations": []}))
        with mock.patch.object(pc, "call", return_value=(404, {"error": ["not", "text"]})):
            self.assertEqual(self.get("/api/sessions/pc:a"), (404, {"error": "pc answered HTTP 404"}))

    def test_refresher_survives_anything(self):
        pc = self.pc()
        with mock.patch.object(pc, "call", return_value=(200, {"sessions": 5})):   # used to kill the thread
            with pc.lock:
                pc.full = True
            pc.wake.set()
            time.sleep(0.3)
        with mock.patch.object(pc, "call", side_effect=RuntimeError("boom")):
            with pc.lock:
                pc.full = True
            pc.wake.set()
            self.assertTrue(wait_for(lambda: pc.status()["state"] == "stale"))
            self.assertIn("RuntimeError", pc.status()["error"])
        self.assertTrue(wait_for(lambda: pc.status()["state"] == "online"))   # it kept retrying, and recovered
        self.assertEqual(pc.listed()[0]["state"], "idle")

    def test_failing_lists_on_a_live_stream_show_unknown(self):
        pc = self.pc()
        with mock.patch.object(pc, "call", return_value=(502, {"error": "pc refused this grovy's login"})):
            self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))   # a hint: the refresh fails, again and again
            self.assertTrue(wait_for(lambda: pc.status()["state"] == "stale"))
            st = pc.status()
            self.assertIn("HTTP 502", st["error"])
            s = pc.listed()[0]
            self.assertEqual((s["state"], s["accepts_input"]), ("unknown", False))
            self.assertIn("isn't answering", s["activity"])
            self.assertEqual(self.get("/api/sessions")[1]["peers"][0]["state"], "stale")
        self.assertTrue(wait_for(lambda: pc.status()["state"] == "online"))
        self.assertEqual(pc.listed()[0]["state"], "working")

    def test_periodic_resync_repairs_a_lost_hint(self):
        pc = self.pc()
        with mock.patch.object(peers, "RESYNC_EVERY", 0.2):
            pc.wake.set()   # the next wait uses the short period
            with self.peer.lock:   # a change whose hint never arrived (the peer's stream queue overflowed)
                self.peer.sessions["a"]["state"] = "working"
            self.assertTrue(wait_for(lambda: pc.listed()[0]["state"] == "working"))

    def test_generation_guard(self):
        """A full refresh in flight when the link drops must not bring the peer back online with its old answer."""
        pc = self.pc()
        self.fwd.stop()   # no reconnect can make it legitimately online meanwhile
        self.assertTrue(wait_for(lambda: pc.status()["state"] == "offline"))
        entered, release = threading.Event(), threading.Event()
        answer = {"sessions": [{"name": "a", "state": "idle"}]}

        def slow(method, path, *a, **k):
            if path == "/api/sessions":
                entered.set()
                release.wait(5)
                return 200, answer
            return 200, {"pages": []}
        with mock.patch.object(pc, "call", side_effect=slow):
            with pc.lock:
                pc.linked, pc.full = True, True   # as on "hello"
            pc.wake.set()
            self.assertTrue(entered.wait(5))
            pc._offline("dropped while fetching")
            release.set()
            time.sleep(0.5)
        self.assertEqual(pc.status()["state"], "offline")
        self.assertEqual(pc.listed()[0]["state"], "unknown")

    def test_shared_route_tells_nothing_before_login(self):
        gone = (404, b"Not found (this page is no longer shared).")
        self.assertEqual(self.req("/s/mac:" + self.HX)[:2], gone)          # no such machine
        self.assertEqual(self.req("/s/pc:" + self.HX)[:2], gone)           # no such page
        self.fwd.stop()
        self.assertTrue(wait_for(lambda: self.pc().status()["state"] == "offline"))
        self.assertEqual(self.req("/s/pc:" + self.HX)[:2], gone)           # unreachable: nothing about it

    def test_upload_errors(self):
        wrong = peers.Peer("pc", {"socket": self.sock, "token": "wrong-token-123456", "tls": False}, self.hub.peers)
        code, d = wrong.upload("/api/sessions/a/attachments", "f.txt", io.BytesIO(b"abc").read, 3)
        self.assertEqual(code, 502)
        self.assertIn("refused this grovy's login", d["error"])

        def slow(n):
            raise socket.timeout("timed out")
        code, d = self.pc().upload("/api/sessions/a/attachments", "f.txt", slow, 3)
        self.assertEqual(code, 408)
        self.assertIn("stopped arriving from this device", d["error"])
        self.assertNotIn("offline", d["error"])

    def test_offline_sessions_have_no_background_work(self):
        pc = self.pc()
        with pc.lock:
            pc.sessions = [{"name": "a", "state": "idle", "background": 2, "tasks": [{"id": "t"}]}]
        pc._offline("test")
        s = pc.listed()[0]
        self.assertEqual((s["background"], s["tasks"]), (0, []))

    def test_notifications_throttled_and_stop_with_close(self):
        pc = self.pc()
        for i in range(peers.NOTIFY_MAX + 5):
            pc._message({"notify": {"session": "a", "kind": "done", "text": f"n{i}"}})
        self.assertEqual(len(self.hub.notifier.sent), peers.NOTIFY_MAX)
        old = peers.Peer("pc", pc.conf, self.hub.peers)
        old.close()
        old._message({"notify": {"session": "a", "kind": "input", "text": "late"}})
        self.assertEqual(len(self.hub.notifier.sent), peers.NOTIFY_MAX)
        conn = mock.Mock()
        with mock.patch.object(old, "connection", return_value=conn):   # closed before its stream connected
            old._stream()
        conn.request.assert_not_called()


class TestPeerRound2(PeerLink):
    """Second review: each of these failed on the code before the fix."""

    def test_a_flood_of_finished_never_swallows_needs_you(self):
        pc = self.pc()
        for i in range(peers.NOTIFY_MAX + 5):
            pc._message({"notify": {"session": "a", "kind": "done", "text": f"n{i}"}})
        pc._message({"notify": {"session": "a", "kind": "input", "text": "permission: Bash"}})
        kinds = [k for _, k, _ in self.hub.notifier.sent]
        self.assertEqual(kinds.count("done"), peers.NOTIFY_MAX)   # the flood is still cut
        self.assertEqual(kinds.count("input"), 1)
        with pc.lock:   # the catch-up after an outage uses the "needs you" budget too
            pc.sessions = [{"name": "b", "state": "idle"}]
        pc._missed(pc.sessions, [{"name": "b", "state": "needs_input"}])
        self.assertEqual([x[:2] for x in self.hub.notifier.sent][-1], ("pc:b", "input"))

    def test_finished_or_failed_while_the_link_was_down_is_told_after(self):
        pc = self.pc()
        before = [{"name": "a", "state": "working"}, {"name": "b", "state": "working"},
                  {"name": "c", "state": "idle"}, {"name": "d", "state": "error"}]
        after = [{"name": "a", "state": "idle"}, {"name": "b", "state": "error"},
                 {"name": "c", "state": "idle"}, {"name": "d", "state": "error"}]
        pc._missed(before, after)
        self.assertEqual([x[:2] for x in self.hub.notifier.sent], [("pc:a", "done"), ("pc:b", "error")])

    def test_a_finished_that_arrived_just_before_the_link_dropped_is_not_told_again(self):
        pc = self.pc()
        before = [{"name": "a", "state": "working"}, {"name": "b", "state": "working"}]
        after = [{"name": "a", "state": "idle"}, {"name": "b", "state": "idle"}]
        with pc.lock:
            pc.sessions_at = time.monotonic() - 5   # the snapshot, then:
        pc._message({"notify": {"session": "a", "kind": "done", "text": "finished"}})   # the real one, before the drop
        self.hub.notifier.sent.clear()
        pc._missed(before, after, pc.sessions_at)
        self.assertEqual([x[:2] for x in self.hub.notifier.sent], [("pc:b", "done")])   # only b's was lost

    def test_a_post_to_an_offline_peer_wakes_its_stream_loop_and_still_answers_503_at_once(self):
        pc = self.pc()
        tries = []
        pc.close()   # the real link threads stop; this one is driven by hand
        pc.stop.clear()
        pc.retry.clear()

        def refuse():
            tries.append(time.monotonic())
            raise peers.PeerError("down")
        with mock.patch.object(pc, "_stream", refuse), mock.patch.object(pc, "_offline"):
            t = threading.Thread(target=pc._stream_loop, daemon=True)
            t.start()
            self.assertTrue(wait_for(lambda: len(tries) == 2, 5))   # now waiting out 2 s
            time.sleep(0.2)
            pc.state = "offline"
            t0 = time.monotonic()
            code, _ = self.hub.peers._json(pc, "POST", "/api/sessions/a/interrupt", {})
            self.assertEqual(code, 503)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertTrue(wait_for(lambda: len(tries) == 3, 1))   # reconnected now, not after the backoff
            pc.stop.set()
            pc.retry.set()
            t.join(2)

    def test_stale_back_to_online_tells_nothing_twice(self):
        """Stale: only the lists failed, the stream carried the real "finished": no catch-up copy of it."""
        pc = self.pc()
        answers = {"/api/sessions": {"sessions": [{"name": "a", "state": "idle"}]}, "/api/pages": {"pages": []}}
        with mock.patch.object(pc, "call", side_effect=lambda m, p, *a, **k: (200, answers.get(p, {"api": 0}))):
            with pc.lock:
                pc.sessions = [{"name": "a", "state": "working"}]
                pc.state, pc.full = "stale", True
            self.hub.notifier.sent.clear()
            pc.wake.set()
            self.assertTrue(wait_for(lambda: pc.status()["state"] == "online"))
        self.assertNotIn(("pc:a", "done"), [x[:2] for x in self.hub.notifier.sent])

    def test_full_resync_happens_under_steady_hints(self):
        pc = self.pc()
        q = self.subscribe()
        with pc.lock:
            pc.full_at = time.monotonic() - peers.RESYNC_EVERY - 1   # the last full refresh is a minute old
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))     # a hint, which also wakes the refresher
        self.assertTrue(wait_for(lambda: any(json.loads(m).get("session") is None for m in list(q))), list(q))

    def test_a_list_that_isnt_one_is_a_failure(self):
        pc = self.pc()
        with mock.patch.object(pc, "call", return_value=(200, {"sessions": 5, "pages": []})):
            with pc.lock:
                pc.full = True
            pc.wake.set()
            self.assertTrue(wait_for(lambda: pc.status()["state"] == "stale"))
            self.assertIn("isn't a list", pc.status()["error"])
            self.assertEqual(pc.listed()[0]["state"], "unknown")   # never "online with no sessions"

    def test_failed_refresh_on_a_dropped_link_does_not_spin(self):
        pc = self.pc()
        self.fwd.stop()
        self.assertTrue(wait_for(lambda: pc.status()["state"] == "offline"))
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise RuntimeError("boom")
        # (the stream thread's reconnect attempts reset the queue when they fail: keep them out of the measurement)
        with mock.patch.object(pc, "call", side_effect=boom), mock.patch.object(pc, "_offline"):
            with pc.lock:
                pc.dirty.add("a")
            pc.wake.set()
            time.sleep(2.5)
        self.assertEqual(len(calls), 1)   # the next hello re-fetches everything; no retry loop meanwhile


class TestNoPeers(unittest.TestCase):
    def test_nothing_changes_without_peers_json(self):
        with mock.patch.object(sessions, "registry", lambda: {}):
            st = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
            st.reconcile()
            st.peers = peers.Peers(st, path=os.path.join(TMP, "none", "peers.json"))
            st.peers.reload()
            self.assertFalse(st.peers)
            httpd = serve(st, "")
            try:
                url = f"http://127.0.0.1:{httpd.server_address[1]}"
                with urllib.request.urlopen(url + "/api/sessions", timeout=5) as r:
                    d = json.loads(r.read())
                self.assertEqual(set(d), {"sessions", "now"})
                with self.assertRaises(urllib.error.HTTPError) as e:   # not a valid name, as before
                    urllib.request.urlopen(url + "/api/sessions/pc:a", timeout=5)
                self.assertEqual(e.exception.code, 404)
            finally:
                httpd.shutdown()
                httpd.server_close()


    def test_only_a_hubs_stream_gets_notifications(self):
        with mock.patch.object(sessions, "registry", lambda: {}):
            st = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        phone, hub = grovyd.Subscriber(maxlen=10), grovyd.Subscriber(maxlen=10)
        hub.notify = True
        st.subscribers |= {phone, hub}
        st._notify("a", "done", "finished")
        self.assertEqual(list(phone), [])   # browsers' streams are exactly as before
        self.assertEqual(json.loads(hub[0]), {"notify": {"session": "a", "kind": "done", "text": "finished"}})


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.path = os.path.join(self.dir, "peers.json")

    def write(self, data, mode=0o600):
        with open(self.path, "w") as f:
            json.dump(data, f)
        os.chmod(self.path, mode)

    def test_read_validates(self):
        self.write({"pc": {"socket": "/s/pc.sock", "token": "abcdefgh12"},
                    "Bad Name": {"socket": "/s", "token": "abcdefgh12"},
                    "rel": {"socket": "pc.sock", "token": "abcdefgh12"},
                    "inj": {"socket": "/s/x.sock", "token": "abc\r\nX-Evil: 1"},
                    "long": {"socket": "/" + "x" * 120, "token": "abcdefgh12"}})
        conf, problems = peers.read_config(self.path)
        self.assertEqual(conf, {"pc": {"socket": "/s/pc.sock", "token": "abcdefgh12", "tls": False}})
        self.assertEqual(len(problems), 4)

    def test_others_may_not_read_it(self):
        self.write({"pc": {"socket": "/s/pc.sock", "token": "abcdefgh12"}}, 0o644)
        conf, problems = peers.read_config(self.path)
        self.assertEqual(conf, {})
        self.assertIn("chmod 600", problems[0])

    def test_written_private(self):
        peers.write_config({"pc": {"socket": "/s/pc.sock", "token": "abcdefgh12", "tls": False}}, self.path)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_cli_add_reads_the_token_from_stdin(self):
        cfg = os.path.join(self.dir, "cfg")
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": cfg}), \
                mock.patch("sys.stdin", io.StringIO("tok-from-stdin-123\n")), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(tunnel.cmd_add(types.SimpleNamespace(name="pc", socket=None, tls=False)), 0)
            conf, _ = peers.read_config()
            self.assertEqual(conf["pc"]["token"], "tok-from-stdin-123")
            self.assertEqual(conf["pc"]["socket"], peers.default_socket("pc"))
            self.assertEqual(tunnel.cmd_rm(types.SimpleNamespace(name="pc")), 0)
            self.assertEqual(peers.read_config()[0], {})
        with self.assertRaises(SystemExit):
            tunnel.cmd_add(types.SimpleNamespace(socket=None, tls=False, name="PC Two"))

    def test_ids_are_whole_matches(self):
        hx = "a" * 32
        self.assertIsNone(core.ID_RE.match(hx + "\n"))   # "$" let a trailing newline through
        self.assertTrue(core.ID_RE.match(hx))
        self.assertFalse(peers.is_id(hx + "\n"))

    def test_uid_check(self):
        d = tempfile.mkdtemp(dir=TMP)
        os.chmod(d, 0o700)
        path = os.path.join(d, "s.sock")
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        self.addCleanup(s.close)
        with mock.patch.object(peers.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(PermissionError, "not a socket of this user's"):
                peers.check_socket(path)

    def test_names(self):
        self.assertEqual(peers.split("pc:foo"), ("pc", "foo"))
        self.assertIsNone(peers.split("foo"))
        self.assertTrue(peers.valid_peer("pc-2"))
        for bad in ("", "PC", "a:b", "-x", "x" * 17):
            self.assertFalse(peers.valid_peer(bad), bad)

    def test_socket_checks(self):
        d = tempfile.mkdtemp(dir=TMP)
        path = os.path.join(d, "s.sock")
        with self.assertRaises(FileNotFoundError):
            peers.check_socket(path)
        self.assertIn("grovy peer tunnel", peers.reason(FileNotFoundError(), "pc"))
        open(path, "w").close()
        with self.assertRaises(PermissionError):   # not a socket
            peers.check_socket(path)
        os.unlink(path)
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        self.addCleanup(s.close)
        os.chmod(d, 0o700)
        peers.check_socket(path)
        os.chmod(d, 0o777)   # anyone could have swapped it in
        with self.assertRaises(PermissionError):
            peers.check_socket(path)
        os.chmod(d, 0o700)


class TestRewrite(unittest.TestCase):
    def test_detail(self):
        hx = "a" * 32
        d = peers.rewrite_detail("pc", {
            "session": {"name": "x", "state": "idle", "pending_permissions": 0, "last_event": 5},
            "now": 1,
            "events": [{"id": 3, "session": "x", "type": "Page", "data": {"page": hx}},
                       {"id": 4, "session": "x", "type": "UserPromptSubmit", "data": {"prompt": "id " + hx}}],
            "permissions": [{"id": hx, "session": "x", "tool_input": {"id": hx, "session": "y"}}],
            "prompts": [{"id": "b" * 32, "session": "x", "text": "hi"}],
            "pages": {hx: {"version": 1, "title": "t", "share": "c" * 32}}})
        self.assertEqual(d["session"]["name"], "pc:x")
        self.assertNotIn("now", d)
        self.assertEqual(d["events"][0]["data"]["page"], "pc:" + hx)
        self.assertEqual(d["events"][1]["data"]["prompt"], "id " + hx)
        self.assertEqual(d["events"][0]["id"], 3)   # event ids stay numbers (history paging)
        self.assertEqual(d["permissions"][0]["id"], "pc:" + hx)
        self.assertEqual(d["permissions"][0]["tool_input"], {"id": hx, "session": "y"})   # never touched
        self.assertEqual(d["prompts"][0]["id"], "pc:" + "b" * 32)
        self.assertEqual(d["pages"]["pc:" + hx]["share"], "pc:" + "c" * 32)

    def test_summary_keeps_usage_limits_that_are_well_formed(self):
        meta = {"model": "m", "context": 3, "limits": {"5h": {"used": 41, "resets": 1780000000},
                                                        "7d": {"used": "x"}, "1y": {"used": 1}}}
        s = peers.rewrite_summary("pc", {"name": "x", "meta": meta})
        self.assertEqual(s["meta"]["limits"], {"5h": {"used": 41, "resets": 1780000000}})
        self.assertIsNone(peers.rewrite_summary("pc", {"name": "x", "meta": {"limits": "junk"}})["meta"]["limits"])
        hostile = {"limits": {"5h": {"used": 500, "resets": float("inf")}, "7d": {"used": float("nan")}}}
        self.assertEqual(peers.rewrite_summary("pc", {"name": "x", "meta": hostile})["meta"]["limits"],
                         {"5h": {"used": 100, "resets": None}})

    def test_summary_running_calls_and_step_count_are_well_formed_whatever_the_peer_sends(self):
        call = {"id": "t1", "tool": "Bash", "arg": "ls", "since": 1.5, "full": "ls -l", "cut": 0}
        s = peers.rewrite_summary("pc", {"name": "x", "steps_more": 7, "running": [call, {"id": "t2", "tool": "Read", "arg": "", "since": 2}]})
        self.assertEqual((s["steps_more"], s["running"][0], s["running"][1]),
                         (7, call, {"id": "t2", "tool": "Read", "arg": "", "since": 2}))
        for junk in ("x", {"a": 1}, -5, None, True, [None, 3, "x"]):
            s = peers.rewrite_summary("pc", {"name": "x", "steps_more": junk, "running": junk})
            self.assertEqual((s["steps_more"], s["running"]), (0, []), junk)
        s = peers.rewrite_summary("pc", {"name": "x", "running": [{"id": 5, "tool": {"a": 1}, "arg": None, "since": "now",
                                                                    "full": 7, "cut": -1}] * 30})
        self.assertEqual(len(s["running"]), 20)                       # bounded like steps.MAX_OPEN
        self.assertEqual(s["running"][0], {"id": "", "tool": "tool", "arg": "", "since": 0, "full": "", "cut": 0})
        self.assertEqual(peers.rewrite_summary("pc", {"name": "x"})["running"], [])   # an older peer sends neither

    def test_usage_limits_with_integers_beyond_a_float_do_not_raise(self):   # math.isfinite(10**400) is an OverflowError
        big = json.loads('{"limits": {"5h": {"used": 5, "resets": 1' + "0" * 400 + '}, "7d": {"used": 1' + "0" * 400 + '}}}')
        self.assertEqual(peers.rewrite_summary("pc", {"name": "x", "meta": big})["meta"]["limits"],
                         {"5h": {"used": 5, "resets": None}})

    def test_conversations(self):
        d = peers.rewrite_conversations("pc", {"conversations": [{"open_in": "grovy:foo"}, {"open_in": "terminal"}]})
        self.assertEqual([c["open_in"] for c in d["conversations"]], ["grovy:pc:foo", "terminal"])

    def test_the_states_a_peer_reports_reach_plugins_checked(self):
        """What the hub's plugins get from a peer's list is as checked as what the page gets: a state this grovy doesn't know
        (an unhashable one included) is `unknown`, a boolean is no pending permission."""
        told = []
        hub = types.SimpleNamespace(state_changed=lambda *a: told.append(a))
        p = peers.Peer("pc", {}, hub)
        p._state_changes([{"name": "a", "state": "idle"}, {"name": "b", "state": "idle"}, {"name": "c", "state": "idle"}],
                         [{"name": "a", "state": "paused"}, {"name": "b", "state": ["x"]},
                          {"name": "c", "state": "idle", "pending_permissions": True}])
        self.assertEqual(told, [("pc:a", "idle", "unknown"), ("pc:b", "idle", "unknown")])


class TestPage(unittest.TestCase):
    def test_open_in_prefix(self):
        """Regression: "Open session y:NAME": open_in is "grovy:NAME" (6 characters before the name, not 4)."""
        with open(os.path.join(base.ROOT, "index.html")) as f:
            html = f.read()
        self.assertNotIn("open_in.slice(4)", html)
        self.assertIn('c.open_in.slice("grovy:".length)', html)

    def test_ids_are_encoded_in_paths(self):
        """Review: a peer's id went into /api/permissions/${p.id}/decision unencoded."""
        with open(os.path.join(base.ROOT, "index.html")) as f:
            html = f.read()
        self.assertIsNone(re.search(r"/\$\{(p\.)?id\}", html))
        self.assertNotIn('"/p/" + id', html)
        self.assertIn("/api/permissions/${encodeURIComponent(p.id)}/decision", html)
        self.assertIn("/api/permissions/${encodeURIComponent(p.id)}/${path}", html)   # plan card: decision or choose

    def test_route_accepts_peer_names(self):
        with open(os.path.join(base.ROOT, "index.html")) as f:
            html = f.read()
        m = re.search(r"const m = hash\.match\((/.*/)\);", html)
        js = f"const r = {m.group(1)}; console.log(JSON.stringify(['#/s/pc:foo', '#/s/foo', '#/s/a:b:c', '#/s/PC:x']" \
             ".map(h => (h.match(r) || [])[1] || null)))"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), ["pc:foo", "foo", None, None])


class TestTunnel(unittest.TestCase):
    def test_argv(self):
        argv = tunnel.tunnel_argv("me@hub", "/home/me/.local/state/grovy/peers/pc.sock", 7333)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertIn("ServerAliveInterval=30", argv)
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(argv[argv.index("-R") + 1], "/home/me/.local/state/grovy/peers/pc.sock:127.0.0.1:7333")
        self.assertEqual(argv[-2:], ["--", "me@hub"])
        self.assertIn("-N", argv)

    def run_script(self, script, home):
        return subprocess.run(["sh", "-c", script], env={"HOME": home, "PATH": os.environ["PATH"]},
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_prepare_default_and_custom(self):
        home = tempfile.mkdtemp(dir=TMP)
        argv = tunnel.prepare_argv("hub", "pc")
        self.assertEqual(argv[-2], "hub")
        self.assertTrue(argv[-1].startswith("sh -c "))
        stale = os.path.join(home, ".local/state/grovy/peers/pc.sock")
        os.makedirs(os.path.dirname(stale))
        open(stale, "w").close()
        out = self.run_script(tunnel.prepare_script("pc"), home)
        self.assertEqual(out, stale)
        self.assertFalse(os.path.exists(stale))   # a stale socket would make the forward fail
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(stale)).st_mode), 0o700)
        out = self.run_script(tunnel.prepare_script("pc", "~/s d/$(touch pwned).sock"), home)
        self.assertEqual(out, os.path.join(home, "s d/$(touch pwned).sock"))   # quoted, never run
        self.assertFalse(os.path.exists(os.path.join(home, "pwned")))
        # the remote login shell parses ssh's command: check the whole line the way a shell would
        line = tunnel.prepare_argv("hub", "pc", "~/x.sock")[-1]
        self.assertEqual(subprocess.run(["sh", "-c", line], env={"HOME": home, "PATH": os.environ["PATH"]},
                                        capture_output=True, text=True).stdout.strip(), os.path.join(home, "x.sock"))

    def test_loop_backs_off_and_reconnects(self):
        calls, sleeps = [], []
        ok = mock.Mock(returncode=0, stdout="/h/.local/state/grovy/peers/pc.sock\n", stderr="")
        fail = mock.Mock(returncode=255, stdout="", stderr="Connection refused")
        runs = iter([fail, ok, ok])
        proc = mock.Mock()
        proc.wait.return_value = 255

        def popen(argv, **kw):
            calls.append(argv)
            return proc
        out = io.StringIO()
        clock = iter(range(0, 1000, 1))
        code = tunnel.run_tunnel("hub", "pc", 7333, run=lambda *a, **k: next(runs), popen=popen,
                                sleep=sleeps.append, clock=lambda: next(clock), rounds=3, out=out,
                                config=lambda *a: None)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("-R") + 1], "/h/.local/state/grovy/peers/pc.sock:127.0.0.1:7333")
        self.assertEqual(sleeps, [2, 4])
        self.assertIn("Connection refused", out.getvalue())

    def test_no_prepare_runs_nothing_on_the_hub(self):
        calls = []
        proc = mock.Mock()
        proc.wait.return_value = 0
        run = mock.Mock()
        code = tunnel.run_tunnel("hub", "pc", 7333, remote="/h/s/pc.sock", run=run,
                                popen=lambda argv, **k: calls.append(argv) or proc, sleep=lambda s: None,
                                rounds=1, out=io.StringIO(), prepare=False, config=lambda *a: None)
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertEqual(calls[0][calls[0].index("-R") + 1], "/h/s/pc.sock:127.0.0.1:7333")
        self.assertNotIn("sh -c", " ".join(calls[0]))
        for bad in (None, "~/s.sock"):   # without a remote shell nothing expands ~
            with self.assertRaises(SystemExit):
                tunnel.cmd_tunnel(types.SimpleNamespace(host="hub", remote_socket=bad, port=7333, name="pc",
                                                       local_host="127.0.0.1", no_prepare=True))

    def test_bad_remote_path_stops(self):
        bad = mock.Mock(returncode=0, stdout="/" + "x" * 150 + "\n", stderr="")
        out = io.StringIO()
        self.assertEqual(tunnel.run_tunnel("hub", "pc", 7333, run=lambda *a, **k: bad, popen=mock.Mock(),
                                          sleep=lambda s: None, rounds=3, out=out), 2)
        self.assertIn("--remote-socket", out.getvalue())

    USER_CONFIG = """Host hub
  HostName 127.0.0.1
  User bob
  Port 2222
  RemoteForward /run/user/jack/gnupg/S.gpg-agent /run/user/1000/gnupg/S.gpg-agent.extra
  LocalForward 8080 localhost:80
  DynamicForward 1080
  ForwardAgent yes
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h:%p
  RequestTTY yes
  RemoteCommand tmux a
  ProxyJump alice@jump:2200,other
  IdentityFile ~/.ssh/id_ed25519
  ServerAliveInterval 10
  UserKnownHostsFile ~/.ssh/known_hosts_hub
"""

    def user_ssh(self):
        """An ssh that reads USER_CONFIG as your ~/.ssh/config (ssh reads the passwd home's, not $HOME's)."""
        d = tempfile.mkdtemp(dir=TMP)
        cfg = os.path.join(d, "config")
        with open(cfg, "w") as f:
            f.write(self.USER_CONFIG)
        exe = os.path.join(d, "ssh")
        with open(exe, "w") as f:
            f.write(f'#!/bin/sh\nfor a; do [ "$a" = -F ] && exec ssh "$@"; done\nexec ssh -F {cfg} "$@"\n')
        os.chmod(exe, 0o755)
        return exe, d

    def resolved(self, argv):
        """What ssh would do with this argv, from ssh -G: {key: [values]}."""
        out = subprocess.run([argv[0], "-G", *argv[1:]], capture_output=True, text=True, check=True,
                             stdin=subprocess.DEVNULL).stdout
        conf = {}
        for line in out.splitlines():
            k, _, v = line.partition(" ")
            conf.setdefault(k, []).append(v)
        return conf

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_tunnel_ignores_the_forwards_and_session_in_your_ssh_config(self):
        # a RemoteForward for a gpg-agent socket in ~/.ssh/config made every connect fail (ExitOnForwardFailure)
        ssh, d = self.user_ssh()
        key = os.path.join(d, "grovy_tunnel")
        open(key, "w").close()   # ssh leaves out a -i file that doesn't exist
        text = tunnel.tunnel_config("hub", ssh, identity=key)
        path = os.path.join(d, "tunnel.conf")
        with open(path, "w") as f:
            f.write(text)
        conf = self.resolved(tunnel.tunnel_argv("hub", "/h/pc.sock", 7333, ssh, identity=key, config=path))
        self.assertEqual(conf["remoteforward"], ["/h/pc.sock [127.0.0.1]:7333"])   # only the tunnel's own
        for k in ("localforward", "dynamicforward", "remotecommand", "controlpath"):
            self.assertNotIn(k, conf)
        self.assertEqual(conf["forwardagent"], ["no"])
        self.assertEqual(conf["controlmaster"], ["false"])
        self.assertEqual(conf["exitonforwardfailure"], ["yes"])
        self.assertEqual(conf["identityfile"], [key])   # the tunnel key only, not yours
        # how to reach the hub is kept
        self.assertEqual((conf["hostname"], conf["user"], conf["port"]), (["127.0.0.1"], ["bob"], ["2222"]))
        self.assertEqual(conf["serveraliveinterval"], ["30"])   # the tunnel's options win
        self.assertTrue(conf["userknownhostsfile"][0].endswith("/.ssh/known_hosts_hub"))
        # ProxyJump becomes a ProxyCommand with your usual config for the jump hosts
        self.assertNotIn("proxyjump", conf)
        cmd = conf["proxycommand"][0]
        self.assertEqual(shlex.split(cmd), [ssh, *peers.COMMAND_OPTS, "-J", "alice@jump:2200", "-W", "[%h]:%p",
                                            "--", "other"])
        jump = tunnel.jump_command("ssh", "alice@jump:2200")
        self.assertEqual(shlex.split(jump)[-1], "ssh://alice@jump:2200")
        self.assertEqual(shlex.split(tunnel.jump_command("ssh", "[::1]"))[-1], "[::1]")

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_logins_that_run_a_command_ignore_forwards_and_remote_command(self):
        ssh, _ = self.user_ssh()
        conf = self.resolved([ssh, *tunnel.prepare_argv("hub", "pc")[1:-1]])
        for k in ("remoteforward", "localforward", "dynamicforward", "remotecommand"):
            self.assertNotIn(k, conf)
        self.assertIn("ClearAllForwardings=yes", graft_ssh_argv())
        self.assertIn("RemoteCommand=none", graft_ssh_argv())

    def test_tunnel_config_file_is_used_and_removed(self):
        seen = []
        proc = mock.Mock()

        def popen(argv, **kw):
            path = argv[argv.index("-F") + 1]
            with open(path) as f:
                seen.append(f.read())
            seen.append(path)
            return proc
        proc.wait.return_value = 0
        tunnel.run_tunnel("hub", "pc", 7333, remote="/h/s/pc.sock", popen=popen, sleep=lambda s: None, rounds=1,
                         out=io.StringIO(), prepare=False, config=lambda *a: "hostname 10.0.0.1\n")
        self.assertEqual(seen[0], "hostname 10.0.0.1\n")
        self.assertFalse(os.path.exists(seen[1]))
        calls = []
        tunnel.run_tunnel("hub", "pc", 7333, remote="/h/s/pc.sock", popen=lambda argv, **k: calls.append(argv) or proc,
                         sleep=lambda s: None, rounds=1, out=io.StringIO(), prepare=False, config=lambda *a: None)
        self.assertNotIn("-F", calls[0])   # ssh -G failed: your config as it is

    def test_cli_refuses_option_like_host(self):
        with self.assertRaises(SystemExit):
            tunnel.cmd_tunnel(types.SimpleNamespace(host="-oProxyCommand=x", remote_socket=None, port=7333, name="pc",
                                                   local_host="127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
