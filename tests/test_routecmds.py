"""Phase 7c of the commands design: what the older routes do, as commands (grovylib/routecmds.py), who may run
each, the routes still working beside them, the older CLI verbs going through them (and acting directly only when
grovyd is down), and the plugins' interactive forms."""
from _base import *  # noqa: F401,F403
from grovylib import grants, identity, registry, routecmds

S = lambda name: registry.Caller("session", name)   # noqa: E731
LOCAL = registry.Caller("local", cwd="/tmp")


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


class FakeLifecycle(manage.Lifecycle):
    def __init__(self, trusted=("/t",)):
        self.trusted, self.started, self.killed, self.resumed = list(trusted), [], [], []

    def trusted_projects(self):
        return list(self.trusted)

    def start(self, name, path, extra, grants=None, starter=None):
        self.started.append((name, path, extra, grants))

    def kill(self, name):
        self.killed.append(name)

    def resume(self, name, fresh=False):
        self.resumed.append((name, fresh))
        return f"resumed {name}"

    def conversations(self, path):
        return []

    def live_conversations(self):
        return {}


class RouteCmdCase(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        self.life = self.store.lifecycle = FakeLifecycle()

    def call(self, name, args=None, caller=None):
        return self.store.registry.call(self.store, name, args or {}, caller or registry.Caller.user())

    def err(self, name, args=None, caller=None):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception


class TestPromptCommands(RouteCmdCase):
    def test_prompt_send_queues_like_the_route(self):
        p = self.call("prompt.send", {"session": "a", "text": "hello"})
        self.assertEqual((p["session"], p["text"], p["force"]), ("a", "hello", False))
        self.assertIn(p["id"], [x["id"] for x in self.store.prompts])
        self.assertEqual(self.err("prompt.send", {"session": "a", "text": "!ls"}).code, "invalid")
        self.assertEqual(self.err("prompt.send", {"session": "zz", "text": "x"}).code, "not_found")

    def test_type_anyway_is_yours_alone(self):
        """force ("type anyway") is a consent: never from a session, a local caller or a rule, whatever grants say."""
        write_grants({"allow": ["*", "prompt.force", "prompt.send"]})
        for who in (S("b"), LOCAL):
            e = self.err("prompt.send", {"session": "a", "text": "x", "force": True}, who)
            self.assertEqual(e.code, "denied")
            self.assertIn("yours alone", e.message)
        self.assertFalse(any(p["force"] for p in self.store.prompts))
        self.assertEqual(self.store.prompts, [])
        # without force a session may (to itself, by the default grants), and the user may force
        self.call("prompt.send", {"session": "b", "text": "x"}, S("b"))
        p = self.call("prompt.send", {"session": "a", "text": "y", "force": True})
        self.assertEqual(p["text"], "y")
        self.assertFalse(p["force"], "the consent never outlives the moment it was given")

    def test_prompt_send_follows_grants(self):
        write_grants({"defaults": False, "allow": ["*"], "deny": ["prompt.send(a)"]})
        self.assertEqual(self.err("prompt.send", {"session": "a", "text": "x"}, S("b")).code, "denied")
        self.call("prompt.send", {"session": "b", "text": "x"}, S("a"))   # (without the defaults: no ask)

    def test_prompt_cancel(self):
        p = self.call("prompt.send", {"session": "a", "text": "hello"})   # (not idle: it stays queued)
        self.assertEqual(self.call("prompt.cancel", {"prompt": p["id"]}), {"prompt": p["id"], "status": "cancelled"})
        self.assertEqual(self.err("prompt.cancel", {"prompt": p["id"]}).code, "conflict")
        self.assertEqual(self.err("prompt.cancel", {"prompt": "nope"}).code, "not_found")
        self.assertEqual(self.err("prompt.cancel", {"prompt": "x" * 65}).code, "invalid")

    def test_side_question(self):
        self.assertEqual(self.err("prompt.side.send", {"session": "a", "question": "why?"}).code, "conflict")
        self.assertEqual(self.err("prompt.side.send", {"session": "a", "question": " "}).code, "invalid")


class TestSessionCommands(RouteCmdCase):
    def test_session_new_from_the_phone_needs_a_trusted_folder(self):
        e = self.err("session.new", {"name": "n1", "path": "/elsewhere"})
        self.assertEqual(e.code, "invalid")
        self.assertEqual(self.life.started, [])
        r = self.call("session.new", {"name": "n1", "path": "/t", "ask": True, "model": "opus"})
        self.assertEqual(r["status"], "started")
        self.assertEqual(self.life.started, [("n1", "/t", ["--permission-mode", "default", "--model", "opus"], None)])
        self.assertEqual(self.err("session.new", {"name": "bad name", "path": "/t"}).code, "invalid")

    def test_session_new_from_a_terminal(self):
        """`grovy new` (a local caller, or a session): any folder, claude's own arguments, the new session's grants."""
        d = tempfile.mkdtemp(dir=TMP)
        g = {"deny": ["page.*"], "defaults": False}
        r = self.call("session.new", {"name": "n2", "path": d, "args": ["--model", "m"], "grants": g},
                      registry.Caller("local", cwd=d))
        self.assertEqual(r["path"], os.path.realpath(d))
        self.assertEqual(self.life.started, [("n2", os.path.realpath(d), ["--model", "m"], g)])
        sub = os.path.basename(d)
        caller = registry.Caller("local", cwd=os.path.dirname(d))
        self.call("session.new", {"name": "n3", "path": sub}, caller)   # relative to where the CLI ran
        self.assertEqual(self.life.started[-1][:2], ("n3", os.path.realpath(d)))
        self.assertEqual(self.err("session.new", {"name": "n4", "path": d, "grants": {"deny": ["bad rule"]}},
                                  caller).code, "invalid")

    def test_session_new_follows_grants(self):
        """A --strict session that isn't allowed session.new can no longer start an unrestricted one through grovy."""
        write_grants({"allow": ["*"], "deny": ["session.new"]})
        self.assertEqual(self.err("session.new", {"name": "n5", "path": "/t"}, S("a")).code, "denied")
        self.assertEqual(self.life.started, [])

    def test_session_restart_and_update_anyway(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))   # working: an update would cut it off
        e = self.err("session.restart", {"session": "a"})
        self.assertEqual(e.code, "conflict")
        self.assertTrue(e.message.startswith("not now: "), e.message)
        self.assertEqual(self.life.killed, [])
        r = self.call("session.restart", {"session": "a", "force": True})
        self.assertTrue(r["status"].startswith("updated"), r)
        self.assertEqual((self.life.killed, self.life.resumed), (["a"], [("a", False)]))

    def test_session_cancel_is_interrupt(self):
        self.assertEqual(self.err("session.cancel", {"session": "a"}).code, "conflict")   # nothing to interrupt
        keys = []
        self.store.key = lambda n, k: keys.append((n, k))
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.assertEqual(self.call("session.cancel", {"session": "a"}, S("a"))["status"], "interrupted")
        self.assertEqual(keys, [("a", "Escape")])

    def test_session_resume_fresh(self):
        self.call("session.resume", {"session": "a", "fresh": True})
        self.call("session.resume", {"session": "b"})
        self.assertEqual(self.life.resumed, [("a", True), ("b", False)])

    def test_history_is_yours_and_the_sessions(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="find me"))
        self.assertEqual(self.err("session.history.get", {"session": "a", "q": "find"}, S("b")).code, "denied")
        self.assertEqual(self.err("session.history.get", {"session": "a", "q": "find"}, LOCAL).code, "denied")
        got = self.call("session.history.get", {"session": "a", "q": "find"})["events"]
        self.assertEqual([e["data"]["prompt"] for e in got], ["find me"])
        self.assertEqual(self.call("session.history.get", {"session": "a", "q": "find"}, S("a"))["events"][0]["type"],
                         "UserPromptSubmit")
        self.assertEqual(self.err("session.history.get", {"session": "a"}).code, "invalid")


