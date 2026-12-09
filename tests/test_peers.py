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
import urllib.request
from unittest import mock

import _base as base   # shared bootstrap (private state, config, tmux) + slow

import grovyd  # noqa: E402
from grovylib import core, grants, graft, pages, peercmds, peers, registry, remote, search, sessions, store, terminal, tmuxctl, tunnel  # noqa: E402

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
        self.hub.plugins.emit.side_effect = lambda *a: seen.append(a)
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.peer.ingest("a", ev("Stop", last_assistant_message="all done"))
        self.assertTrue(wait_for(lambda: self.hub.notifier.sent))
        self.assertEqual(self.hub.notifier.sent[0][:2], ("pc:a", "done"))
        self.assertIn(("notify", "pc:a", "done", self.hub.notifier.sent[0][2]), seen)   # plugins' notify callbacks see it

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
        self.assertEqual(code, 502)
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
                                                    "last_event": 1}]}), (200, {"pages": [{"id": "nope"}]})]):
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
        with mock.patch.object(remote, "trunk_host", lambda: "me@hub"), mock.patch.object(os, "execvp") as ex, \
                mock.patch.dict(os.environ, {"GROVY_SESSION": "", "CCS_SESSION": ""}):   # (a terminal, not a session)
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
                                                               (200, {"pages": [{"id": self.EVIL}, {"id": self.HX}]})]):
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


USER = registry.Caller.user()
S = lambda name: registry.Caller("session", name)   # noqa: E731


