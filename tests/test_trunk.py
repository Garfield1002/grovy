"""Trunk-only mode (grovylib/trunk.py): no sessions of its own, nothing that could start one is even loaded."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import _base as base   # shared bootstrap (private state, config)

from grovylib import cleanup, client, core, install, peers, sessions, setupflow, store, tmuxctl, tui  # noqa: E402

ROOT = base.ROOT
# Everything that runs, or reaches, a session of this computer's. None may be imported by a trunk-only daemon.
LOCAL = ("store", "sessions", "manage", "tmuxctl", "claude", "terminal", "projects", "oom", "newproject", "commands",
         "update", "issues", "prompts", "perms", "steps", "sidequery")
MINE = "def setup(grovy):\n    grovy.route('GET', 'hello', lambda request: {'hi': 1})\n"   # a user's own plugin


REAL_RUN = subprocess.run   # the setup tests below replace subprocess.run for every module, this one included


def run(args, **env):
    e = {**os.environ, **env}
    return REAL_RUN([sys.executable, *args], capture_output=True, text=True, timeout=60, cwd=ROOT, env=e)


class Gateway(unittest.TestCase):
    """A real trunk-only daemon (`grovy.py serve`, as the service runs it) on a private state dir and config home."""
    peers_conf = None   # written to its peers.json before it starts
    extra_env = {}

    @classmethod
    def prepare(cls):
        """Before the daemon starts: cls.dir exists. Set peers_conf and extra_env, or put files in cls.dir/cfg/grovy."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="gt-", dir="/tmp")
        cls.addClassCleanup(shutil.rmtree, cls.dir, ignore_errors=True)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.port = s.getsockname()[1]
        s.close()
        cls.prepare()
        cls.env = {"GROVY_STATE_DIR": cls.dir, "XDG_CONFIG_HOME": os.path.join(cls.dir, "cfg"), "GROVY_TLS": "off",
                   "GROVY_TRUNK_ONLY": "1", "GROVY_UPDATE_CHECK": "off", **cls.extra_env}
        if cls.peers_conf:
            peers.write_config(cls.peers_conf, os.path.join(cls.dir, "cfg", "grovy", "peers.json"))
        env = {**os.environ, **cls.env}
        env.pop("GROVY_HOME", None)
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "grovy.py"), "serve", "--port", str(cls.port),
                                     "--bind", "127.0.0.1"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
        cls.addClassCleanup(cls.stop)   # also when the daemon below doesn't come up
        tok = os.path.join(cls.dir, "token")
        for _ in range(100):
            if os.path.exists(tok) and cls.try_get("/api/sessions")[0] == 200:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("the trunk-only daemon didn't start")

    @classmethod
    def stop(cls):
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.proc.stderr.close()

    @classmethod
    def token(cls):
        with open(os.path.join(cls.dir, "token")) as f:
            return f.read().strip()

    @classmethod
    def try_get(cls, path):
        return cls.call(path)

    @classmethod
    def call(cls, path, body=None, headers=()):
        try:
            tok = cls.token()
        except OSError:
            return 0, {}
        req = urllib.request.Request(f"http://127.0.0.1:{cls.port}{path}", headers={"Cookie": f"grovy_token={tok}",
                                     "X-Grovy": "1", **dict(headers)})
        if body is not None:
            req.data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            with e:
                try:
                    return e.code, json.loads(e.read() or b"{}")
                except ValueError:
                    return e.code, {}
        except OSError:
            return 0, {}