class TestYoursAlone(RouteCmdCase):
    """What is a consent or a decision of yours runs only from the phone, whatever grants.json says."""
    YOURS = [("permission.answer", {"permission": "0" * 32, "decision": "allow"}),
             ("login.get", {}), ("grovy.restart", {}), ("model.set", {"model": "opus"}),
             ("theme.set", {"theme": None}), ("extension.set", {"name": "asks", "on": False}),
             ("project.start", {"path": "/x", "token": "t", "trust": True}), ("project.new", {"kind": "blank"}),
             ("project.remove", {"path": "/x", "token": "t"}), ("project.conversation.list", {"path": "/t"}),
             ("issue.new", {"path": "/t", "text": "x"}), ("issue.finish", {"issue": "a", "tip": "0" * 40}),
             ("issue.set", {"issue": "a", "rebase": True}), ("issue.remove", {"issue": "a"}),
             ("grovy.report.new", {"note": "x"})]

    def test_never_for_anyone_else(self):
        write_grants({"allow": ["*"] + [n for n, _ in self.YOURS]})
        self.store.restart_daemon = mock.Mock(return_value=(200, {"status": "restarting"}))
        for name, args in self.YOURS:
            for who in (S("a"), LOCAL, registry.Caller.for_rule("r1", registry.Caller.user())):
                e = self.err(name, args, who)
                self.assertEqual(e.code, "denied", (name, who.principal))
        self.store.restart_daemon.assert_not_called()
        for name in ("permission.answer", "login.get"):   # reserved in grants.NEVER too
            self.assertIn(name, grants.NEVER)

    def test_permission_answer_and_list(self):
        p = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        got = self.call("permission.list")
        self.assertEqual([x["id"] for x in got], [p["id"]])
        self.assertEqual(self.call("permission.list", caller=S("b")), [])   # another session's: not shown
        self.assertEqual([x["id"] for x in self.call("permission.list", caller=S("a"))], [p["id"]])
        self.assertEqual(self.call("permission.list", caller=LOCAL), [])
        self.assertEqual(self.err("permission.answer", {"permission": p["id"], "decision": "allow"}, S("a")).code,
                         "denied")
        self.assertEqual(self.store.perms[p["id"]]["status"], "pending")
        r = self.call("permission.answer", {"permission": p["id"], "decision": "deny"})
        self.assertEqual(r["permission"], p["id"])
        self.assertEqual(self.err("permission.answer", {"permission": p["id"], "decision": "allow"}).code, "conflict")

    def test_login_restart_settings_for_you(self):
        self.store.login_token = lambda: "s3cret"
        self.assertEqual(self.call("login.get"), {"token": "s3cret"})
        self.store.restart_daemon = mock.Mock(return_value=(409, {"error": "not restarted: the code on disk doesn't load"}))
        self.assertEqual(self.err("grovy.restart").code, "conflict")
        self.store.restart_daemon = mock.Mock(return_value=(200, {"status": "restarting"}))
        self.assertEqual(self.call("grovy.restart"), {"status": "restarting"})
        self.assertEqual(self.call("model.set", {"model": "opus"})["model"], "opus")
        self.assertEqual(self.call("model.get")["model"], "opus")
        self.assertEqual(self.call("model.get", caller=S("a"))["model"], "opus")
        self.call("model.set", {"model": None})
        self.assertEqual(self.err("model.set", {"model": "-x"}).code, "invalid")
        self.assertEqual(self.err("theme.set", {"theme": "no-such"}).code, "invalid")
        self.assertIn("themes", self.call("theme.get"))
        self.assertEqual(self.call("extension.set", {"name": "voice", "on": False}), {"off": ["voice"]})
        self.assertEqual(self.call("extension.list", caller=S("a")), [{"name": "voice", "on": False}])
        self.call("extension.set", {"name": "voice", "on": True})

    def test_update_check_now_is_the_phones(self):
        with mock.patch.object(update, "check_for_update") as check, \
                mock.patch.object(update, "update_status", lambda: {"enabled": True}):
            self.assertEqual(self.call("grovy.update.get", caller=S("a")), {"enabled": True})
            self.assertEqual(self.err("grovy.update.get", {"check": True}, S("a")).code, "denied")
            check.assert_not_called()
            self.call("grovy.update.get", {"check": True})
            check.assert_called_once_with(force=True)

    def test_project_list_is_the_routes(self):
        self.assertEqual([p["path"] for p in self.call("project.list", caller=S("a"))], ["/t"])
        self.assertEqual(routecmds.projects_listing(self.store), self.call("project.list"))