class TestPeerCommands(PeerLink):
    """Phase 7a: commands, watches and handles across machines (grovylib/peercmds.py)."""

    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        hub = mock.patch.object(peercmds, "hub_name", lambda: "hub")
        hub.start()
        self.addCleanup(hub.stop)

    def call(self, name, args=None, caller=USER, machine=None, st=None):
        st = st or self.hub
        return st.registry.call(st, name, args or {}, caller, machine=machine)

    def err(self, *a, **k):
        with self.assertRaises(registry.CmdError) as c:
            self.call(*a, **k)
        return c.exception

    def sent(self):
        """Every request the hub sends its peers: (method, path, principal header)."""
        seen, real = [], peers.UnixHTTPConnection.request

        def spy(c, method, url, body=None, headers={}, **kw):   # noqa: B006
            if "/api/events" not in url and not url.startswith(("/api/sessions", "/api/pages")):   # (the link's own)
                seen.append((method, url.split("?")[0], (headers or {}).get(peercmds.HEADER)))
            return real(c, method, url, body, headers, **kw)
        m = mock.patch.object(peers.UnixHTTPConnection, "request", spy)
        m.start()
        self.addCleanup(m.stop)
        return seen

    def test_forwarded_by_its_arguments_and_prefixed_back(self):
        seen = self.sent()
        d = self.call("session.get", {"session": "pc:a"})
        self.assertEqual(d["session"]["name"], "pc:a")
        self.assertEqual(d["session"]["cwd"], "/pc/a")
        self.assertEqual(seen[-1], ("POST", "/api/peer/cmd/session.get", "user"))
        local = self.call("session.get", {"session": "a"})   # this machine's own "a": never forwarded
        self.assertEqual(local["session"]["name"], "a")
        self.assertEqual(len(seen), 1)
        # over HTTP, as the phone calls it
        code, r = self.post("/api/cmd/session.get", {"session": "pc%3Aa".replace("%3A", ":")})
        self.assertEqual((code, r["result"]["session"]["name"]), (200, "pc:a"))

    def test_search_reaches_other_machines_by_forwarding(self):
        res = self.call("search.find", {"query": "a", "kinds": ["session"]})
        self.assertEqual(sorted((h["location"], h["title"]) for h in res["hits"]), [("hub", "a"), ("pc", "a")])
        pc = next(h for h in res["hits"] if h["location"] == "pc")
        act = pc["actions"][0]
        self.assertEqual(act["machine"], "pc")   # its action runs there
        self.assertEqual(self.call(act["cmd"], act["args"], machine=act["machine"])["session"]["cwd"], "/pc/a")
        self.assertEqual([s["state"] for s in res["providers"] if s["machine"] == "pc"], ["ok"])
        only = self.call("search.find", {"query": "a", "kinds": ["session"], "machines": ["hub"]})
        self.assertEqual([h["location"] for h in only["hits"]], ["hub"])
        # a session's search is forwarded as that session, under the peer's grants for it; and never on again
        got = self.call("search.find", {"query": "a", "kinds": ["session"]}, caller=S("a"))
        self.assertEqual({s["machine"] for s in got["providers"]}, {"hub", "pc"})

    def test_search_another_machines_hits_obey_this_machines_grants(self):
        """Regression: another machine's hits were kept as "checked there": this machine's grants for the caller (a
        session denied session.get(pc:*)) bound a direct call but not what search showed of that machine."""
        write_grants({"sessions": {"a": {"deny": ["session.get(pc:*)", "session.history.get(pc:*)"]}}})
        self.assertEqual(self.err("session.get", {"session": "pc:a"}, caller=S("a")).code, "denied")
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="the secret zebra plan"))
        for kinds in (["session"], ["message"]):
            got = self.call("search.find", {"query": "a" if kinds == ["session"] else "zebra", "kinds": kinds},
                            caller=S("a"))
            self.assertEqual([h for h in got["hits"] if h["location"] == "pc"], [], kinds)
        mine = self.call("search.find", {"query": "zebra", "kinds": ["message"]})   # you: everything
        self.assertEqual([h["location"] for h in mine["hits"]], ["pc"])
        # the call to that machine's search is itself decided here, as any call to it
        write_grants({"sessions": {"a": {"deny": ["search.find(pc)"]}}})
        got = self.call("search.find", {"query": "a", "kinds": ["session"]}, caller=S("a"))
        self.assertEqual([s["state"] for s in got["providers"] if s["machine"] == "pc"], ["denied"])

    def test_search_a_slow_machine_has_a_budget_of_its_own(self):
        """Regression: a slow machine got the whole search's time (25 s): every search waited for it."""
        real = peercmds._send

        def slow(p, path, body, caller, timeout):
            if path.endswith("/search.find"):
                time.sleep(3)
            return real(p, path, body, caller, timeout)
        with mock.patch.object(peercmds, "_send", slow), mock.patch.object(search, "PEER_BUDGET", 1.0, create=True):
            t = time.monotonic()
            got = self.call("search.find", {"query": "a", "kinds": ["session"]})
            self.assertLess(time.monotonic() - t, 2.5)
        self.assertEqual([s["state"] for s in got["providers"] if s["machine"] == "pc"], ["timeout"])
        self.assertEqual([h["location"] for h in got["hits"]], ["hub"])

    def test_search_pages_another_machines_hits_past_one_of_its_pages(self):
        """Regression: another machine was asked for at most one of its pages (LIMIT_MAX, 200) however far the
        pages here had gone: past 200 the search said there was no more, silently."""
        items = ["note %03d" % i for i in range(260)]
        self.peer.registry.define(
            "many.find", lambda call: {"hits": [{"title": i, "id": i} for i in items[:call.args["limit"]]],
                                       "more": call.args["limit"] < len(items)},
            {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}},
            read=True, search={"kinds": ["note"]})
        seen, after = [], None
        for _ in range(10):
            args = {"query": "note", "kinds": ["note"], "machines": ["pc"], "limit": 150}
            got = self.call("search.find", dict(args, after=after) if after else args)
            seen += [h["title"] for h in got["hits"]]
            after = got["next"]
            if after is None:
                break
        self.assertEqual(sorted(seen), items)

    def test_machine_lists_that_machines_own(self):
        names = [s["name"] for s in self.call("session.list", machine="pc")]
        self.assertEqual(names, ["pc:a"])
        self.assertTrue(all(s["machine"] == "pc" for s in self.call("session.list", machine="pc")))
        self.assertEqual([s["name"] for s in self.call("session.list")], ["a"])   # registries/lists: never merged
        code, r = self.post("/api/cmd/session.list?machine=pc", {})
        self.assertEqual([s["name"] for s in r["result"]], ["pc:a"])
        cmds = {c["name"] for c in self.call("command.list", machine="pc")}
        self.assertIn("session.stop", cmds)
        code, d = self.get("/api/cmd?machine=pc")
        self.assertEqual(code, 200)
        self.assertIn("session.stop", {c["name"] for c in d["commands"]})
        self.assertEqual(d["machine"], "pc")   # the page takes a list for pc's only when it says so
        code, d = self.get("/api/cmd/session.stop?machine=pc")
        self.assertEqual((code, d["name"]), (200, "session.stop"))
        self.assertEqual(self.err("session.list", machine="mac").code, "not_found")
        self.assertEqual(self.err("session.list", machine="../x").code, "invalid")

    def test_pages_ids_prefixed_and_resolved_there(self):
        code, pg = self.peer.publish_page("a", "notes", "Notes", "<p>hi</p>")
        self.assertEqual(code, 200)
        got = self.call("page.list", machine="pc")
        self.assertEqual([(p["id"], p["session"]) for p in got], [("pc:" + pg["id"], "pc:a")])
        one = self.call("page.get", {"page": "pc:" + pg["id"]})
        self.assertEqual((one["id"], one["session"]), ("pc:" + pg["id"], "pc:a"))
        self.assertEqual(self.call("page.get", {"page": "pc:a/notes"})["id"], "pc:" + pg["id"])   # SESSION/NAME there
        self.assertEqual(self.call("page.list", {"session": "pc:a"})[0]["id"], "pc:" + pg["id"])
        r = self.call("page.remove", {"page": "pc:" + pg["id"]})
        self.assertEqual((r["page"], r["session"]), ("pc:" + pg["id"], "pc:a"))
        self.assertEqual(self.peer.list_pages(), [])
        self.assertEqual(self.err("page.get", {"page": "pc:" + pg["id"]}).code, "not_found")

    def test_two_machines_in_one_call_are_refused(self):
        peers.write_config({"pc": {"socket": self.sock, "token": PEER_TOKEN, "tls": False},
                            "pc2": {"socket": self.sock, "token": PEER_TOKEN, "tls": False}}, self.conf)
        self.hub.peers.reload()
        self.hub.registry.define("test.pair", lambda c: c.args, {"type": "object", "properties": {
            "x": {"$ref": "grovy:session"}, "y": {"$ref": "grovy:session"}}})
        seen = self.sent()
        for args, machine in (({"x": "pc:a", "y": "a"}, None), ({"x": "pc:a", "y": "pc2:a"}, None),
                              ({"x": "pc:a"}, "pc2"), ({"x": "self"}, "pc")):
            e = self.err("test.pair", args, caller=S("a"), machine=machine)
            self.assertEqual(e.code, "invalid", args)
            self.assertIn("more than one machine", e.message)
        self.assertEqual(seen, [])   # refused before anything was sent
        self.assertEqual(self.call("session.get", {"session": "pc:a"}, machine="pc")["session"]["name"], "pc:a")

    def test_peer_down_is_unavailable(self):
        self.fwd.stop()
        e = self.err("session.get", {"session": "pc:a"})
        self.assertEqual(e.code, "unavailable")
        self.assertIn("pc", e.message)
        code, r = self.post("/api/cmd/session.list?machine=pc", {})
        self.assertEqual((code, r["error"]["code"]), (503, "unavailable"))

    def test_hub_checks_first_user_only_and_never_grantable(self):
        seen = self.sent()
        for name in ("ask.list", "ask.answer"):
            e = self.err(name, {"ask": "x", "decision": "allow"} if name == "ask.answer" else {}, caller=S("a"),
                         machine="pc")
            self.assertEqual(e.code, "denied")
        e = self.err("permission.answer", {}, caller=S("a"), machine="pc")   # NEVER, even unknown to the hub
        self.assertEqual(e.code, "denied")
        write_grants({"sessions": {"a": {"deny": ["session.stop(pc:*)"]}}})   # the hub's own grants name pc:...
        e = self.err("session.stop", {"session": "pc:a"}, caller=S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(seen, [])   # never reached the peer (denied as typed: not even asked what it names)
        self.assertEqual(self.call("ask.list", machine="pc"), [])   # the user may

    def test_peer_sees_the_attested_principal_never_the_user(self):
        seen = self.sent()
        d = self.call("session.get", {"session": "pc:a"}, caller=S("b"))
        self.assertTrue(d["limited"])   # another session's view there: no events, as for a session of its own
        self.assertNotIn("events", d)
        self.assertEqual(seen[-1][2], "hub/session:b")
        self.assertNotIn("limited", self.call("session.get", {"session": "pc:a"}))   # the user: the full view
        # the peer refuses what is the user's alone, whatever the hub says: straight to its route
        r = urllib.request.Request(f"http://127.0.0.1:{self.phttpd.server_address[1]}/api/peer/cmd/ask.list",
                                   data=b"{}", method="POST", headers={
                                       "Content-Type": "application/json", "Authorization": "Bearer " + PEER_TOKEN,
                                       peercmds.HEADER: "hub/session:b"})
        with self.assertRaises(urllib.error.HTTPError) as c:
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(c.exception.code, 403)
        for bad in (None, "", "hub", "hub/user", "HUB/x", "hub/ x"):   # no (or a malformed) principal: refused
            h = {"Content-Type": "application/json", "Authorization": "Bearer " + PEER_TOKEN}
            if bad is not None:
                h[peercmds.HEADER] = bad
            r = urllib.request.Request(f"http://127.0.0.1:{self.phttpd.server_address[1]}/api/peer/cmd/session.list",
                                       data=b"{}", method="POST", headers=h)
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen(r, timeout=5)
            self.assertEqual(c.exception.code, 400, bad)

    def test_peer_grants_for_the_forwarded_id(self):
        write_grants({"peers": {"hub/session:a": {"defaults": False, "allow": ["session.get"]},
                                "hub": {"deny": ["session.resume"]}}})
        self.assertEqual(self.call("session.get", {"session": "pc:a"}, caller=S("a"))["session"]["name"], "pc:a")
        e = self.err("session.list", caller=S("a"), machine="pc")   # not in its section, defaults dropped there
        self.assertEqual(e.code, "denied")
        self.assertTrue(e.message.startswith("pc: "), e.message)
        self.assertEqual(len(self.call("session.list", caller=S("b"), machine="pc")), 1)   # unnamed: defaults
        e = self.err("session.resume", {"session": "pc:a"}, caller=S("b"))   # the hub's section binds all from it
        self.assertEqual(e.code, "denied")
        self.assertEqual([s["name"] for s in self.call("session.list", machine="pc")], ["pc:a"])   # the user: all
        # the same file on the hub: its "peers" section binds only callers forwarded to it
        self.assertEqual(len(self.call("session.list", caller=S("a"))), 1)

    def test_peer_never_asks_for_a_forwarded_call(self):
        write_grants({"peers": {"hub": {"ask": ["session.list"]}}})
        e = self.err("session.list", caller=S("a"), machine="pc")
        self.assertEqual(e.code, "denied")
        self.assertIn("another machine", e.message)
        self.assertEqual(self.peer.asks(), [])

    def test_a_forwarded_call_is_not_forwarded_again(self):
        e = self.err("session.list", caller=registry.Caller("peer:hub/session:a"), machine="pc")
        self.assertEqual(e.code, "denied")

    def test_older_peer_fails_closed(self):
        # a grovyd from before this has no /api/peer/...: a call that isn't the user's can't run there as the user
        self.older_peer()
        e = self.err("session.get", {"session": "pc:a"})
        self.assertEqual((e.code, e.data), ("not_found", {"machine": "pc", "older": True}))
        seen = self.sent()
        e = self.err("session.stop", {"session": "pc:a"}, caller=S("a"))
        self.assertEqual((e.code, e.data), ("not_found", {"machine": "pc", "older": True}))
        self.assertTrue(seen and all(x[1].startswith("/api/peer/") for x in seen), seen)   # never /api/cmd

    def older_peer(self):
        """pc runs a grovyd from before forwarding (today's main): /api/cmd, no /api/peer/..."""
        real_post, real_call = grovyd.Http._route_post, peers.Peer.call

        def post(h, path, body):
            return (404, {"error": "not found"}) if path.startswith("/api/peer/") else real_post(h, path, body)

        def call(p, method, path, body=None, headers=None, timeout=peers.REQUEST_TIMEOUT):
            code, obj = real_call(p, method, path, body, headers, timeout)
            obj.pop("forwarding", None)
            return code, obj
        for m in (mock.patch.object(grovyd.Http, "_route_post", post), mock.patch.object(peers.Peer, "call", call)):
            m.start()
            self.addCleanup(m.stop)

    def test_bindings_fall_back_to_routes_for_an_older_peer(self):
        self.older_peer()
        code, r = self.post("/api/cmd/session.stop", {"session": "pc:a"})   # what the page tries first
        self.assertEqual((code, r["error"]["code"], r["error"]["data"]), (404, "not_found", {"machine": "pc", "older": True}))
        code, r = self.post("/api/sessions/pc:a/kill", {})   # then the older route, which the hub forwards
        self.assertEqual(code, 200, r)
        # and the palette doesn't take pc's list as one it can run commands on
        code, d = self.get("/api/cmd?machine=pc")
        self.assertEqual((code, d["error"]["data"]), (404, {"machine": "pc", "older": True}))

    def test_hub_grants_see_what_the_peer_resolves(self):
        code, pg = self.peer.publish_page("a", "notes", "Notes", "<p>hi</p>")
        write_grants({"sessions": {"x": {"deny": ["page.remove(pc:a/*)", "session.get(pc:a)"]}}})
        for args in ({"page": "pc:a/notes"}, {"page": "pc:" + pg["id"]}):   # by name and by id: both denied
            self.assertEqual(self.err("page.remove", args, caller=S("x")).code, "denied", args)
        self.assertEqual(len(self.peer.list_pages()), 1)
        self.peer.aliases["old"] = "a"   # a renamed session's old name, still answered to on pc
        for v in ("pc:a", "pc:old"):
            self.assertEqual(self.err("session.get", {"session": v}, caller=S("x")).code, "denied", v)
        self.assertEqual(self.call("session.get", {"session": "pc:old"}, caller=S("y"))["session"]["name"], "pc:a")

    def test_forwarded_callers_leave_no_rule_behind(self):
        e = self.err("rule.new", {"watch": {"every": 60}, "fn": "t => []"}, caller=S("x"), machine="pc")
        self.assertEqual(e.code, "denied")
        self.assertIn("another machine", e.message)
        on_behalf = registry.Caller.for_rule("r1", registry.Caller("peer:hub/session:x"))
        self.assertEqual(self.err("session.list", caller=on_behalf, machine="pc").code, "denied")
        self.assertTrue(peercmds.forwarded(on_behalf))

    def test_a_rule_is_attested_with_its_creator(self):
        self.assertEqual(peercmds.header_for(registry.Caller.for_rule("r1", S("x"))), "hub/rule:r1@session:x")
        self.assertEqual(peercmds.header_for(registry.Caller.for_rule("r2", USER)), "hub/rule:r2@user")
        write_grants({"peers": {"hub/session:x": {"defaults": False}}})
        dec = lambda h: self.peer.registry.authorize(self.peer, peercmds.caller_from_header(h), "session.list", [])  # noqa: E731
        self.assertEqual(dec("hub/rule:r1@session:x"), "deny")   # its creator's section binds it
        self.assertEqual(dec("hub/rule:r2@session:y"), "allow")
        write_grants({"peers": {"hub/rule:r3": {"deny": ["session.list"]}}})
        self.assertEqual(dec("hub/rule:r3@session:y"), "deny")   # and its own

    def test_no_answer_in_time_is_not_offline(self):
        self.peer.registry.define("test.slow", lambda c: time.sleep(3) or 1)
        slow = S("a")
        slow.wait = 1   # the caller waits a second: so does the hop
        e = self.err("test.slow", caller=slow, machine="pc")
        self.assertEqual(e.code, "failed")
        self.assertIn("may have run", e.message)
        self.fwd.stop()
        self.assertEqual(self.err("test.slow", caller=slow, machine="pc").code, "unavailable")   # nothing ran

    def test_one_deadline_for_every_step(self):
        spec = {"type": "object", "properties": {"session": {"$ref": "grovy:session"}}}
        self.hub.registry.define("test.slowsess", lambda c: 1, spec)
        self.peer.registry.define("test.slowsess", lambda c: time.sleep(3) or 1, spec)
        real = registry.Registry.resolve

        def slow_resolve(reg, *a):
            time.sleep(0.7)
            return real(reg, *a)
        caller = S("a")
        caller.wait = 1.2   # the CLI gives up after this (plus the second grovyd took off)
        with mock.patch.object(registry.Registry, "resolve", slow_resolve):
            t0 = time.monotonic()
            e = self.err("test.slowsess", {"session": "pc:a"}, caller=caller)
            took = time.monotonic() - t0
        self.assertEqual(e.code, "failed")
        self.assertIn("may have run", e.message)
        self.assertLess(took, 1.6)   # the resolve and the call share the caller's wait, not one each
        self.assertEqual(caller.wait, 1.2)

    def test_a_sessions_rules_share_its_forwarded_watch_cap(self):
        m = mock.patch.object(grovyd, "HUB_PER_CALLER", 2)
        m.start()
        self.addCleanup(m.stop)
        self.hub.rules = mock.Mock(authority_ok=lambda rid: True)
        subs = []
        for i in range(3):   # three rules made by one session: one caller to pc, whose own oldest ends first
            sub = self.hub.objects.subscribe(registry.Caller.for_rule(f"r{i}", S("x")), "session.get", {"session": "pc:a"})
            self.addCleanup(sub.close)
            sub.next(timeout=5)
            subs.append(sub)
        ended = None
        for _ in range(10):
            ended = subs[0].next(timeout=1)
            if ended and ended.get("end"):
                break
        self.assertEqual(ended, {"end": True})
        self.assertIsNone(subs[2].next(timeout=0.3))

    def test_watch_follows_again_after_the_link_drops(self):
        sub = self.hub.objects.subscribe(USER, "session.get", {"session": "pc:a"})
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(timeout=5)["result"]["session"]["name"], "pc:a")
        self.fwd.stop()
        m = sub.next(timeout=10)
        self.assertEqual(m["error"]["code"], "unavailable")
        self.fwd.start()
        m = sub.next(timeout=15)
        self.assertEqual(m["result"]["session"]["name"], "pc:a")   # a fresh "changed" once it is back

    def test_closed_while_reconnecting_leaves_no_stream_on_the_peer(self):
        sub = self.hub.objects.subscribe(USER, "session.get", {"session": "pc:a"})
        sub.next(timeout=5)
        real, got = peercmds.RemoteSub._open, []

        def racing(s):
            c, r = real(s)
            got.append(c)
            s.close()   # close() lands between the reconnect and the loop seeing it
            return c, r
        with mock.patch.object(peercmds.RemoteSub, "_open", racing):
            self.fwd.stop()
            self.assertEqual(sub.next(timeout=10)["error"]["code"], "unavailable")
            self.fwd.start()
            self.assertTrue(wait_for(lambda: got, timeout=15))
        self.assertTrue(wait_for(lambda: got[0].raw.fileno() == -1, timeout=5))   # its socket closed, not kept

    def test_hub_sessions_cant_end_the_users_remote_watches(self):
        for k, v in (("HUB_WATCHES", 3), ("HUB_USER_RESERVE", 1)):
            m = mock.patch.object(grovyd, k, v, create=True)
            m.start()
            self.addCleanup(m.stop)
        mine = self.hub.objects.subscribe(USER, "session.get", {"session": "pc:a"})
        self.addCleanup(mine.close)
        mine.next(timeout=5)
        b = self.hub.objects.subscribe(S("b"), "session.get", {"session": "pc:a"})
        self.addCleanup(b.close)
        with self.assertRaises(registry.CmdError) as c:   # the pool's last place is the user's
            self.hub.objects.subscribe(S("c"), "session.get", {"session": "pc:a"})
        self.assertEqual(c.exception.code, "unavailable")
        self.assertIsNone(mine.next(timeout=0.5))   # the user's still runs
        self.assertFalse(mine.closed or mine.ended)

    def test_proxy_handles_after_a_hub_restart(self):
        hid = self.call("stream.new", {"text": "x"}, machine="pc")["stream"]["$stream"]
        self.hub.peers.handles = peercmds.Handles()   # what a restart leaves: the hub's handles are memory only
        self.assertEqual(self.err("stream.get", {"stream": hid}).code, "not_found")
        self.assertEqual(self.req(f"/api/stream/{hid}")[0], 404)

    def test_watch_across_machines(self):
        sub = self.hub.objects.subscribe(S("b"), "session.get", {"session": "pc:a"})
        self.addCleanup(sub.close)
        m = sub.next(timeout=5)
        self.assertEqual(m["result"]["session"]["name"], "pc:a")
        counted = dict(self.hub.objects.sub_count)
        self.assertEqual(counted, {json.dumps(["session", "b"]): 1})   # capped on the hub per caller
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="go"))
        got = None
        for _ in range(20):
            got = sub.next(timeout=1)
            if got and got.get("result", {}).get("session", {}).get("state") == "working":
                break
        self.assertEqual(got["result"]["session"]["state"], "working")
        # the hub re-checks the caller before every message: a deny ends it
        write_grants({"sessions": {"b": {"deny": ["session.get"]}}})
        self.peer.ingest("a", ev("Stop"))
        for _ in range(20):
            got = sub.next(timeout=1)
            if got and ("error" in got or got.get("end")):
                break
        self.assertEqual(got["error"]["code"], "denied")
        self.assertEqual(sub.next(timeout=1), {"end": True})
        self.assertEqual(self.hub.objects.sub_count, {})

    def test_watch_over_http_with_machine(self):
        r = urllib.request.urlopen(self.base + "/api/watch?cmd=session.list&machine=pc", timeout=10)
        try:
            line = b""
            while not line.startswith(b"data:"):
                line = r.readline()
            self.assertEqual([s["name"] for s in json.loads(line[5:])["result"]], ["pc:a"])
        finally:
            r.close()

    def test_watch_refused_upfront(self):
        with self.assertRaises(registry.CmdError) as c:
            self.hub.objects.subscribe(USER, "session.stop", {"session": "pc:a"})
        self.assertEqual(c.exception.code, "invalid")
        write_grants({"peers": {"hub": {"deny": ["session.get"]}}})
        with self.assertRaises(registry.CmdError) as c:
            self.hub.objects.subscribe(S("b"), "session.get", {"session": "pc:a"})
        self.assertEqual(c.exception.code, "denied")
        self.assertEqual(self.hub.objects.sub_count, {})

    def test_handles_are_proxied_never_raw(self):
        r = self.call("stream.new", {"text": "hello there"}, machine="pc")
        hid = r["stream"]["$stream"]
        self.assertEqual(r["id"], hid)
        self.assertNotIn(hid, self.peer.objects.streams)   # the hub's own id, standing for the peer's
        self.assertEqual(len(self.peer.objects.streams), 1)
        rid = next(iter(self.peer.objects.streams))
        self.assertNotIn(rid, json.dumps(r))
        px = self.hub.peers.handles.get(hid)
        self.assertEqual((px.peer, px.rid, px.origin["remote"]), ("pc", rid, {"machine": "pc", "id": rid}))
        got = self.call("stream.get", {"stream": hid})
        import base64
        self.assertEqual(base64.b64decode(got["data"]), b"hello there")
        code, body, hdrs = self.req(f"/api/stream/{hid}")
        self.assertEqual((code, body), (200, b"hello there"))
        self.assertEqual(hdrs["X-Grovy-Stream-State"], "closed")
        sub = self.hub.objects.subscribe(USER, handle={"$stream": hid})
        self.addCleanup(sub.close)
        self.assertEqual(sub.next(timeout=5)["value"]["state"], "closed")
        # its origin is checked on the hub on every use: a session's handle stops working once it may not
        r2 = self.call("stream.new", {"text": "x"}, caller=S("a"), machine="pc")
        h2 = r2["stream"]["$stream"]
        self.assertEqual(self.call("stream.get", {"stream": h2}, caller=S("a"))["size"], 1)
        write_grants({"sessions": {"a": {"deny": ["stream.new"]}}})
        self.assertEqual(self.err("stream.get", {"stream": h2}, caller=S("a")).code, "denied")
        self.assertEqual(self.req(f"/api/stream/{h2}")[0], 403)

    def test_a_rule_on_the_machine_binds_a_call_routed_by_a_handle(self):
        """Shell phase 7: a call routed to pc by a hub handle argument (or with --machine beside one) showed the hub's
        grants only the handle, so `stream.get(pc)` / `files.new(pc)` never matched it."""
        h = self.call("stream.new", {"text": "x"}, caller=S("a"), machine="pc")["stream"]["$stream"]
        write_grants({"deny": ["stream.get(pc)"]})
        self.assertEqual(self.err("stream.get", {"stream": h}, caller=S("a")).code, "denied")
        self.assertEqual(self.err("stream.get", {"stream": h}, caller=S("a"), machine="pc").code, "denied")
        drop_grants()
        self.assertEqual(self.call("stream.get", {"stream": h}, caller=S("a"))["size"], 1)

    def test_an_allow_list_naming_a_peers_sessions_still_allows_them(self):
        """Review of 8e20705: every routed call carried a bare (grovy:machine, pc) besides pc:a, so an allow-list
        `session.get(pc:*)` with the defaults off denied the very sessions it names. The machine resource is added
        only when no other resource names it."""
        write_grants({"defaults": False, "allow": ["session.get(pc:*)"],   # (one file for both: the peer's own part)
                      "peers": {"hub": {"allow": ["session.get"]}}})
        self.assertEqual(self.call("session.get", {"session": "pc:a"}, caller=S("b"))["session"]["name"], "pc:a")
        self.assertEqual(self.call("session.get", {"session": "a"}, caller=S("b"), machine="pc")["session"]["name"],
                         "pc:a")
        self.assertEqual(self.err("session.list", caller=S("b")).code, "denied")   # still an allow-list

    def test_completion_across_machines(self):
        names = self.hub.registry.complete(self.hub, "grovy:session", "", USER)
        self.assertIn("pc:a", names)   # from the list the hub already holds
        self.assertIn("a", names)
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "pc:", USER), ["pc:a"])
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "", USER, "pc"), ["pc:a"])
        code, d = self.get("/api/cmd-complete?type=grovy:session&prefix=&machine=pc")
        self.assertEqual(d["result"], ["pc:a"])

    def ask_or_answer(self, fn):
        """Run fn in a thread: ("ask", the hub's ask, which is then refused) if the hub asks you, else ("done", its
        result or CmdError)."""
        out = {}

        def run():
            try:
                out["r"] = fn()
            except registry.CmdError as e:
                out["r"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        for _ in range(500):
            if "r" in out or self.hub.asks():
                break
            time.sleep(0.01)
        a = self.hub.asks()
        if a:
            self.hub.ask_answer(a[0]["id"], "deny")
            t.join(5)
            return "ask", a[0]
        t.join(5)
        return "done", out.get("r")

    def test_never_asked_for_what_the_peer_would_refuse(self):
        """Review: a session's session.cancel / prompt.cancel on another machine's session asks on both machines by
        default; the peer never asks for a forwarded call, so it would refuse it after your OK: refused upfront."""
        seen = self.sent()
        for name, args in (("session.cancel", {"session": "pc:a"}),):
            kind, r = self.ask_or_answer(lambda: self.call(name, args, caller=registry.Caller("session", "b", wait=5)))
            self.assertEqual(kind, "done", r)
            self.assertIsInstance(r, registry.CmdError)
            self.assertEqual(r.code, "denied")
            self.assertIn("pc would refuse it", r.message)
            self.assertIn("peers", r.message)
        self.assertNotIn("/api/peer/cmd/session.cancel", [x[1] for x in seen])   # never sent to run
        # a machine= call (nothing in it names pc's): the peer is asked for its decision only when the hub would ask
        write_grants({"ask": ["session.list"]})
        seen.clear()
        kind, r = self.ask_or_answer(lambda: self.call("session.list", caller=registry.Caller("session", "b", wait=5),
                                                       machine="pc"))
        self.assertEqual((kind, r.code), ("done", "denied"))
        self.assertEqual([x[1] for x in seen], ["/api/peer/resolve/session.list"])
        # where the peer allows it, you are asked here as before
        write_grants({"peers": {"hub/session:b": {"defaults": False, "allow": ["*"]}}})
        kind, a = self.ask_or_answer(lambda: self.call("session.cancel", {"session": "pc:a"},
                                                       caller=registry.Caller("session", "b", wait=5)))
        self.assertEqual(kind, "ask")
        self.assertEqual(a["command"], "session.cancel")

    def test_prompt_cancel_names_the_peers_prompt(self):
        """Review: prompt.cancel's result names the prompt on pc (pc:ID), never a bare id that names one here."""
        self.peer.ingest("a", ev("UserPromptSubmit", prompt="busy"))   # working: a prompt queues
        p = self.call("prompt.send", {"session": "pc:a", "text": "later"})
        self.assertTrue(p["id"].startswith("pc:"), p)
        r = self.call("prompt.cancel", {"prompt": p["id"]})
        self.assertEqual(r, {"prompt": p["id"], "status": "cancelled"})

    def test_an_ok_about_a_peers_session_is_about_that_one(self):
        """Review: an OK given on the hub about pc:a runs only on the session pc had under that name when you were
        asked (its stable id there), never on one that took the name since."""
        write_grants({"sessions": {"b": {"ask": ["session.get"]}}})   # the hub asks; pc allows (its defaults)
        for swap, want in ((False, None), (True, "conflict")):
            out = {}

            def run():
                try:
                    out["r"] = self.call("session.get", {"session": "pc:a"}, caller=registry.Caller("session", "b", wait=5))
                except registry.CmdError as e:
                    out["r"] = e
            t = threading.Thread(target=run, daemon=True)
            t.start()
            self.assertTrue(wait_for(lambda: self.hub.asks()))
            if swap:   # pc's a forgotten and made again meanwhile: another stable id there
                self.reg.stop()
                self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"created": 12345}})
                self.reg.start()
            time.sleep(1.1)   # (Allow works only a second after the card appears)
            self.hub.ask_answer(self.hub.asks()[0]["id"], "allow")
            t.join(5)
            if want is None:
                self.assertEqual(out["r"]["session"]["name"], "pc:a")
            else:
                self.assertIsInstance(out["r"], registry.CmdError)
                self.assertEqual(out["r"].code, want)
                self.assertIn("changed on pc", out["r"].message)

    def test_an_ok_about_a_call_naming_nothing_there_runs(self):
        """Second review: a hub ask about a call that names nothing on pc (only machine=pc) always ended in "changed on
        pc meanwhile" after your OK: the check after it didn't ask pc for the versions the one before it had."""
        write_grants({"sessions": {"b": {"ask": ["session.list"]}}})   # the hub asks; pc allows (its defaults)
        out = {}

        def run():
            try:
                out["r"] = self.call("session.list", {}, caller=registry.Caller("session", "b", wait=5), machine="pc")
            except registry.CmdError as e:
                out["r"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.hub.asks()))
        time.sleep(1.1)   # (Allow works only a second after the card appears)
        self.hub.ask_answer(self.hub.asks()[0]["id"], "allow")
        t.join(5)
        self.assertNotIsInstance(out.get("r"), registry.CmdError, out.get("r"))
        self.assertIn("pc:a", json.dumps(out["r"]))

    def test_a_call_too_big_for_the_peer_is_refused_here(self):
        """Shell phase 7: a forwarded body over the peer's 256 KB limit read as "sent, but no answer came: it may have
        run" although nothing ran there. The hub refuses it before sending, saying the limit."""
        seen = self.sent()
        e = self.err("page.list", {"x": "y" * (300 * 1024)}, machine="pc")
        self.assertEqual(e.code, "invalid")
        self.assertIn("256 KB", e.message)
        self.assertEqual(seen, [])
        self.assertEqual(grovyd.MAX_BODY, peercmds.BODY_MAX)

    def test_user_only_arguments_are_checked_before_forwarding(self):
        self.hub.registry.define("test.forceful", lambda c: c.args, {"type": "object", "properties": {
            "force": {"type": "boolean"}}}, user_only_args=["force"])
        seen = self.sent()
        e = self.err("test.forceful", {"force": True}, caller=S("a"), machine="pc")
        self.assertEqual(e.code, "denied")
        self.assertIn("yours alone", e.message)
        self.assertEqual(seen, [])

    def test_completion_for_a_caller_is_what_it_may_list(self):
        """Review: a peer completes for a hub caller as that caller (never as the user), only what its listing
        command is allowed on both machines; the hub's lists of other machines' sessions are the user's."""
        code, pg = self.peer.publish_page("a", "secret-notes", "S", "<p>x</p>")
        self.assertEqual(code, 200)
        seen = self.sent()
        self.assertEqual(grovyd.complete(self.hub, "grovy:page", "pc:", S("a")), ["pc:a/secret-notes"])
        self.assertEqual(seen[-1], ("GET", "/api/peer/complete", "hub/session:a"))
        self.assertEqual(grovyd.complete(self.hub, "grovy:page", "pc:", USER), ["pc:a/secret-notes"])
        for g in ({"sessions": {"b": {"deny": ["page.list"]}}},            # the hub's grants
                  {"peers": {"hub/session:b": {"deny": ["page.list"]}}}):   # the peer's
            write_grants(g)
            self.assertEqual(grovyd.complete(self.hub, "grovy:page", "pc:", S("b")), [], g)
            self.assertEqual(grovyd.complete(self.hub, "grovy:page", "", S("b"), "pc"), [], g)
            self.assertEqual(grovyd.complete(self.hub, "grovy:page", "pc:", S("a")), ["pc:a/secret-notes"], g)
        write_grants({"sessions": {"b": {"deny": ["session.list"]}}})
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "pc:", S("b")), [])
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "", S("b")), [])   # this machine's too
        drop_grants()
        self.assertNotIn("pc:a", self.hub.registry.complete(self.hub, "grovy:session", "", S("b")))   # not the hub's lists
        self.assertIn("pc:a", self.hub.registry.complete(self.hub, "grovy:session", "", USER))
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "pc:", S("b")), ["pc:a"])   # asked of pc, as b
        self.assertEqual(grovyd.complete(self.hub, "grovy:rule", "", S("b"), "pc"), [])   # no listing command: the user's
        self.assertEqual(grovyd.complete(self.hub, "grovy:session", "", registry.Caller("peer:hub/session:a"), "pc"), [])
        # straight to the peer's route, as a hub caller its grants deny
        write_grants({"peers": {"hub/session:b": {"deny": ["page.list"]}}})
        r = urllib.request.Request(f"http://127.0.0.1:{self.phttpd.server_address[1]}/api/peer/complete?type=grovy:page"
                                   "&prefix=", headers={"Authorization": "Bearer " + PEER_TOKEN,
                                                        peercmds.HEADER: "hub/session:b"})
        with urllib.request.urlopen(r, timeout=5) as f:
            self.assertEqual(json.load(f)["result"], [])