class TestTrunkOnly(Gateway):
    @classmethod
    def prepare(cls):   # before the daemon starts: it loads its plugins once
        os.makedirs(os.path.join(cls.dir, "cfg", "grovy", "plugins"))
        with open(os.path.join(cls.dir, "cfg", "grovy", "plugins", "mine.py"), "w") as f:
            f.write(MINE)

    def test_no_session_module_is_loaded(self):
        r = run(["-c", "import grovyd, sys; print(' '.join(m for m in sys.modules if m.startswith('grovylib.')))"],
                GROVY_TRUNK_ONLY="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        loaded = {m.split(".")[1] for m in r.stdout.split()}
        self.assertEqual(loaded & set(LOCAL), set())
        self.assertIn("peers", loaded)   # and what it is for is
        r = run(["-c", "import grovyd, sys; print('grovylib.store' in sys.modules)"], GROVY_TRUNK_ONLY="0")
        self.assertEqual(r.stdout.strip(), "True")   # the flag, not the code, is what keeps them out

    def test_lists_nothing_of_its_own_and_says_so(self):
        code, res = self.call("/api/sessions")
        self.assertEqual((code, res["sessions"], res["trunk_only"]), (200, [], True))
        self.assertEqual(self.call("/api/permissions"), (200, {"permissions": []}))
        self.assertEqual(self.call("/api/update"), (200, {"enabled": False}))

    def test_info_says_what_it_is_and_nothing_secret(self):
        for _ in range(100):   # plugins load a moment after the page is up
            code, res = self.call("/api/info")
            if res.get("plugins"):
                break
            time.sleep(0.1)
        self.assertEqual((code, res["role"], res["api"]), (200, "trunk-only", 1))
        self.assertEqual(res["plugins"], [{"name": "push", "builtin": True}, {"name": "unread", "builtin": True}])   # a gateway runs push and unread only
        self.assertEqual(res["plugins_failed"], [])
        names = [e["name"] for e in res["extensions"]]
        self.assertIn("idle", names)   # reachable from a gateway: its entry opens Machines
        self.assertNotIn("updates", names)   # hidden, by its registered name
        self.assertFalse(res["terminal"])
        self.assertEqual(self.call("/api/info", headers={"X-Grovy": ""})[0], 403)
        for secret in (self.token(), self.dir):
            self.assertNotIn(secret, json.dumps(res))

    def test_every_local_session_route_is_refused(self):
        for method, path in [("GET", "/api/sessions/a"), ("GET", "/api/sessions/a/history?q=x"),
                             ("GET", "/api/sessions/a/screen?lines=5"), ("GET", "/api/projects"),
                             ("GET", "/api/model"), ("GET", "/api/conversations?path=/"), ("GET", "/api/issues/projects"),
                             ("POST", "/api/sessions"), ("POST", "/api/sessions/a/prompts"),
                             ("POST", "/api/sessions/a/resume"), ("POST", "/api/sessions/a/kill"),
                             ("POST", "/api/permissions/abc/decision"), ("POST", "/api/projects/new"),
                             ("POST", "/api/issues"), ("POST", "/api/model"), ("POST", "/api/report")]:
            with self.subTest(path=path):
                code, res = self.call(path, {"name": "a", "path": "/tmp"} if method == "POST" else None)
                self.assertEqual(code, 403)
                self.assertIn("trunk-only", res["error"])

    def test_uploads_and_terminals_are_refused(self):
        for path in ("/api/sessions/a/attachments", "/api/issues/attachments", "/api/report/screenshot",
                     "/api/sessions/a/terminal", "/api/shell"):
            with self.subTest(path=path):
                req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=b"x", headers={
                    "Cookie": "grovy_token=" + self.token(),
                    "Content-Type": "application/octet-stream", "X-Grovy": "1", "Upgrade": "grovy-terminal"})
                with self.assertRaises(urllib.error.HTTPError) as c:
                    urllib.request.urlopen(req, timeout=5)
                c.exception.close()
                self.assertEqual(c.exception.code, 403)

    def test_hooks_and_the_cli_socket_get_a_refusal_not_a_session(self):
        env = {**os.environ, **self.env}
        env.pop("GROVY_HOME", None)
        with mock.patch.dict(os.environ, env):
            for msg in ({"type": "hook", "session": "a", "event": {"hook_event_name": "Stop"}},
                        {"type": "page", "op": "ls", "session": "a"}, {"type": "rename", "old": "a", "new": "b"}):
                with self.subTest(type=msg["type"]):
                    self.assertIn("trunk-only", base.client.sock_request(msg, timeout=5)["error"])
            st = base.client.sock_request({"type": "status"}, timeout=5)
        self.assertEqual((st["sessions"], st["trunk_only"], st["claude"]), ({}, True, None))

    def test_push_is_still_there_but_the_users_plugins_are_not(self):
        for _ in range(100):   # plugins load after the page is up
            code, res = self.call("/api/x/push/key")
            if code != 503:
                break
            time.sleep(0.1)
        self.assertNotEqual(code, 403)   # a plugin route, not a refused local one
        self.assertNotIn("trunk-only", json.dumps(res))
        for path in ("/api/x/git/status", "/api/x/mine/hello"):   # the other built-ins are not loaded, nor the user's own
            code, res = self.call(path)                           # (they act on local sessions): not this machine's
            self.assertEqual((code, res.get("code")), (404, "no-plugin"), path)
        self.assertEqual(self.call("/api/x/push/nothing-here")[1].get("code"), None)   # a missing route of a loaded one