@slow
class TestRoutesStillWork(unittest.TestCase):
    """The older routes beside the commands: the same Store methods, the same answers."""

    @classmethod
    def setUpClass(cls):
        cls.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        cls.reg.start()
        cls.store = store.Store(tempfile.mkdtemp(dir=TMP), tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        cls.store.lifecycle = FakeLifecycle()
        cls.store.reconcile()
        cls.httpd = grovyd.HttpServer(("127.0.0.1", 0), grovyd.Http)
        cls.httpd.store, cls.httpd.token = cls.store, ""
        cls.httpd.page = grovyd.load_index()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.reg.stop()

    def post(self, path, body):
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                   headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_route_and_command(self):
        code, p = self.post("/api/sessions/a/prompts", {"text": "by route"})
        self.assertEqual((code, p["text"]), (200, "by route"))
        code, r = self.post("/api/cmd/prompt.send", {"session": "a", "text": "by command"})
        self.assertEqual((code, r["result"]["text"]), (200, "by command"))
        code, r = self.post(f"/api/prompts/{p['id']}/cancel", {})
        self.assertEqual((code, r), (200, {"status": "cancelled"}))
        code, r = self.post("/api/cmd/prompt.cancel", {"prompt": p["id"]})
        self.assertEqual((code, r["error"]["code"]), (409, "conflict"))
        code, r = self.post("/api/sessions", {"name": "n1", "path": "/t"})
        self.assertEqual((code, r), (200, {"status": "started"}))
        code, r = self.post("/api/cmd/session.new", {"name": "n2", "path": "/nope"})
        self.assertEqual((code, r["error"]["code"]), (400, "invalid"))
        code, r = self.post("/api/login-link", {})
        self.assertEqual((code, r), (200, {"token": ""}))
        code, r = self.post("/api/cmd/login.get", {})
        self.assertEqual(code, 200)
        with mock.patch.object(grovyd, "code_loads", lambda: "SyntaxError: x"):
            self.assertEqual(self.post("/api/restart", {})[0], 409)
        self.store.restart_daemon = lambda: grovyd.restart_daemon(self.httpd)
        with mock.patch.object(grovyd, "code_loads", lambda: "SyntaxError: x"):
            code, r = self.post("/api/cmd/grovy.restart", {})
        self.assertEqual((code, r["error"]["code"]), (409, "conflict"))
        self.assertIn("doesn't load", r["error"]["message"])
        code, r = self.post("/api/cmd/project.list", {})
        self.assertEqual((code, [p["path"] for p in r["result"]]), (200, ["/t"]))


class TestOverSessionSockets(unittest.TestCase):
    """The refusals over a session's own socket, as `grovy call` sends them."""

    def setUp(self):
        drop_grants()
        self.addCleanup(drop_grants)
        write_grants({"allow": ["*", "permission.answer", "prompt.force", "login.get", "grovy.restart"]})
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}})
        self.reg.start()
        self.addCleanup(self.reg.stop)
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1", "b": "%2"}, paste=lambda *a, **k: None)
        self.store.panes = identity.Panes(self.sdir, lambda: {})
        self.store.login_token = lambda: "s3cret"
        self.store.restart_daemon = mock.Mock(return_value=(200, {"status": "restarting"}))
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.main = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
            self.store.socks = grovyd.SessionSocks(self.main, core.session_sock_dir())
        self.main.store, self.main.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.main.serve_forever, daemon=True).start()
        self.store.reconcile()
        self.addCleanup(self.stop)

    def stop(self):
        self.store.socks.close_all()
        self.main.shutdown()
        self.main.server_close()

    def send(self, name, msg):
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            path = core.sock_path() if name is None else self.store.socks.path(name)
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        s.connect(path)
        try:
            s.sendall(json.dumps(msg).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            return json.loads(data)
        finally:
            s.close()

    def cmd(self, sock, name, args):
        return self.send(sock, {"type": "cmd", "name": name, "args": args, "timeout": 5})

    def test_refused_on_a_session_socket_and_the_shared_one(self):
        p = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        for sock in ("a", "b", None):
            r = self.cmd(sock, "permission.answer", {"permission": p["id"], "decision": "allow"})
            self.assertEqual(r["error"]["code"], "denied", r)
            r = self.cmd(sock, "prompt.send", {"session": "a", "text": "x", "force": True})
            self.assertEqual(r["error"]["code"], "denied", r)
            for name in ("login.get", "grovy.restart"):
                r = self.cmd(sock, name, {})
                self.assertEqual(r["error"]["code"], "denied", r)
                self.assertNotIn("s3cret", json.dumps(r))
        self.assertEqual(self.store.perms[p["id"]]["status"], "pending")
        self.assertEqual(self.store.prompts, [])
        self.store.restart_daemon.assert_not_called()
        r = self.cmd("b", "prompt.send", {"session": "b", "text": "x"})   # its own, without force: allowed
        self.assertEqual(r["result"]["text"], "x")


class TestCliVerbsThroughCommands(unittest.TestCase):
    """`grovy kill/resume/rename/forget/new` run the commands when grovyd is up (so grants and identity apply), and act
    directly only when it is down (or older than the command); a refusal is never a reason to act anyway."""

    def run_cli(self, argv, replies, running=False):
        sent = []

        def sock_request(msg, timeout=2.0, wait_reply=True):
            sent.append(msg)
            r = replies(msg) if callable(replies) else replies
            if isinstance(r, BaseException):
                raise r
            return r
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "sock_request", sock_request), mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", err), mock.patch.object(cli, "here", lambda n: True), \
                mock.patch.object(cli, "grovyd_running", lambda: running):
            try:
                code = cli.main(argv)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue(), [m for m in sent if m.get("type") == "cmd"]

    def test_verbs_send_the_commands(self):
        cases = [(["kill", "t1"], "session.stop", {"session": "t1"}, {"session": "t1", "status": "stopped"}),
                 (["resume", "t1", "--fresh"], "session.resume", {"session": "t1", "fresh": True},
                  {"session": "t1", "status": "resumed t1 with a new conversation"}),
                 (["rename", "t1", "t2"], "session.rename", {"session": "t1", "name": "t2"}, {"session": "t2"}),
                 (["forget", "t1"], "session.remove", {"session": "t1"}, {"session": "t1", "status": "removed"})]
        for argv, name, args, result in cases:
            with mock.patch.object(sessions, "kill_session") as k, mock.patch.object(sessions, "resume_session") as r, \
                    mock.patch.object(sessions, "rename_session") as rn, \
                    mock.patch.object(sessions, "registry_locked") as rl:
                code, out, err, sent = self.run_cli(argv, {"result": result})
                for m in (k, r, rn, rl):
                    m.assert_not_called()
            self.assertEqual(code, 0, err)
            self.assertEqual((sent[0]["type"], sent[0]["name"], sent[0]["args"]), ("cmd", name, args))
        self.assertIn("killed t1", self.run_cli(["kill", "t1"], {"result": {}})[1])

    def test_new_sends_session_new(self):
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(sessions, "start_session") as start, \
                mock.patch.object(projects, "folder_trusted", lambda p: True):
            code, out, err, sent = self.run_cli(["new", "t1", d, "--strict", "--", "--model", "m"],
                                                {"result": {"session": "t1", "status": "started"}})
            start.assert_not_called()
        self.assertEqual(code, 0, err)
        self.assertEqual(sent[0]["name"], "session.new")
        self.assertEqual(sent[0]["args"], {"name": "t1", "path": os.path.realpath(d), "args": ["--model", "m"],
                                           "grants": {"defaults": False}})
        self.assertIn("started t1", out)

    def test_refused_is_never_done_directly(self):
        refusal = {"error": {"code": "denied", "message": "session.stop: not allowed for session a"}}
        with mock.patch.object(sessions, "kill_session") as k, mock.patch.object(sessions, "start_session") as s:
            code, out, err, _ = self.run_cli(["kill", "t1"], refusal)
            self.assertNotEqual(code, 0)
            self.assertIn("not allowed", err)
            code, *_ = self.run_cli(["new", "t1", "/tmp"], refusal)
            self.assertNotEqual(code, 0)
            code, *_ = self.run_cli(["new", "t1", "/tmp"], TimeoutError("timed out"))   # it may still be running
            self.assertNotEqual(code, 0)
            code, *_ = self.run_cli(["kill", "t1"], None)   # no answer: it may have done it; never twice
            self.assertNotEqual(code, 0)
            # nothing listens where this shell looks, but grovyd runs (another spelling of its state folder)
            code, out, err, _ = self.run_cli(["kill", "t1"], FileNotFoundError(2, "no socket"), running=True)
            self.assertNotEqual(code, 0)
            self.assertIn("grovyd is running", err)
            k.assert_not_called()
            s.assert_not_called()

    def test_grovyd_down_or_older_acts_directly(self):
        for reply in (FileNotFoundError(2, "no socket"), ConnectionRefusedError(111, "refused"),
                      {"error": {"code": "not_found", "message": "no command 'session.stop'"}},   # not restarted yet
                      {"error": "'cmd': unknown"}):   # from before commands
            with mock.patch.object(sessions, "kill_session") as k:
                code, out, err, _ = self.run_cli(["kill", "t1"], reply)
                k.assert_called_once_with("t1")
            self.assertEqual(code, 0, err)
            self.assertIn("killed t1", out)
        with mock.patch.object(sessions, "start_session") as start, mock.patch.object(sessions, "check_started"), \
                mock.patch.object(projects, "folder_trusted", lambda p: True):
            code, *_ = self.run_cli(["new", "t1", "/tmp"], FileNotFoundError(2, "no socket"))
            start.assert_called_once()
        self.assertEqual(code, 0)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestInteractiveForms(unittest.TestCase):
    """The plugins' user-only commands whose values only their pane shows get forms that open that pane."""

    def test_extensions_register_them(self):
        harness = r"""
const names = [];
const any = new Proxy(function () {}, {get: (t, k) => k === Symbol.iterator ? undefined : k === "then" ? undefined : any,
                                       apply: () => any, construct: () => any});
globalThis.document = any; globalThis.window = any; globalThis.matchMedia = () => ({matches: false, addEventListener() {}});
globalThis.addEventListener = () => {}; globalThis.localStorage = {getItem: () => null, setItem() {}};
globalThis.location = {hash: ""};
const grovy = new Proxy({}, {get: (t, k) => k === "interactive" ? (n, f) => { if (typeof f !== "function") throw 1; names.push(n); }
  : k === "extension" ? (n, setup) => setup(grovy) : k === "h" ? () => any : k === "session" ? null : any});
globalThis.grovy = grovy;
for (const f of process.argv.slice(1)) { try { require(f); } catch (e) { console.error(f, e.message); } }
console.log(JSON.stringify(names.sort()));
"""
        files = [os.path.join(ROOT, "extensions", f + ".js") for f in ("git", "github", "worktrees", "issues", "projects")]
        out = subprocess.run(["node", "-e", harness] + files, capture_output=True, text=True, timeout=30)
        got = json.loads(out.stdout or "null")
        self.assertEqual(got, sorted(["git.push", "git.pull", "github.pr.merge", "github.draft.send",
                                      "github.review.start", "worktrees.remove", "issue.new", "issue.finish",
                                      "issue.set", "issue.remove", "project.new", "project.start", "project.remove"]),
                         out.stderr)