class TestCliThroughHub(PeerLink):
    """Review: `grovy kill/new/resume/rename/forget pc:NAME` went straight to the peer with its token, so they ran
    there as you, past the hub's grants (`grovy session stop pc:x` refused, `grovy kill pc:x` did it). While grovyd
    answers they are its commands; only with grovyd down does the CLI go there itself."""

    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        from grovylib import cli, identity
        self.cli = cli
        self.hub.panes = identity.Panes(self.hub.dir, lambda: {})   # this process: "local" on the shared socket
        self.env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.hub.dir})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("GROVY_SESSION", None)
        os.environ.pop("CCS_SESSION", None)
        self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.main.store, self.main.url = self.hub, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.main.shutdown(), self.main.server_close()))
        p = mock.patch.object(peers, "config_path", lambda: self.conf)
        p.start()
        self.addCleanup(p.stop)
        self.peer.kill = mock.Mock(return_value=(200, "killed"))

    def run_cli(self, argv):
        err, out = io.StringIO(), io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", out):
            try:
                code = self.cli.main(argv)
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    def test_kill_on_another_machine_goes_through_the_hubs_grants(self):
        write_grants({"deny": ["*(pc)", "*(pc:*)"]})
        code, err = self.run_cli(["kill", "pc:a"])
        self.assertNotEqual(code, 0, err)
        self.assertIn("pc", err)
        self.peer.kill.assert_not_called()
        drop_grants()
        code, err = self.run_cli(["kill", "pc:a"])
        self.assertEqual(code, 0, err)
        self.peer.kill.assert_called_once()

    def test_resume_rename_new_on_another_machine_are_yours_alone(self):
        for argv in (["resume", "pc:a"], ["rename", "pc:a", "b"], ["new", "pc:x", "/pc/x"]):
            code, err = self.run_cli(argv)
            self.assertNotEqual(code, 0, argv)
            self.assertIn("grovy shell pc", err, argv)
        self.life.resume.assert_not_called()

    def test_attach_and_logs_refused_inside_a_session(self):
        with mock.patch.dict(os.environ, {"GROVY_SESSION": "me"}):
            for argv in (["attach", "pc:a"], ["logs", "pc:a"]):
                code, err = self.run_cli(argv)
                self.assertNotEqual(code, 0)
                self.assertIn("not from inside a grovy session", err)