@base.slow   # a real peer HTTP server and a forwarder, as test_peers: skipped under GROVY_FAST
class TestTrunkOnlyWithPeer(Gateway):
    """What the gateway is for: another machine's sessions, acted on through it, and its notifications passed on."""

    @classmethod
    def prepare(cls):
        from test_peers import Forwarder, PEER_TOKEN, install_echo, serve   # not at the top: its test classes stay out of this module
        reg = mock.patch.object(sessions, "registry", lambda: {})
        reg.start()
        cls.addClassCleanup(reg.stop)
        life = mock.Mock()
        life.trusted_projects.return_value = ["/x"]
        cls.keys = []
        cls.peer = store.Store(tempfile.mkdtemp(dir=base.TMP), tmux_live=lambda: {"a": "%1"},
                               paste=lambda *a, **k: None, key=lambda n, k: cls.keys.append((n, k)), lifecycle=life)
        cls.peer.reconcile()
        cls.peer.ingest("a", base.ev("SessionStart", source="startup", cwd="/pc/a"))
        cls.peer_notified = []
        cls.peer.notifier = types.SimpleNamespace(send=lambda *a: cls.peer_notified.append(a))   # the graft's own
        install_echo(cls.peer, "pc")   # a plugin only the peer has
        phttpd = serve(cls.peer, PEER_TOKEN)
        cls.addClassCleanup(phttpd.shutdown)
        sock = os.path.join(cls.dir, "pc.sock")
        fwd = Forwarder(sock, phttpd.server_address[1])
        cls.addClassCleanup(fwd.stop)
        cls.peers_conf = {"pc": {"socket": sock, "token": PEER_TOKEN, "tls": False}}
        cls.notified = os.path.join(cls.dir, "notified")
        rec = os.path.join(cls.dir, "rec.sh")   # GROVY_NOTIFY_CMD is run without a shell
        with open(rec, "w") as f:
            f.write(f"#!/bin/sh\ncat >> {cls.notified}\n")
        os.chmod(rec, 0o700)
        cls.extra_env = {"GROVY_NOTIFY_CMD": rec}

    def online(self):
        for _ in range(100):   # the link comes up a moment after the daemon
            code, res = self.call("/api/sessions")
            if [p["state"] for p in res.get("peers", [])] == ["online"] and res["sessions"]:
                break
            time.sleep(0.1)
        return res

    def test_its_sessions_are_listed_and_acted_on_but_none_start_here(self):
        res = self.online()
        self.assertEqual(([s["name"] for s in res["sessions"]], res["trunk_only"]), (["pc:a"], True))
        self.assertEqual(self.call("/api/sessions/pc:a")[0], 200)
        code, res = self.call("/api/projects?peer=pc")
        self.assertEqual((code, [p["path"] for p in res["projects"]]), (200, ["/x"]))
        code, res = self.call("/api/sessions/pc:a/interrupt", {})   # the peer's own answer: it is idle
        self.assertEqual(code, 409)
        self.assertIn("pc:", res["error"])
        code, res = self.call("/api/sessions", {"name": "x", "path": "/tmp"})   # a name without a machine is this one's
        self.assertEqual(code, 403)
        self.assertIn("trunk-only", res["error"])

    def test_plugin_routes_reach_the_machine_asked_for_and_only_that_one(self):
        self.online()
        code, res = self.call("/api/x/echo/hello?a=1", headers={"X-Grovy-Machine": "pc"})
        self.assertEqual((code, res), (200, {"where": "pc", "query": {"a": "1"}}))
        code, res = self.call("/api/x/echo/echo", {"n": 1}, headers={"X-Grovy-Machine": "pc"})
        self.assertEqual((code, res), (200, {"where": "pc", "body": {"n": 1}}))
        code, res = self.call("/api/x/echo/hello")   # no machine: the gateway's own plugins, which lack it
        self.assertEqual((code, res.get("code")), (404, "no-plugin"))
        code, res = self.call("/api/x/nope/hello", headers={"X-Grovy-Machine": "pc"})   # the machine lacks it: the code comes through
        self.assertEqual((code, res.get("code")), (404, "no-plugin"))
        self.assertEqual(self.call("/api/x/echo/hello", headers={"X-Grovy-Machine": "nope"})[0], 404)
        self.assertEqual(self.call("/api/x/echo/hello", headers={"X-Grovy-Machine": "pc", "X-Grovy": "0"})[0], 403)

    def test_a_machines_settings_are_read_and_set_through_the_gateway(self):
        self.online()
        with tempfile.TemporaryDirectory(dir=base.TMP) as d, mock.patch.dict(os.environ, {"GROVY_STATE_DIR": d}):   # the peer is this process
            code, res = self.call("/api/config?peer=pc")
            self.assertEqual(code, 200)
            self.assertEqual({x["key"] for x in res["settings"]}, {"idle.on", "idle.minutes", "model.default"})
            code, res = self.call("/api/config", {"peer": "pc", "values": {"idle.on": True, "idle.minutes": 15}})
            self.assertEqual(code, 200)
            self.assertEqual({x["key"]: x["value"] for x in res["settings"]}["idle.minutes"], 15)
            self.assertEqual(base.appearance.extensions_off(), [])   # on, on the peer
            self.assertEqual(self.call("/api/config", {"peer": "pc", "key": "terminal", "value": True})[0], 400)
            code, res = self.call("/api/model?peer=pc")
            self.assertEqual((code, res["model"]), (200, None))
            self.assertEqual(self.call("/api/model", {"peer": "pc", "model": "claude-haiku-5-5"})[1]["model"], "claude-haiku-5-5")
        self.assertEqual(self.call("/api/config?peer=nope")[0], 404)

    def test_the_gateways_own_settings_are_none_and_it_never_runs_a_machines_on_itself(self):
        code, res = self.call("/api/config")
        self.assertEqual((code, res["settings"]), (200, []))
        self.assertTrue(res["readonly"])
        self.assertEqual(self.call("/api/config", {"key": "idle.on", "value": True})[0], 400)
        self.assertEqual(self.call("/api/model")[0], 403)   # no model of its own: its page opens the machine's
        self.assertEqual(self.call("/api/update?peer=pc")[0], 404)   # not proxied, so not answered by the gateway

    def test_its_notifications_reach_the_gateways_notifier(self):
        self.online()
        self.peer.ingest("a", base.ev("UserPromptSubmit", prompt="hi"))
        self.peer.ingest("a", base.ev("Stop"))
        for _ in range(100):
            if os.path.exists(self.notified):
                break
            time.sleep(0.1)
        time.sleep(0.5)   # a second copy would be here by now
        with open(self.notified) as f:
            self.assertEqual(f.read().count("[pc:a] finished"), 1)   # the gateway told it, once
        self.assertEqual(len(self.peer_notified), 1)   # the graft's own notifier still ran (only its push is the hub's)

    def test_grovy_config_here_and_on_the_graft(self):
        """`grovy config` on a gateway (socket allowed) and `grovy config pc:` through the link."""
        self.online()
        env = {**os.environ, **self.env}
        env.pop("GROVY_HOME", None)

        def cfg(*args):
            return subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), "config", *args], env=env, cwd=ROOT,
                                  capture_output=True, text=True, timeout=30)
        r = cfg()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no settings", r.stdout)   # a gateway has none of its own
        self.assertIn("terminal", r.stdout)
        self.assertEqual(cfg("idle.on", "on").returncode, 1)
        r = cfg("pc:")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("idle.minutes", r.stdout)
        r = cfg("pc:", "idle.minutes", "7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(cfg("pc:", "idle.minutes").stdout.strip(), "7")
        self.assertEqual(cfg("pc:", "idle.minutes", "0").returncode, 1)
        self.assertEqual(cfg("nope:").returncode, 1)


class TestTrunkOnlyPage(unittest.TestCase):
    def page(self, trunk):
        with mock.patch.object(base.grovyd, "TRUNK_ONLY", trunk):
            return base.grovyd.load_index()[0].decode()

    def test_extensions_that_only_act_on_this_machine_are_not_offered_on_a_gateway(self):
        """Idle timeout asked the idle plugin (not loaded there) for its setting: 'Couldn't read the setting: not found',
        and a switch for it in Extensions that could do nothing."""
        gw, normal = self.page(True), self.page(False)
        by_name = {base.grovyd.ext_name(p): p for p in base.grovyd.builtin_extensions()}
        for name in base.grovyd.TRUNK_HIDDEN:
            with self.subTest(name=name):
                self.assertIn(name, by_name)   # the registered name, not the file's: update.js registers "updates"
                with open(by_name[name], encoding="utf-8") as f:
                    tail = f.read().rstrip()[-200:]   # the file's own text: not every one is a named extension
                self.assertIn(tail, normal)   # a normal trunk is unchanged
                self.assertNotIn(tail, gw)
        self.assertEqual(by_name["updates"], os.path.join(ROOT, "extensions", "update.js"))
        self.assertIn('<meta name="grovy-trunk-only" content="1">', gw)   # what the page hides on a gateway (grovy.trunkOnly)
        self.assertNotIn('<meta name="grovy-trunk-only"', normal)
        self.assertIn('grovy.extension("git"', gw)   # per-session ones go through the runner's plugins
        self.assertLess(len(gw), len(normal))

    def test_issues_projects_and_report_are_offered_on_a_gateway(self):
        """They run on a machine the user picks (peer=), so a gateway ships them; only Updates stays local."""
        gw = self.page(True)
        for name in ("issues", "projects", "report"):
            self.assertIn(f'grovy.extension("{name}"', gw)
        self.assertEqual(base.grovyd.TRUNK_HIDDEN, {"updates"})

    def test_idle_is_reachable_from_a_gateway_and_on_unless_switched_off(self):
        """Idle was hidden on a gateway, so a graft's could only be set on the graft's own page."""
        self.assertIn('grovy.extension("idle"', self.page(True))
        self.assertIn('grovy.extension("machines"', self.page(True))
        with mock.patch.object(base.grovyd.core, "trunk_only", return_value=True):
            self.assertNotIn("idle", base.appearance.extensions_off())   # a shortcut to Machines, not a hidden feature
        with mock.patch.object(base.grovyd.core, "trunk_only", return_value=False):
            self.assertIn("idle", base.appearance.extensions_off())   # a computer with sessions: off until switched on

    def test_idle_switched_on_at_a_gateway_stays_off_once_it_runs_sessions(self):
        """Idle toggled off and on at a gateway was kept as switched on: the computer, made a trunk with sessions later,
        auto-stopped them without anyone choosing it there."""
        a = base.appearance
        try:
            with mock.patch.object(a.core, "trunk_only", return_value=True):
                self.assertEqual(a.set_extension("idle", False)[0], 200)
                self.assertEqual(a.set_extension("idle", True)[0], 200)
                self.assertNotIn("idle", a.extensions_off())
            with mock.patch.object(a.core, "trunk_only", return_value=False):
                self.assertIn("idle", a.extensions_off())
        finally:
            for p in (a.extensions_off_path(), a.extensions_on_path()):
                if os.path.exists(p):
                    os.remove(p)


class TestTrunkOnlyPageSource(unittest.TestCase):
    def test_model_checks_trunk_only_and_the_github_inbox_does_not(self):
        """⚙ → Model got the trunk-only 403 and the GitHub inbox 'restart grovy' on a gateway, every time."""
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            page = f.read()
        with open(os.path.join(ROOT, "extensions", "github.js"), encoding="utf-8") as f:
            gh = f.read()
        self.assertIn('document.querySelector(\'meta[name="grovy-trunk-only"]\')', page)
        self.assertRegex(page, r"const modelCmd = \(\) => [^\n]*\n\s*: trunkOnly \? null")   # never on a gateway (Machines has it)
        self.assertIn("get trunkOnly()", page)
        self.assertRegex(gh, r'\n\s*grovy\.menu\("GitHub pull requests"')
        self.assertNotIn("trunkOnly", gh)   # the inbox asks every machine instead (TestInboxAcrossMachines)


class TestTrunkOnlySetup(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=base.TMP)   # setup touches ~/.local/bin, the unit and the record: none of them real
        self.runs = []

        def fake_run(argv, **kw):
            self.runs.append(argv)
            out = "active\n" if argv[:3] == ["systemctl", "--user", "is-active"] else ""
            if argv[:2] == ["loginctl", "show-user"]:
                out = "Linger=yes\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        for p in (mock.patch.dict(os.environ, {"HOME": self.home, "GROVY_STATE_DIR": os.path.join(self.home, "st-grovy"),
                                               "XDG_CONFIG_HOME": os.path.join(self.home, "cfg"),
                                               "XDG_DATA_HOME": os.path.join(self.home, "data")}),
                  mock.patch.object(setupflow, "UNIT", os.path.join(self.home, "grovy.service")),
                  mock.patch.object(setupflow.subprocess, "run", fake_run),
                  mock.patch.object(install.subprocess, "run", fake_run),
                  mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError))):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("GROVY_TRUNK_ONLY", None)   # (undone with the rest of the environment)
        self.marker = os.path.join(core.config_dir(), "trunk-only")
        os.makedirs(core.config_dir(), exist_ok=True)

    def apply(self, steps):
        for _, fn in steps:
            fn()

    def plan(self, **kw):
        return setupflow.plan_trunk("127.0.0.1", 7390, False, True, install.read_record(), **kw)

    def labels(self, steps):
        return " | ".join(l for l, _ in steps if l)

    def test_setup_writes_the_marker_and_cleanup_removes_it(self):
        self.assertFalse(core.trunk_only())
        self.apply(setupflow.plan_trunk("127.0.0.1", 7390, False, False, {}, trunk_only=True))
        self.assertTrue(core.trunk_only())
        self.assertTrue(install.read_record()["trunk_only"])
        with mock.patch.object(cleanup, "_unit_path", lambda n: os.path.join(base.TMP, n + ".service")):   # not the real ~
            steps, _ = cleanup.plan(install.read_record(), False)
        self.assertIn("remove the gateway marker", " ".join(str(l) for l, _ in steps))
        self.apply([s for s in steps if "gateway marker" in str(s[0])])
        self.assertFalse(core.trunk_only())

    def test_cleanup_finds_the_marker_in_the_home_setup_ran_with(self):
        other = tempfile.mkdtemp(dir=base.TMP)   # setup ran with GROVY_HOME=other; cleanup doesn't have it
        open(os.path.join(other, "trunk-only"), "w").close()
        with mock.patch.object(cleanup, "_unit_path", lambda n: os.path.join(base.TMP, n + ".service")):
            steps, _ = cleanup.plan({"trunk_only": True, "home": other}, False)
        self.assertIn("remove the gateway marker", " ".join(str(l) for l, _ in steps))

    def test_setting_up_a_normal_trunk_again_takes_the_marker_off(self):
        open(self.marker, "w").close()
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, False, {"trunk_only": True})
        self.apply(steps)
        self.assertFalse(core.trunk_only())

    def test_a_gateway_that_becomes_a_graft_runs_sessions_again(self):
        """Its own grovy would otherwise start trunk-only (no sessions, hooks refused), and cleanup, finding the record
        without trunk_only, would leave the marker."""
        open(self.marker, "w").close()
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, False, {"trunk_only": True}, role="graft", terminal=True)
        self.assertIn("no longer a gateway", self.labels(steps))
        self.apply(steps)
        self.assertFalse(core.trunk_only())

    def test_the_service_restarts_when_the_mode_changes_and_not_otherwise(self):
        """The marker is read when the daemon starts: a running one keeps its old mode (a trunk-only one refuses every
        hook, so sessions a normal trunk then starts are blind) until something restarts it."""
        self.apply(self.plan())
        self.assertEqual(self.plan(), [])
        to_gateway = self.plan(trunk_only=True)
        self.assertIn("start grovy", self.labels(to_gateway))
        self.apply(to_gateway)
        self.assertEqual(self.plan(trunk_only=True), [])   # same answers: nothing, and no restart
        back = self.plan()
        self.assertIn("no longer a gateway", self.labels(back))
        self.assertIn("start grovy", self.labels(back))

    def test_a_gateway_needs_neither_tmux_nor_claude(self):
        with mock.patch.object(setupflow.shutil, "which", lambda n: None), \
                mock.patch.object(tui, "fail"), mock.patch.object(tui, "ok"), mock.patch.object(tui, "warn"):
            setupflow.checks(sessions=False)   # would exit on a missing tmux
            with self.assertRaises(SystemExit):
                setupflow.checks()

    def test_the_marker_is_read_unless_the_environment_says_otherwise(self):
        self.assertFalse(core.trunk_only())
        open(self.marker, "w").close()
        self.assertTrue(core.trunk_only())
        with mock.patch.dict(os.environ, {"GROVY_TRUNK_ONLY": "0"}):
            self.assertFalse(core.trunk_only())   # the way to start one normal daemon on a gateway's files
        with mock.patch.dict(os.environ, {"GROVY_TRUNK_ONLY": ""}):
            self.assertTrue(core.trunk_only())
        os.unlink(self.marker)
        with mock.patch.dict(os.environ, {"GROVY_TRUNK_ONLY": "1"}):
            self.assertTrue(core.trunk_only())

    def test_the_cli_refuses_local_sessions_but_not_the_rest(self):
        open(self.marker, "w").close()
        r = run(["grovy.py", "new", "a", "/tmp"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("trunk-only", r.stderr)
        self.assertEqual(run(["grovy.py", "peer", "ls"]).returncode, 0)

    def test_tmux_missing_is_no_sessions_not_a_crash_on_a_gateway(self):
        open(self.marker, "w").close()
        with mock.patch.object(tmuxctl.subprocess, "run", side_effect=FileNotFoundError("tmux")):
            self.assertEqual(tmuxctl.tmux_managed(), {})
            self.assertFalse(tmuxctl.tmux_alive("a"))

    def test_tmux_missing_is_not_no_sessions_on_a_normal_trunk(self):
        """Review: tmux gone from the daemon's PATH read as "no sessions", so reconcile marked every running session
        exited (and expired its permissions). Off a gateway the error must reach reconcile's caller, which skips."""
        life = mock.Mock()
        life.trusted_projects.return_value = []
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/x"}}):
            s = store.Store(tempfile.mkdtemp(dir=base.TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a, **k: None,
                            key=lambda n, k: None, lifecycle=life)
            s.reconcile()
            s.ingest("a", base.ev("SessionStart", source="startup", cwd="/x"))
            self.assertEqual(s.sessions["a"]["state"], "idle")
            s.tmux_live = tmuxctl.tmux_managed
            with mock.patch.object(tmuxctl.subprocess, "run", side_effect=FileNotFoundError("tmux")):
                with self.assertRaises(FileNotFoundError):
                    s.reconcile()
            self.assertEqual(s.sessions["a"]["state"], "idle")

    def test_the_cli_works_on_a_computer_without_tmux(self):
        """A gateway has none: ls, doctor and cleanup used to end in a traceback from the first tmux call, and
        `kill NAME` (which first asks whether NAME is here) never got to say why it can't."""
        open(self.marker, "w").close()
        bare = {"PATH": "/nonexistent", "GROVY_SESSION": ""}   # (cleanup refuses to run inside a session)
        r = run(["grovy.py", "ls", "--here"], **bare)
        self.assertEqual((r.returncode, "Traceback" in r.stderr), (0, False), r.stderr)
        for argv in (["kill", "foo"], ["logs", "foo"], ["attach", "foo"]):
            with self.subTest(argv=argv):
                r = run(["grovy.py", *argv], **bare)
                self.assertEqual((r.returncode, "Traceback" in r.stderr), (1, False), r.stderr)
                self.assertIn("trunk-only", r.stderr)
        r = run(["grovy.py", "doctor"], **bare)
        self.assertEqual((r.returncode, "Traceback" in r.stderr, "FAIL" in r.stdout), (0, False, False), r.stdout + r.stderr)
        r = run(["grovy.py", "cleanup", "--dry-run", "-y"], **bare)
        self.assertEqual((r.returncode, "Traceback" in r.stderr), (0, False), r.stderr)

    def test_a_gateways_next_steps_dont_send_you_to_grovy_new(self):
        said = []
        with mock.patch.object(tui, "say", lambda *a, **k: said.append(" ".join(map(str, a)))):
            setupflow.next_steps(True)
            gateway, said[:] = " ".join(said), []
            setupflow.next_steps()
        self.assertNotIn("grovy new", gateway)
        self.assertIn("Graft", gateway)
        self.assertIn("grovy new", " ".join(said))

    def test_a_gateway_cant_also_be_a_graft(self):
        r = run(["grovy.py", "setup", "--role", "graft", "--trunk-only", "--dry-run", "-y"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("--trunk-only", r.stderr)

    def test_a_gateway_without_openssl_is_warned_not_stopped(self):
        """The push plugin (a gateway's notifications) signs with the openssl command."""
        warned = []
        with mock.patch.object(setupflow.shutil, "which", lambda n: None), mock.patch.object(tui, "fail"), \
                mock.patch.object(tui, "ok"), mock.patch.object(tui, "warn", lambda m, *a, **k: warned.append(m)):
            setupflow.checks(sessions=False)   # no SystemExit: only a warning
        self.assertTrue(any("openssl" in w for w in warned), warned)

    def test_turning_a_computer_with_running_sessions_into_a_gateway_warns(self):
        """Review: they would run on, unlisted, with every hook refused (their permission requests wait in the terminal)."""
        fake = tempfile.mkdtemp(dir=base.TMP)
        tm = os.path.join(fake, "tmux")   # `tmux list-panes`: one managed session of this state dir
        with open(tm, "w") as f:
            f.write(f"#!/bin/sh\nprintf 'grovy-a\\ta\\t%%1\\t{os.environ['GROVY_STATE_DIR']}\\n'\n")
        os.chmod(tm, 0o700)
        args = ["grovy.py", "setup", "--trunk-only", "--dry-run", "-y", "--no-service", "--bind", "127.0.0.1",
                "--port", "7399", "--no-https"]
        r = run(args, PATH=fake + os.pathsep + os.environ["PATH"])
        self.assertIn("running grovy sessions (a)", r.stdout + r.stderr)
        os.unlink(tm)   # no tmux, no sessions: nothing to say
        r = run(args, PATH=fake + os.pathsep + os.environ["PATH"])
        self.assertNotIn("running grovy sessions", r.stdout + r.stderr)


class TestTrunkOnlyEntryPoint(unittest.TestCase):
    def test_grovy_serve_itself_loads_no_session_module(self):
        """The service runs `grovy serve`, not `import grovyd`: it must not go through cli.py, which imports them all."""
        r = run(["-c", "import sys, grovy, grovyd\n"
                       "grovyd.serve = lambda bind, port: print(' '.join(m for m in sys.modules "
                       "if m.startswith('grovylib.')), bind, port) or 0\n"
                       "grovy.main(['serve', '--port', '7391'])"], GROVY_TRUNK_ONLY="1", GROVY_BIND="127.0.0.1", GROVY_PORT="7333")
        self.assertEqual(r.returncode, 0, r.stderr)
        *mods, bind, port = r.stdout.split()
        self.assertEqual({m.split(".")[1] for m in mods} & (set(LOCAL) | {"cli"}), set())
        self.assertEqual((bind, port), ("127.0.0.1", "7391"))


if __name__ == "__main__":
    unittest.main()