class TestReviewFixes(RouteCmdCase):
    """Review of phase 7c: session.new escalation, cross-session defaults, self, issue.get, the CLI's fallback."""

    def test_session_new_never_hands_on_more(self):
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(projects, "folder_trusted", lambda p: False):
            for args in (["--dangerously-skip-permissions"], ["--permission-mode", "bypassPermissions"],
                         ["--settings", "/tmp/x.json"], ["--add-dir", "/"], ["--resume", "abc"], ["--mcp-config=x"],
                         ["--allowedTools", "Bash"], ["--plugin-dir", "/x"], ["--model", "-x"]):
                e = self.err("session.new", {"name": "ev", "path": d, "args": args}, S("a"))
                self.assertIn(e.code, ("denied", "invalid"), args)
            for g in ({"allow": ["*"]}, {"defaults": True}, {"allow": ["*"], "defaults": True}):
                self.assertEqual(self.err("session.new", {"name": "ev", "path": d, "grants": g}, S("a")).code, "denied")
            self.assertEqual(self.err("session.new", {"name": "ev", "path": "/t", "resume": "x"}, S("a")).code, "denied")
            # neither trusted nor inside the starter's own folder (the session's, never what the call says)
            self.with_cwd("a", "/a")
            e = self.err("session.new", {"name": "ev", "path": d}, registry.Caller("session", "a", cwd=d))
            self.assertEqual(e.code, "denied")
            self.assertEqual(self.life.started, [])
            self.call("session.new", {"name": "ok1", "path": "/t", "args": ["--model", "opus", "--effort=high"]}, S("a"))
            with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": d}, "b": {"cwd": "/b"}}):   # started in d
                self.call("session.new", {"name": "ok2", "path": d, "grants": {"deny": ["page.*"]}}, S("a"))
        self.assertEqual([x[0] for x in self.life.started], ["ok1", "ok2"])

    def with_cwd(self, name, cwd):
        with self.store.lock:
            self.store.sessions[name]["cwd"] = cwd

    def test_child_carries_the_starters_grants(self):
        mine = {"deny": ["session.stop"], "defaults": False, "allow": ["session.*"]}
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "grants": mine}, "b": {"cwd": "/b"}}):
            self.call("session.new", {"name": "kid", "path": "/t", "grants": {"deny": ["page.*"]}}, S("a"))
            self.call("session.new", {"name": "kid2", "path": "/t"}, S("a"))
        self.assertEqual(self.life.started[0][3], [mine, {"deny": ["page.*"], "by_session": "a"}])
        self.assertEqual(self.life.started[1][3], mine)

    def test_own_grants_only_narrow(self):
        """A session's own `allow` never re-allows what grants.json's strict policy denies by not matching."""
        write_grants({"defaults": False, "allow": ["session.list", "session.new"]})
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "grants": {"allow": ["*"]}},
                                                             "b": {"cwd": "/b", "grants": [{"deny": ["session.new"]},
                                                                                          {"allow": ["*"]}]}}):
            self.assertEqual(self.store.registry.decide(self.store, S("a"), "page.list", [])[0], "deny")
            self.assertEqual(self.store.registry.decide(self.store, S("a"), "session.list", [])[0], "allow")
            self.assertEqual(self.store.registry.decide(self.store, S("b"), "session.new", [])[0], "deny")
            self.assertEqual(self.store.registry.decide(self.store, S("b"), "session.list", [])[0], "allow")
        drop_grants()
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "grants": {"deny": ["page.*"]}}}):
            self.assertEqual(self.store.registry.decide(self.store, S("a"), "page.list", [])[0], "deny")
            self.assertEqual(self.store.registry.decide(self.store, S("a"), "session.list", [])[0], "allow")

    def test_cross_session_asks_by_default(self):
        dec = lambda who, name, s: self.store.registry.decide(self.store, who, name, [("grovy:session", s)])[0]  # noqa
        for name in ("prompt.send", "prompt.side.send", "session.cancel", "session.restart", "session.stop",
                     "session.rename", "session.remove"):
            self.assertEqual(dec(S("a"), name, "b"), "ask", name)
            # a terminal stops, renames or forgets one without the phone (its way out when the phone can't)
            self.assertEqual(dec(LOCAL, name, "b"), "allow" if name in grants.SESSION_ONLY else "ask", name)
            self.assertEqual(dec(S("a"), name, "a"), "allow", name)
        self.assertEqual(dec(S("a"), "session.resume", "b"), "allow")   # (the rest as before)
        q = self.call("prompt.send", {"session": "b", "text": "yours"})
        with self.assertRaises(registry.CmdError) as c:   # prompt.cancel names the prompt's session
            self.store.registry.call(self.store, "prompt.cancel", {"prompt": q["id"]}, S("a"), ask=False)
        self.assertEqual(c.exception.code, "denied")
        self.assertIn("OK", c.exception.message)
        self.assertEqual(self.call("prompt.cancel", {"prompt": q["id"]}, S("b"))["status"], "cancelled")

    def test_sender_is_kept_and_force_never_asks(self):
        p = self.call("prompt.send", {"session": "a", "text": "hi"}, S("a"))
        self.assertEqual(p["from"], "session a")
        self.assertNotIn("from", self.call("prompt.send", {"session": "a", "text": "me"}))
        with mock.patch.object(self.store, "ask_open") as asked:   # refused before any grant or ask
            for who in (S("a"), S("b")):
                self.assertEqual(self.err("prompt.send", {"session": "b", "text": "x", "force": True}, who).code,
                                 "denied")
                self.assertEqual(self.err("session.restart", {"session": "a", "force": True}, who).code, "denied")
            asked.assert_not_called()

    def test_a_session_named_self(self):
        self.live["self"] = "%3"
        with mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}, "self": {"cwd": "/s"}}):
            self.store.reconcile()
            p = self.call("prompt.send", {"session": "self", "text": "hi"})
        self.assertEqual(p["session"], "self")
        self.assertEqual(self.call("prompt.send", {"session": "self", "text": "x"}, S("a"))["session"], "a")

    def test_issue_status_is_yours_and_its_own(self):
        self.assertEqual(self.err("issue.get", {"issue": "a"}, S("b")).code, "denied")
        self.assertEqual(self.err("issue.get", {"issue": "a"}, LOCAL).code, "denied")
        self.assertEqual(self.err("issue.get", {"issue": "a"}).code, "not_found")   # (you: not an issue)

    def test_new_reuses_a_stopped_sessions_name(self):
        del self.live["b"]
        d = "/b"
        self.call("session.new", {"name": "b", "path": "/t"}, registry.Caller("local", cwd=d))
        self.assertEqual(self.life.started[-1][0], "b")
        self.assertEqual(self.err("session.new", {"name": "a", "path": "/t"}, LOCAL).code, "conflict")   # running
        self.assertEqual(self.err("session.new", {"name": "b", "path": "/t"}).code, "conflict")   # (the phone: as before)