class TestMachineCli(unittest.TestCase):
    """`--machine pc` (grovy NOUN VERB, grovy help, grovy call) and `machine=` (grovy.call) reach the daemon."""

    def run_cli(self, fn):
        from contextlib import redirect_stdout
        from grovylib import cmdcli, cmdclient
        sent = []

        def req(msg, timeout=30.0):
            sent.append(msg)
            if msg.get("name") == "command.get":
                return {"result": {"name": "session.list", "doc": "x", "args": {"type": "object", "properties": {}},
                                   "positional": []}}
            return {"result": [{"name": "pc:a", "doc": "x"}] if msg.get("name") == "command.list" else []}
        with mock.patch.object(cmdclient, "request", req), mock.patch.object(cmdcli, "request", req), \
                redirect_stdout(io.StringIO()):
            code = fn(cmdcli, cmdclient)
        return code, sent

    def test_machine_reaches_every_message(self):
        code, sent = self.run_cli(lambda c, _: c.dispatch(["session", "list", "--machine", "pc"], set()))
        self.assertEqual(code, 0)
        self.assertEqual([(m["name"], m.get("machine")) for m in sent], [("command.get", "pc"), ("session.list", "pc")])
        code, sent = self.run_cli(lambda c, _: c.cmd_help(types.SimpleNamespace(what=[], json=True, machine="pc")))
        self.assertEqual([(m["name"], m.get("machine")) for m in sent], [("command.list", "pc")])
        code, sent = self.run_cli(lambda c, _: c.cmd_call(types.SimpleNamespace(
            name="session.list", args=None, timeout="5", compact=True, machine="pc")))
        self.assertEqual([m.get("machine") for m in sent], ["pc"])
        code, sent = self.run_cli(lambda _, cc: cc.call("session.list") and 0)
        self.assertNotIn("machine", sent[0])   # none given: this machine's, the message as before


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


    def test_machine_without_peers_json(self):
        with mock.patch.object(sessions, "registry", lambda: {}):
            st = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
            st.reconcile()
            st.peers = peers.Peers(st, path=os.path.join(TMP, "none", "peers.json"))
            st.peers.reload()
            with self.assertRaises(registry.CmdError) as c:
                st.registry.call(st, "session.list", {}, registry.Caller.user(), machine="pc")
            self.assertEqual(c.exception.code, "not_found")
            with self.assertRaises(registry.CmdError) as c:   # a pc: name, as before: no such machine here
                st.registry.call(st, "session.get", {"session": "pc:a"}, registry.Caller.user())
            self.assertEqual(c.exception.code, "unavailable")
            self.assertEqual(st.registry.call(st, "session.get", {"session": "a"}, registry.Caller.user())
                             ["session"]["name"], "a")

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


class TestProxyHandles(unittest.TestCase):
    def test_one_peers_flood_never_evicts_anothers(self):
        """Review: the cap on hub handles is per peer, so one machine's result full of handles can't evict the
        handles every other caller holds for another machine."""
        h = peercmds.Handles()
        with mock.patch.object(peercmds, "PROXY_MAX", 50):
            keep = [h.new("good", "stream", f"{i:032x}", {"caller": {"principal": "user"}}) for i in range(10)]
            for i in range(200):
                h.new("evil", "stream", f"{i:032x}", {"caller": {"principal": "user"}})
            self.assertTrue(all(h.get(x) is not None for x in keep))
            self.assertEqual(sum(1 for x in h.by_id.values() if x.peer == "evil"), 50)
            self.assertEqual(h.count, {"good": 10, "evil": 50})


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

    def test_conversations(self):
        d = peers.rewrite_conversations("pc", {"conversations": [{"open_in": "grovy:foo"}, {"open_in": "terminal"}]})
        self.assertEqual([c["open_in"] for c in d["conversations"]], ["grovy:pc:foo", "terminal"])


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