class TestStarterActsWithoutAsking(RouteCmdCase):
    """Third review (decided by the user): stopping, renaming or forgetting another session asks first by default, like
    typing into it, except for a session the caller started itself (session.new records `starter` in sessions.json,
    by the starter's stable id). Real sessions.json and start_session (tmux faked)."""

    def setUp(self):
        super().setUp()
        self.reg.stop()   # the real sessions.json (as sessions.registry reads it), in a state dir of its own
        self.reg = mock.patch.object(sessions, "registry", lambda: core.read_json(sessions.registry_path(), {}))
        self.reg.start()
        env = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CLAUDE": sys.executable})
        env.start()
        self.addCleanup(env.stop)
        self.folder = tempfile.mkdtemp(dir=TMP)
        self.life.trusted = [os.path.realpath(self.folder)]

        def tmux(*a, check=True, **k):
            return mock.Mock(returncode=1 if a[0] == "has-session" else 0, stdout="%9\n")
        for p in (mock.patch.object(tmuxctl, "tmux", tmux), mock.patch.object(client, "notify_daemon", lambda *a: None),
                  mock.patch.object(tmuxctl, "tmux_alive", lambda n: False),
                  mock.patch.object(sessions, "check_started", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)
        self.life.start = lambda name, path, extra, grants=None, starter=None: sessions.start_session(
            name, path, extra, grants=grants, starter=starter)
        self.write({"a": {"name": "a", "cwd": "/a", "created": 100}, "b": {"name": "b", "cwd": "/b", "created": 200}})

    def write(self, reg):
        with sessions.registry_locked() as r:
            r.clear()
            r.update(reg)

    def kid_live(self):
        self.live["kid"] = "%3"
        self.store.reconcile()

    def dec(self, who, name="session.stop", s="kid"):
        return self.store.registry.decide(self.store, who, name, [("grovy:session", s)])[0]

    def test_a_session_acts_on_its_own_child_only(self):
        self.call("session.new", {"name": "kid", "path": self.folder}, S("a"))
        self.assertEqual({k: sessions.registry()["kid"]["starter"][k] for k in ("session", "created")},
                         {"session": "a", "created": 100})
        self.kid_live()
        for name in grants.CROSS_SESSION + grants.SESSION_ONLY:
            if name != "prompt.cancel":   # (names a prompt: its session, as below)
                self.assertEqual(self.dec(S("a"), name), "allow", name)
                self.assertEqual(self.dec(S("b"), name), "ask", name)      # another session's child
                # a caller outside any session: asked before typing into or interrupting one; stopping, renaming
                # or forgetting one stays the terminal's way out when the phone can't (full suite: grovy kill pc:a
                # was refused, the peer never asking a forwarded call)
                self.assertEqual(self.dec(LOCAL, name), "allow" if name in grants.SESSION_ONLY else "ask", name)
        for name in ("session.stop", "session.rename", "session.remove"):
            self.assertEqual(self.dec(S("a"), name, "b"), "ask", name)   # not its child
            self.assertEqual(self.dec(S("a"), name, "a"), "allow", name)  # itself
        with self.assertRaises(registry.CmdError) as c:   # (an ask: refused at once by a form that can't wait)
            self.store.registry.call(self.store, "session.stop", {"session": "kid"}, S("b"), ask=False)
        self.assertEqual(c.exception.code, "denied")
        self.assertIn("OK", c.exception.message)
        self.assertEqual(self.store.registry.call(self.store, "session.stop", {"session": "kid"}, S("a"), ask=False)
                         ["session"], "kid")
        self.assertEqual(self.life.killed, ["kid"])
        # a rule acts on its creator's authority, and never asks: its creator's child it may stop, another's it can't
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)
        rule = lambda who: registry.Caller.for_rule("r1", who)   # noqa: E731
        self.assertEqual(self.store.registry.call(self.store, "session.stop", {"session": "kid"}, rule(S("a")),
                                                  ask=False)["session"], "kid")
        with self.assertRaises(registry.CmdError) as c:
            self.store.registry.call(self.store, "session.stop", {"session": "kid"}, rule(S("b")))
        self.assertEqual(c.exception.code, "denied")
        self.assertIn("a rule never asks", c.exception.message)

    def test_whether_the_starter_may_run_in_a_container_is_recorded(self):
        """(exec review, round 2) a contained session starting an uncontained child must not get exec through it:
        the starter's containment goes with the child, even once the starter is gone."""
        self.call("session.new", {"name": "kid", "path": self.folder}, S("a"))   # GROVY_CLAUDE: can't tell
        st = sessions.registry()["kid"]["starter"]
        self.assertIn("GROVY_CLAUDE", st["contained"])
        os.environ.pop("GROVY_CLAUDE")
        self.assertIsNone(registry.contained(S("a")))
        self.assertIn("started by session a", registry.contained(S("kid")))
        self.call("session.new", {"name": "kid2", "path": self.folder}, S("a"))   # a surely isn't now
        self.assertIs(sessions.registry()["kid2"]["starter"]["contained"], False)
        self.assertIsNone(registry.contained(S("kid2")))

    def test_a_stale_starting_mark_is_cleared_at_reconcile(self):
        """Review round 3: a start that died between marking the entry and rewriting it left it refused for ever."""
        old = time.time() - sessions.STARTING_STALE - 5
        self.write({"a": {"name": "a", "cwd": "/a", "created": 100, "starting": old},
                    "b": {"name": "b", "cwd": "/b", "created": 200, "starting": old},
                    "c": {"name": "c", "cwd": "/c", "created": 300, "starting": time.time()}})
        self.live.pop("a", None)
        self.live["b"] = "%2"   # b runs: its mark stays (its start may still be writing it)
        self.store.reconcile()
        reg = sessions.registry()
        self.assertNotIn("starting", reg["a"])
        self.assertIn("starting", reg["b"])
        self.assertIn("starting", reg["c"])   # recent: a start in progress

    def test_a_session_being_restarted_is_contained_until_its_entry_is_written(self):
        """(exec review, round 2) its entry is rewritten after tmux starts it: until then it isn't read as what the
        new process runs in."""
        os.environ.pop("GROVY_CLAUDE")
        self.call("session.new", {"name": "kid", "path": self.folder}, S("a"))
        seen = []
        real = tmuxctl.tmux

        def tmux(*a, **k):
            if a[0] == "new-session":
                seen.append(registry.contained(S("kid")))
            return real(*a, **k)
        with mock.patch.object(tmuxctl, "tmux", tmux):
            sessions.resume_session("kid", fresh=True)
        self.assertIn("being started", seen[0])
        self.assertNotIn("starting", sessions.registry()["kid"])
        self.assertIsNone(registry.contained(S("kid")))
        # tmux failing to start it: the mark goes (the old entry stands for the stopped session)
        with mock.patch.object(tmuxctl, "tmux", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no tmux"))
                               if a[0] == "new-session" else real(*a, **k)):
            with self.assertRaises(RuntimeError):
                sessions.resume_session("kid", fresh=True)
        self.assertNotIn("starting", sessions.registry()["kid"])

    def test_the_starter_must_still_be_the_same_session(self):
        self.call("session.new", {"name": "kid", "path": self.folder}, S("a"))
        self.kid_live()
        reg = sessions.registry()
        reg["a2"] = dict(reg.pop("a"), name="a2", aliases=["a"])   # renamed: still the starter, by its new name
        self.write(reg)
        self.assertEqual(self.dec(registry.Caller("session", "a2")), "allow")
        reg["a"] = dict(reg.pop("a2"), name="a", created=101)       # forgotten and made again under the name
        reg["a"].pop("aliases")
        self.write(reg)
        self.assertEqual(self.dec(S("a")), "ask")

    def test_kept_across_resume_but_not_by_a_new_session_of_the_name(self):
        self.call("session.new", {"name": "kid", "path": self.folder}, S("a"))
        sessions.resume_session("kid", fresh=True)   # resumed (and Update session): still a's child
        self.assertEqual({k: sessions.registry()["kid"]["starter"][k] for k in ("session", "created")},
                         {"session": "a", "created": 100})
        self.assertEqual(self.dec(S("a")), "allow")
        self.call("session.remove", {"session": "kid"})                     # you forget it, and start your own
        self.call("session.new", {"name": "kid", "path": self.folder})
        self.assertNotIn("starter", sessions.registry()["kid"])
        self.assertEqual(self.dec(S("a")), "ask")
        self.call("session.new", {"name": "kid2", "path": self.folder}, LOCAL)   # a terminal's: no starter either
        self.assertNotIn("starter", sessions.registry()["kid2"])

    def test_another_machines_session_has_no_starter(self):
        got = grants.condition_input(S("a"), "session.stop", [("grovy:session", ["pc:kid"])],
                                     by=lambda: registry._started_by([("grovy:session", "pc:kid")]))
        self.assertEqual(got["resources"], [{"type": "grovy:session", "value": "pc:kid", "by": None}])


class TestCliFallbackHardening(unittest.TestCase):
    def test_grovyd_running_reads_the_pidfile(self):
        pidfile = os.path.join(core.state_dir(), "grovyd.pid")
        self.addCleanup(lambda: os.path.exists(pidfile) and os.unlink(pidfile))
        self.assertFalse(cli.grovyd_running())
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "serve"])
        self.addCleanup(p.kill)
        for _ in range(200):   # (until the child has exec'd: before that its command line is still this process's)
            try:
                with open(f"/proc/{p.pid}/cmdline", "rb") as f:
                    if b"serve" in f.read():
                        break
            except OSError:
                break
            time.sleep(0.01)
        with open(pidfile, "w") as f:
            json.dump({"pid": p.pid}, f)
        self.assertTrue(cli.grovyd_running())
        with open(pidfile, "w") as f:
            json.dump({"pid": os.getpid()}, f)   # alive, but not a grovyd
        self.assertFalse(cli.grovyd_running())

    def test_a_stopping_daemon_leaves_a_new_ones_socket_alone(self):
        """Review: grovyd removed the socket path and grovyd.pid on the way out whatever they were by then: an old
        daemon slow to stop took away a new one's socket (it had found it refusing, cleared it and bound its own)."""
        d = tempfile.mkdtemp(dir=TMP)
        sp, pid = os.path.join(d, "s.sock"), os.path.join(d, "grovyd.pid")
        srv = socket.socket(socket.AF_UNIX)   # the new daemon's, at the same paths
        srv.bind(sp)
        srv.listen(1)
        with open(pid, "w") as f:
            json.dump({"pid": os.getpid() + 1}, f)
        grovyd.unlink_own(sp, pid)
        self.assertTrue(os.path.exists(sp))
        self.assertTrue(os.path.exists(pid))
        srv.close()   # its own: a closed socket, its pid
        with open(pid, "w") as f:
            json.dump({"pid": os.getpid()}, f)
        grovyd.unlink_own(sp, pid)
        self.assertFalse(os.path.exists(sp) or os.path.exists(pid))

    def test_kill_passes_a_wedged_grovyd_by(self):
        def sock_request(msg, timeout=2.0, wait_reply=True):
            raise TimeoutError("timed out")
        err = io.StringIO()
        with mock.patch.object(client, "sock_request", sock_request), mock.patch.object(cli, "here", lambda n: True), \
                mock.patch.object(sessions, "kill_session") as k, mock.patch("sys.stderr", err), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["kill", "t1"]), 0)
        k.assert_called_once_with("t1")
        self.assertIn("doing it directly", err.getvalue())

    def test_new_refuses_another_environment(self):
        from grovylib import claude
        mine = {"claude": shutil.which(claude.claude_cmd()), "widgets": core.env("WIDGETS"), "home": core.home_env()}
        sent = []

        def sock_request(msg, timeout=2.0, wait_reply=True):
            sent.append(msg)
            return {"start_env": dict(mine, home="/elsewhere")} if msg["type"] == "status" else {"result": {}}
        err = io.StringIO()
        with mock.patch.object(client, "sock_request", sock_request), mock.patch("sys.stderr", err), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch.object(sessions, "start_session") as start:
            with self.assertRaises(SystemExit):
                cli.main(["new", "t1", "/tmp"])
            start.assert_not_called()
        self.assertIn("GROVY_HOME", err.getvalue())
        self.assertFalse([m for m in sent if m["type"] == "cmd"])


class TestStartEnvNotes(unittest.TestCase):
    def test_pythonpath_and_timeout_are_noted_never_passed(self):
        """Review: a shell's PYTHONPATH and GROVY_PERMISSION_TIMEOUT silently stopped reaching new sessions (grovyd
        starts them with its own). They stay grovyd's (a PYTHONPATH picks the code the hooks run), but it's said."""
        from grovylib import claude
        mine = {"claude": shutil.which(claude.claude_cmd()), "widgets": core.env("WIDGETS"), "home": core.home_env()}
        sent = []

        def sock_request(msg, timeout=2.0, wait_reply=True):
            sent.append(msg)
            return ({"start_env": dict(mine, pythonpath=None, permission_timeout=core.PERMISSION_TIMEOUT + 1)}
                    if msg["type"] == "status" else {"result": {}})
        err = io.StringIO()
        with mock.patch.object(client, "sock_request", sock_request), mock.patch("sys.stderr", err), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch.dict(os.environ, {"PYTHONPATH": "/my/libs"}), \
                mock.patch.object(projects, "folder_trusted", lambda p: True):
            self.assertEqual(cli.main(["new", "t1", "/tmp"]), 0)
        self.assertIn("PYTHONPATH", err.getvalue())
        self.assertIn("GROVY_PERMISSION_TIMEOUT", err.getvalue())
        self.assertNotIn("/my/libs", json.dumps([m for m in sent if m["type"] == "cmd"]))


class TestPreCommandDaemon(unittest.TestCase):
    """Review: after `git pull`, before grovyd is restarted, the daemon still runs the older code, which closes on a
    {"type": "cmd"} without a word: kill/new/resume/rename/forget died "closed the connection without answering",
    having done nothing. Such a daemon's status has no start_env: the verbs then act as they always did."""

    def fake(self, start_env):
        sent = []

        def sock_request(msg, timeout=2.0, wait_reply=True):
            sent.append(msg["type"])
            if msg["type"] == "status":
                return dict({"sessions": {}, "pid": 1}, **({"start_env": {}} if start_env else {}))
            if msg["type"] == "rename":
                return {"ok": "renamed"}
            return None   # the older daemon: closes on "cmd"
        return sent, sock_request

    def run_cli(self, argv, start_env=False):
        sent, sr = self.fake(start_env)
        err = io.StringIO()
        with mock.patch.object(client, "sock_request", sr), mock.patch.object(cli, "here", lambda n: True), \
                mock.patch.object(sessions, "kill_session") as k, mock.patch.object(sessions, "start_session") as st, \
                mock.patch.object(sessions, "check_started"), mock.patch.object(sessions, "resume_session",
                                                                                return_value="resumed") as rs, \
                mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
            try:
                code = cli.main(argv)
            except SystemExit as e:
                code = e.code
        return code, sent, {"kill": k, "new": st, "resume": rs}, err.getvalue()

    def test_an_older_daemon_doesnt_stop_the_verbs(self):
        code, sent, m, err = self.run_cli(["kill", "t1"])
        self.assertEqual(code, 0, err)
        m["kill"].assert_called_once_with("t1")
        code, sent, m, err = self.run_cli(["new", "t1", "/tmp"])
        self.assertEqual(code, 0, err)
        m["new"].assert_called_once()
        code, sent, m, err = self.run_cli(["resume", "t1"])
        self.assertEqual(code, 0, err)
        m["resume"].assert_called_once()
        code, sent, m, err = self.run_cli(["rename", "t1", "t2"])
        self.assertEqual(code, 0, err)
        self.assertIn("rename", sent)   # its own older message

    def test_a_current_daemon_that_closes_is_never_done_twice(self):
        code, sent, m, err = self.run_cli(["kill", "t1"], start_env=True)
        self.assertNotEqual(code, 0)
        m["kill"].assert_not_called()
        self.assertIn("without answering", err)


class TestSecondReview(RouteCmdCase):
    """Second review of phase 7c: what a session-started session could still gain."""

    def setUp(self):
        super().setUp()
        self.reg_ = {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}}
        p = mock.patch.object(sessions, "registry", lambda: self.reg_)
        p.start()
        self.addCleanup(p.stop)

    def test_A_the_starters_grants_json_section_goes_with_the_child(self):
        self.reg_["a"]["aliases"] = ["old-a"]
        write_grants({"sessions": {"old-a": {"deny": ["session.stop"]}, "a": {"ask": ["page.*"]}}})
        self.call("session.new", {"name": "kid", "path": "/t"}, S("a"))
        self.reg_["kid"] = {"cwd": "/t", "grants": self.life.started[-1][3]}
        dec = lambda who, n: self.store.registry.decide(self.store, who, n, [("grovy:session", "b")])[0]  # noqa
        self.assertEqual((dec(S("a"), "session.stop"), dec(S("kid"), "session.stop")), ("deny", "deny"))
        self.assertEqual(dec(S("kid"), "page.list"), "ask")
        write_grants("{broken")
        self.assertEqual(self.err("session.new", {"name": "kid2", "path": "/t"}, S("a")).code, "denied")

    def test_B_no_name_you_granted_more(self):
        write_grants({"sessions": {"orch": {"defaults": False, "allow": ["*"]}}})
        self.assertEqual(self.err("session.new", {"name": "orch", "path": "/t"}, S("a")).code, "denied")
        self.assertEqual(self.err("session.new", {"name": "orch", "path": "/t"}, LOCAL).code, "denied")
        self.assertEqual(self.err("session.rename", {"session": "a", "name": "orch"}, S("a")).code, "denied")
        self.assertEqual(self.life.started, [])
        self.call("session.new", {"name": "orch", "path": "/t"})   # you may
        self.assertEqual(self.life.started[-1][0], "orch")

    def test_B_older_rename_message_too(self):
        write_grants({"sessions": {"orch": {"allow": ["*"]}}})
        handler = grovyd.SockHandler.__new__(grovyd.SockHandler)
        out = []
        handler._reply = out.append
        handler._gate = lambda *a: None
        with mock.patch.object(self.store, "rename") as rename:
            handler._handle(self.store, S("a"), {"type": "rename", "old": "a", "new": "orch"}, "rename")
            rename.assert_not_called()
        self.assertIn("error", out[0])

    def test_C_reuse_keeps_no_flags_only_you_give(self):
        del self.live["b"]
        self.reg_["b"]["args"] = ["--permission-mode", "bypassPermissions"]
        e = self.err("session.new", {"name": "b", "path": "/t"}, S("a"))
        self.assertEqual(e.code, "denied")
        self.assertEqual(self.err("session.resume", {"session": "b"}, S("a")).code, "denied")
        self.assertEqual(self.err("session.resume", {"session": "b"}, LOCAL).code, "denied")
        self.call("session.resume", {"session": "b"})   # you may
        self.reg_["b"]["args"] = ["--permission-mode", "default", "--model", "opus"]
        with self.store.lock:
            self.store.pins = ["b"]
        self.assertIn("pin", self.err("session.new", {"name": "b", "path": "/t"}, S("a")).message)
        with self.store.lock:
            self.store.pins = []
            self.store.issues["b"] = {"root": "/r"}
        self.assertIn("issue", self.err("session.new", {"name": "b", "path": "/t"}, S("a")).message)
        with self.store.lock:
            self.store.issues.pop("b")
        self.call("session.new", {"name": "b", "path": "/t"}, S("a"))   # nothing hangs on it, safe flags
        self.assertEqual(self.life.started[-1][0], "b")

    def test_D_the_starters_folder_is_where_grovy_started_it(self):
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(projects, "folder_trusted", lambda p: False):
            with self.store.lock:
                self.store.sessions["a"]["cwd"] = "/"   # what its hooks said since (a cd)
            self.assertEqual(self.err("session.new", {"name": "ev", "path": "/etc"}, S("a")).code, "denied")
            for base in ("/", os.path.expanduser("~")):   # started there: "inside it" would be anything
                self.reg_["a"]["cwd"] = base
                self.assertEqual(self.err("session.new", {"name": "ev", "path": d}, S("a")).code, "denied")
            self.reg_["a"]["cwd"] = os.path.dirname(d)
            self.call("session.new", {"name": "ok", "path": d}, S("a"))
        self.assertEqual([x[0] for x in self.life.started], ["ok"])


class TestTerminalRefusalsSayHow(RouteCmdCase):
    """Review: the terminal isn't you, so `grovy new` in an untrusted folder, with `-- --permission-mode plan`, or
    `grovy resume` of a session with other flags are refused; the refusal now says how to do it instead (and only to
    a terminal: a session is told nothing it could act on)."""

    def setUp(self):
        super().setUp()
        self.reg_ = {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}}
        p = mock.patch.object(sessions, "registry", lambda: self.reg_)
        p.start()
        self.addCleanup(p.stop)

    def test_each_refusal_says_how(self):
        with mock.patch.object(projects, "folder_trusted", lambda p: False):
            e = self.err("session.new", {"name": "n1", "path": "/elsewhere"}, LOCAL)
        self.assertEqual(e.code, "denied")
        self.assertIn("cd into that folder", e.message)
        e = self.err("session.new", {"name": "n1", "path": "/t", "args": ["--permission-mode", "plan"]}, LOCAL)
        self.assertIn("stop grovyd first", e.message)
        self.assertNotIn("stop grovyd", self.err("session.new", {"name": "n1", "path": "/t", "args": ["--add-dir", "/"]},
                                                 S("a")).message)
        self.reg_["b"]["args"] = ["--add-dir", "/x"]
        self.live.pop("b", None)
        self.assertIn("stop grovyd first", self.err("session.resume", {"session": "b"}, LOCAL).message)
        self.assertIn("grovy forget b first", self.err("session.new", {"name": "b", "path": "/t"}, LOCAL).message)


class TestCliSecondReview(unittest.TestCase):
    def test_start_env_compares_the_files(self):
        from grovylib import claude
        real = shutil.which(claude.claude_cmd()) or "/bin/sh"
        link = os.path.join(tempfile.mkdtemp(dir=TMP), "claude")
        os.symlink(real, link)
        home = os.path.expanduser("~")
        theirs = {"claude": link, "widgets": core.env("WIDGETS"), "home": home}
        with mock.patch.object(client, "sock_request", lambda m, **k: {"start_env": theirs}), \
                mock.patch.object(shutil, "which", lambda c: real), \
                mock.patch.object(core, "home_env", lambda: "~"):
            cli.check_start_env()   # the same files: no refusal

    def test_kill_waits_out_a_slow_but_live_grovyd(self):
        def sock_request(msg, timeout=2.0, wait_reply=True):
            if msg["type"] == "status":
                return {"pid": 1}   # it answers: busy (an ask on the phone), not wedged
            raise TimeoutError("timed out")
        with mock.patch.object(client, "sock_request", sock_request), mock.patch.object(cli, "here", lambda n: True), \
                mock.patch.object(sessions, "kill_session") as k, mock.patch("sys.stderr", io.StringIO()), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["kill", "t1"])
        k.assert_not_called()


class TestSessionNewPath(RouteCmdCase):
    """Review: session.new's path is canonical (~, relative to the CLI's folder, .., symlinks) before grants, a
    condition or an ask see it, and the session starts in exactly the folder that was decided on."""

    def setUp(self):
        super().setUp()
        self.secret = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.makedirs(os.path.join(self.secret, "x"))
        self.other = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.symlink(os.path.join(self.secret, "x"), os.path.join(self.other, "link"))
        p = mock.patch.object(projects, "folder_trusted", lambda p: True)
        p.start()
        self.addCleanup(p.stop)

    def ways(self):
        s, o = self.secret, self.other
        return [(registry.Caller("local", cwd="/"), s + "/x"),
                (registry.Caller("local", cwd=s), "x"),                                 # relative to the CLI's folder
                (registry.Caller("local", cwd=o), "../" + os.path.basename(s) + "/x"),   # ..
                (registry.Caller("local", cwd=o), "link"),                              # a symlink
                (registry.Caller("local", cwd="/"), o + "/../" + os.path.basename(s) + "/./x")]

    def test_a_condition_on_the_path_sees_the_canonical_one(self):
        write_grants({"deny": [{"rule": "session.new", "when": f"starts_with(_.args.path, \"{self.secret}\")"}]})
        for i, (c, path) in enumerate(self.ways()):
            self.assertEqual(self.err("session.new", {"name": f"z{i}", "path": path}, c).code, "denied", path)
        self.assertEqual(self.life.started, [])

    def test_a_rule_can_name_the_folder(self):
        write_grants({"deny": [f"session.new({self.secret}/**)"]})
        for i, (c, path) in enumerate(self.ways()):
            self.assertEqual(self.err("session.new", {"name": f"z{i}", "path": path}, c).code, "denied", path)
        self.call("session.new", {"name": "fine", "path": self.other}, registry.Caller("local", cwd="/"))
        self.assertEqual(self.life.started[-1][:2], ("fine", self.other))

    def test_home_is_expanded_before_grants(self):
        write_grants({"deny": [{"rule": "session.new", "when": f"starts_with(_.args.path, \"{self.secret}\")"}]})
        with mock.patch.dict(os.environ, {"HOME": self.secret}):
            e = self.err("session.new", {"name": "h", "path": "~/x"}, registry.Caller("local", cwd="/"))
        self.assertEqual(e.code, "denied")

    def test_the_ask_shows_where_it_runs(self):
        write_grants({"ask": ["session.new"]})
        out = {}
        c = registry.Caller("local", cwd=self.secret, wait=5)
        t = threading.Thread(target=lambda: out.update(r=self.call("session.new", {"name": "zz", "path": "x"}, c)),
                             daemon=True)
        t.start()
        for _ in range(500):
            if self.store.asks():
                break
            time.sleep(0.01)
        a = self.store.asks()[0]
        self.assertEqual(a["args"]["path"], self.secret + "/x")
        self.store.ask_answer(a["id"], "allow")
        t.join(5)
        self.assertEqual(out["r"]["path"], self.secret + "/x")
        self.assertEqual(self.life.started[-1][:2], ("zz", self.secret + "/x"))
