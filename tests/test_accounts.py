"""Claude accounts (grovylib/accounts.py): which configuration directory a session's Claude gets, each account's own
trusted folders, copying a conversation between accounts."""
import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _base import TMP, grovyd
from grovylib import accounts, claude, cli, commands, core, manage, plugins, projects, remote, sessions, sidequery, store

SID = "11111111-1111-4111-8111-111111111111"


class Accounts(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        env = mock.patch.dict(os.environ, HOME=self.home, GROVY_STATE_DIR=self.home + "/grovy", ANTHROPIC_API_KEY="dummy",
                              TMPDIR="/nonexistent-tmp")
        env.start()
        self.addCleanup(env.stop)
        del os.environ["CLAUDE_CONFIG_DIR"]   # Claude's default, as nearly everyone has it (env.stop puts it back)
        self.proj = os.path.join(self.home, "proj")
        os.makedirs(self.proj + "/.git")   # a repo is its own trust boundary, whatever is above the test's folder
        self.trust(None, self.proj)

    def account(self, name):
        d = Path(self.home) / (".claude-" + name)
        d.mkdir(exist_ok=True)
        if not (d / ".claude.json").exists():
            (d / ".claude.json").write_text('{"kept": 1}')
        return d

    def trust(self, name, *paths):
        f = Path(self.home) / ".claude.json" if name is None else self.account(name) / ".claude.json"
        f.write_text(json.dumps({"kept": 1, "projects": {p: {"hasTrustDialogAccepted": True} for p in paths}}))

    def conversation(self, home, sid=SID, tail=""):
        d = Path(projects._project_dir(self.proj, home))
        d.mkdir(parents=True, exist_ok=True)
        row = {"sessionId": sid, "session_id": sid, "cwd": self.proj, "type": "user", "message": {"content": "hello"}}
        (d / (sid + ".jsonl")).write_text(json.dumps(row) + "\n" + tail)
        return d / (sid + ".jsonl")

    def copies(self, home):
        return list(Path(projects._project_dir(self.proj, home)).glob("*.jsonl"))

    def daemon(self, live=()):
        s = store.Store(self.home, tmux_live=lambda: set(live))
        start = mock.patch.object(s.lifecycle, "start")
        self.launch = start.start()
        self.addCleanup(start.stop)
        return s

    @contextlib.contextmanager
    def tmux(self):
        """start_session/resume_session without tmux; yields the list of argument tuples of each new-session."""
        started = []

        def tmux(*args, **kw):
            if args[0] == "new-session":
                started.append(args)
            return mock.Mock(returncode=1, stdout="%1")
        with mock.patch.object(sessions.tmuxctl, "tmux", tmux), \
                mock.patch.object(sessions.tmuxctl, "tmux_alive", return_value=False), \
                mock.patch.object(sessions.tmuxctl, "tmux_managed", return_value={}), \
                mock.patch.object(sessions.shutil, "which", return_value="claude"), \
                mock.patch.object(sessions.client, "notify_daemon"), mock.patch.object(sessions, "check_started"):
            yield started

    @staticmethod
    def config_dirs(args):
        return [a.split("=", 1)[1] for a in args if a.startswith("CLAUDE_CONFIG_DIR=")]

    # ------------------------------------------------------------ which accounts there are
    def test_login(self):
        def signs_in(cmd, env):
            (Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text("{}")
            return mock.Mock(returncode=0)
        with mock.patch.object(accounts.subprocess, "run", side_effect=signs_in) as run, \
                mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "http://x", "CLAUDE_CODE_USE_BEDROCK": "1"}):
            self.assertEqual(cli.main(["account", "work", "--email", "a@example.org"]), 0)
            env = run.call_args.kwargs["env"]
        self.assertEqual(accounts.profiles(), ["work"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], accounts.directory("work"))
        self.assertEqual(set(env) & set(accounts.OVERRIDES), set())
        for bad in ("../work", "/tmp", "missing", "", []):
            self.assertRaises(ValueError, accounts.directory, bad)

    def test_another_tools_folder_is_not_an_account(self):
        (Path(self.home) / ".claude-mem").mkdir()   # (claude-mem's data)
        self.account("work")
        self.assertEqual(accounts.profiles(), ["work"])
        self.assertRaises(ValueError, accounts.directory, "mem")

    def test_a_folder_that_cannot_be_read_is_skipped(self):
        """Regression: ~/.claude-root, another user's, made /api/model fail."""
        self.account("work")
        self.account("root").chmod(0)
        self.addCleanup(self.account("work").parent.joinpath(".claude-root").chmod, 0o700)
        self.assertEqual(claude.model_info()["profiles"], ["work"])

    # ------------------------------------------------------------ what a session's Claude is given
    def test_a_default_session_gets_no_config_dir(self):
        """Regression: it got CLAUDE_CONFIG_DIR=~/.claude, with which Claude reads ~/.claude/.claude.json and not
        ~/.claude.json: no trusted folders, no MCP servers, and the first-run questions again."""
        with self.tmux() as started:
            for kind in ("sdk", "tui"):
                sessions.start_session(kind, self.proj, kind=kind)
                sessions.resume_session(kind)
        self.assertEqual(len(started), 4)
        for args in started:
            self.assertEqual(self.config_dirs(args), [])
            self.assertEqual(args[args.index("--") + 1:][:3], ("env", "-u", "CLAUDE_CONFIG_DIR"))   # nor tmux's own
            self.assertNotIn("ANTHROPIC_API_KEY", args)   # the user's own key keeps working

    def test_an_account_session_keeps_its_account(self):
        path = self.account("work")
        self.trust("work", self.proj)
        self.conversation(str(path))
        with self.tmux() as started:
            for kind in ("sdk", "tui"):
                sessions.start_session(kind, self.proj, kind=kind, profile="work")
                with sessions.registry_locked() as reg:
                    self.assertEqual(reg[kind]["profile"], "work")
                    reg[kind]["claude_session_id"] = SID
                sessions.resume_session(kind)
        self.assertEqual(len(started), 4)
        for args in started:
            self.assertEqual(self.config_dirs(args), [str(path)])
            self.assertLess(args.index("ANTHROPIC_API_KEY"), args.index("CLAUDE_CODE_USE_BEDROCK"))
        self.assertEqual(sum("--resume" in args for args in started), 2)

    def test_resume_uses_the_config_dir_the_session_started_with(self):
        """Regression: a session started with CLAUDE_CONFIG_DIR set was resumed by the daemon, which has none, in
        ~/.claude: "never saved", so a new conversation replaced it. And the other way round."""
        other = os.path.join(self.home, "elsewhere")
        self.conversation(other)
        self.conversation(None)
        with self.tmux() as started:
            for name, at_start, at_resume in (("a", other, None), ("b", None, other)):
                for value, act in ((at_start, "start"), (at_resume, "resume")):
                    with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": value or ""}):
                        if act == "start":
                            sessions.start_session(name, self.proj)
                            with sessions.registry_locked() as reg:
                                reg[name]["claude_session_id"] = SID
                        else:
                            self.assertIn("(conversation", sessions.resume_session(name))
        self.assertEqual([self.config_dirs(a) for a in started], [[other], [other], [], []])

    def test_tmuxs_config_dir_is_the_default_ones(self):
        """Set in tmux's environment only: default sessions run with it, so trust and conversations go by it too."""
        other = os.path.join(self.home, "other")
        os.makedirs(other)
        answer = mock.Mock(returncode=0, stdout=f"CLAUDE_CONFIG_DIR={other}\n")
        with self.tmux() as started:
            with mock.patch.object(accounts.tmuxctl, "tmux", return_value=answer):
                accounts.adopt_default()          # the daemon starts
            self.assertFalse(projects.folder_trusted(self.proj))
            self.assertEqual(accounts.default_dir(), other)
            sessions.start_session("a", self.proj)
        self.assertEqual(self.config_dirs(started[0]), [other])

    def test_the_users_only_login_in_an_account_like_folder_is_the_default(self):
        """Regression: CLAUDE_CONFIG_DIR=~/.claude-work everywhere made `grovy new` a second account's session: API key
        and gateway removed, and its open conversation offered again."""
        path = str(self.account("work"))
        self.trust("work", self.proj)
        self.conversation(path)
        os.environ["CLAUDE_CONFIG_DIR"] = path
        accounts.adopt_default()
        with self.tmux() as started, mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["new", "s", self.proj]), 0)
        self.assertNotIn("profile", sessions.registry()["s"])
        self.assertNotIn("ANTHROPIC_BASE_URL", started[0])
        with sessions.registry_locked() as reg:
            reg["s"]["claude_session_id"] = SID
        st = self.daemon(live={"s"})
        st.reconcile()
        st.sessions["s"]["state"] = "idle"
        self.assertEqual([c["open_in"] for c in st.conversations(self.proj)[1]], ["grovy:s"])

    def test_an_old_entry_resumes_in_the_default_home_not_the_shells(self):
        work = str(self.account("work"))
        self.conversation(work)
        self.conversation("")
        accounts.adopt_default()
        with sessions.registry_locked() as reg:
            reg["old"] = {"name": "old", "cwd": self.proj, "claude_session_id": SID, "args": []}
        with self.tmux() as started, mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": work}):
            self.assertIn("(conversation", sessions.resume_session("old"))
        self.assertEqual(self.config_dirs(started[0]), [])
        self.assertIsNone(sessions.registry()["old"]["config_dir"])

    def test_resume_asks_when_the_folder_is_not_trusted_any_more(self):
        """Regression: an SDK session resumed in a folder its account (removed, then signed in again) doesn't trust."""
        self.conversation(str(self.account("work")))
        entry = {"cwd": self.proj, "claude_session_id": SID, "args": [], "kind": "sdk", "profile": "work"}
        with sessions.registry_locked() as reg:
            reg["w"] = dict(entry, name="w")
        st = self.daemon()
        with self.tmux() as started:
            code, why = st.resume("w")
            self.assertEqual((code, why.folder), (428, self.proj))
            self.assertEqual(st.resume("w", trust=self.home)[0], 428)
            self.assertEqual(started, [])
            self.assertEqual(st.resume("w", trust=why.folder)[0], 200)
            self.assertEqual(st.resume("w")[0], 200)
        self.assertEqual(len(started), 2)

    def test_the_recorded_config_dir_is_not_removed_again(self):
        self.assertEqual(accounts.env_prefix(None, "/x"), [])
        self.assertEqual(accounts.env_prefix(None, None), ["env", "-u", "CLAUDE_CONFIG_DIR"])

    def test_the_real_lifecycle_passes_the_account_on(self):
        with mock.patch.object(sessions, "start_session") as start, mock.patch.object(sessions, "check_started"):
            manage.Lifecycle.start("n", self.proj, [], kind="sdk", profile="work")
        self.assertEqual(start.call_args.kwargs["profile"], "work")

    def test_a_side_question_runs_as_the_session(self):
        work = str(self.account("work"))
        src = self.conversation(work)
        with sessions.registry_locked() as reg:
            reg["w"] = {"name": "w", "cwd": self.proj, "profile": "work"}
            reg["c"] = {"name": "c", "cwd": self.proj, "config_dir": "/x/cfg"}
        st = store.Store(self.home, tmux_live=lambda: {"w", "c"})
        st.reconcile()
        self.assertEqual((st.sessions["w"]["profile"], st.sessions["w"]["home"], st.sessions["c"]["home"]), ("work", work, "/x/cfg"))
        self.assertNotIn("home", st.summary("w"))
        os.makedirs(self.home + "/cfg")
        for kw, want in (({"profile": "work"}, work), ({"home": self.home + "/cfg"}, self.home + "/cfg"), ({"home": ""}, None)):
            with mock.patch.object(sidequery.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="yes")) as run, \
                    mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/shell"}):
                self.assertEqual(sidequery.run(str(src), "q", **kw), "yes")
            self.assertEqual(run.call_args.kwargs["env"].get("CLAUDE_CONFIG_DIR"), want)
            self.assertEqual("ANTHROPIC_API_KEY" in run.call_args.kwargs["env"], "profile" not in kw)

    def test_grovy_new_records_the_account_of_its_environment(self):
        path = self.account("work")
        self.trust("work", self.proj)
        with self.tmux(), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(path)}):
            self.assertEqual(cli.main(["new", "w", self.proj]), 0)
        self.assertEqual(sessions.registry()["w"]["profile"], "work")

    def test_the_hint_after_a_failed_start_names_the_account(self):
        path = self.account("work")
        with sessions.registry_locked() as reg:
            reg["w"] = {"name": "w", "profile": "work"}
        with mock.patch.object(sessions.tmuxctl, "tmux_alive", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "CLAUDE_CONFIG_DIR=" + str(path)):
                sessions.check_started("w", self.proj, [], wait=0)

    def test_env_version_is_unchanged(self):
        """A default session starts as before, so running ones must not all be offered an Update."""
        self.assertEqual(claude.SESSION_ENV_VERSION, 1)

    def test_account_commands(self):
        for alias in ("work", "personal"):
            folder = self.account(alias) / "commands"
            folder.mkdir()
            (folder / (alias + ".md")).write_text("Do something")
        for alias, other in (("work", "personal"), ("personal", "work")):
            names = [c["name"] for c in commands.commands_for(self.home, accounts.directory(alias))]
            self.assertIn(alias, names)
            self.assertNotIn(other, names)

    # ------------------------------------------------------------ trust: each account its own
    def test_an_account_does_not_inherit_trust(self):
        """Regression: only ~/.claude.json was read, so an account's Claude stopped at a trust dialog grovy can't see."""
        work = self.account("work")
        only = os.path.join(self.home, "only-work")
        os.makedirs(only + "/.git")
        self.assertTrue(projects.folder_trusted(self.proj))
        self.assertFalse(projects.folder_trusted(self.proj, str(work)))
        st = self.daemon()
        code, msg = st.create("n", self.proj, False, profile="work")
        self.assertEqual(code, 428)
        self.assertIn("'work'", msg)
        self.assertEqual(msg.folder, self.proj)
        for no in (None, True, "true", self.home):   # only the folder the question named
            self.assertEqual(st.create("n", self.proj, False, profile="work", trust=no)[0], 428)
        self.launch.assert_not_called()
        self.assertFalse(projects.folder_trusted(self.proj, str(work)))
        before = (Path(self.home) / ".claude.json").read_text()
        self.launch.side_effect = lambda *a, **k: self.assertTrue(projects.folder_trusted(self.proj, str(work)))
        self.assertEqual(st.create("n", self.proj, False, profile="work", trust=self.proj)[0], 200)
        self.assertEqual(self.launch.call_args.kwargs["profile"], "work")
        self.assertEqual(json.loads((work / ".claude.json").read_text())["kept"], 1)
        self.assertEqual((Path(self.home) / ".claude.json").read_text(), before)
        # a yes is for a listed folder only, never a way to trust any path
        self.assertEqual(st.create("m", only, False, profile="work", trust=only)[0], 400)
        self.assertEqual(st.create("m", only, False, trust=only)[0], 400)
        self.trust("work", only)
        self.assertEqual(st.folders("work")[1], sorted([self.proj, only]))
        self.assertEqual(st.folders()[1], [self.proj])
        self.assertEqual(st.folders("nope")[0], 400)

    def test_the_question_names_the_repo_and_is_not_asked_needlessly(self):
        work = self.account("work")
        sub = os.path.join(self.proj, "packages", "sub")
        os.makedirs(sub)
        self.trust(None, self.proj, sub)
        st = self.daemon()
        code, msg = st.create("n", sub, False, profile="work")
        self.assertEqual(code, 428)
        self.assertIn(f"doesn't trust {self.proj} yet (the repository {sub} is in)", msg)
        self.trust("work", self.proj)   # trusted through its repo, though the account never opened `sub`
        self.assertNotIn(sub, projects.trusted_projects(str(work)))
        self.assertEqual(st.create("n", sub, False, profile="work")[0], 200)

    def test_a_conversation_open_in_one_account_is_not_open_in_another(self):
        self.trust("work", self.proj)
        self.conversation(None)
        self.conversation(accounts.directory("work"))   # the same id: ~/.claude copied by hand
        st = self.daemon(live={"d"})
        st._session("d").update(claude_session_id=SID, state="idle")
        self.assertEqual(st.create("n", self.proj, False, resume=SID)[0], 409)
        self.assertEqual(st.create("n", self.proj, False, resume=SID, profile="work")[0], 200)

    # ------------------------------------------------------------ copying a conversation
    def test_copy_to_another_account_and_back(self):
        work = self.account("work")
        src = self.conversation(None, tail='{"half')   # an open conversation's last line may be half-written
        original = src.read_text()
        st = self.daemon()
        self.assertEqual(st.create("n", self.proj, False, resume=SID, copy_to="work")[0], 428)
        self.assertEqual(self.copies(str(work)), [])     # asked first, nothing copied yet
        sid = SID
        for source, target in ((None, "work"), ("work", "")):
            code, msg = st.create("n", self.proj, False, resume=sid, profile=source, copy_to=target, trust=self.proj)
            self.assertEqual(code, 200, msg)
            self.assertEqual(self.launch.call_args.kwargs.get("profile"), target or None)
            flag, new = self.launch.call_args.args[2]
            self.assertEqual(flag, "--resume")
            self.assertNotEqual(new, sid)
            home = accounts.directory(target or None)
            rows = [json.loads(x) for x in (Path(projects._project_dir(self.proj, home)) / (new + ".jsonl")).read_text().splitlines()]
            self.assertEqual(rows, [dict(json.loads(original.splitlines()[0]), sessionId=new, session_id=new)])
            sid = new
        self.assertEqual(src.read_text(), original)
        for bad in ("../bad", "nope", ["work"]):
            self.assertEqual(st.create("n", self.proj, False, resume=SID, copy_to=bad)[0], 400)
        self.assertEqual(st.create("n", self.proj, False, copy_to="work")[0], 400)

    def test_a_copy_is_private_and_whole_or_not_there(self):
        work = str(self.account("work"))
        self.conversation(None)
        copy = projects.copy_conversation(self.proj, SID, None, work)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        copy.unlink()
        with mock.patch.object(projects.json, "dumps", side_effect=OSError("disk full")):
            self.assertRaises(OSError, projects.copy_conversation, self.proj, SID, None, work)
        self.assertEqual(self.copies(work), [])

    def test_a_failed_start_leaves_no_copy(self):
        """Regression: every failed try left one more duplicate conversation in the other account."""
        work = self.account("work")
        self.trust("work", self.proj)
        self.conversation(None)
        st = self.daemon()
        self.launch.side_effect = RuntimeError("claude exited immediately")
        self.assertEqual(st.create("n", self.proj, False, resume=SID, copy_to="work")[0], 409)
        self.assertEqual(self.copies(str(work)), [])
        st = self.daemon(live={"n"})   # the session is there after all: its conversation is left alone
        self.launch.side_effect = RuntimeError("tmux answered late")
        self.assertEqual(st.create("n", self.proj, False, resume=SID, copy_to="work")[0], 409)
        self.assertEqual(len(self.copies(str(work))), 1)
        st = self.daemon()               # it runs, but couldn't be tagged as grovy's
        self.launch.side_effect = RuntimeError("set-option failed")
        with mock.patch.object(sessions.tmuxctl, "tmux", return_value=mock.Mock(returncode=0)):
            self.assertEqual(st.create("n", self.proj, False, resume=SID, copy_to="work")[0], 409)
        self.assertEqual(len(self.copies(str(work))), 2)

    # ------------------------------------------------------------ the daemon
    def test_a_plugins_like_keeps_the_account(self):
        """Regression: Rewind of an account's session looked for the conversation in the default account."""
        self.trust("work", self.proj)
        self.conversation(accounts.directory("work"))
        st = self.daemon()
        with sessions.registry_locked() as reg:
            reg["w"] = {"name": "w", "cwd": self.proj, "kind": "sdk", "profile": "work", "args": []}
        api = object.__new__(plugins.Api)
        api._host = mock.Mock(store=st)
        with mock.patch.object(plugins.Api, "_alive"):
            self.assertEqual(api.start_session("w-rw", self.proj, resume=SID, like="w"), (200, "started"))
        self.assertEqual(self.launch.call_args.kwargs["profile"], "work")

    def test_update_does_not_stop_a_session_whose_account_is_gone(self):
        with sessions.registry_locked() as reg:
            reg["w"] = {"name": "w", "cwd": self.proj, "kind": "sdk", "profile": "gone"}
        st = self.daemon(live={"w"})
        st._session("w")["state"] = "idle"
        with mock.patch.object(st.lifecycle, "kill") as kill:
            self.assertEqual(st.restart("w", force=True)[0], 409)
        kill.assert_not_called()

    def test_another_accounts_folders_are_known_to_plugins_that_ask(self):
        only = os.path.join(self.home, "only-work")
        os.makedirs(only + "/.git")
        self.trust("work", only)
        api = object.__new__(plugins.Api)
        api._host = mock.Mock(store=self.daemon())
        with mock.patch.object(plugins.Api, "_alive"):
            self.assertEqual(api.trusted_projects(), [self.proj])
            self.assertEqual(api.trusted_projects(any_account=True), sorted([self.proj, only]))

    def test_update_asks_before_it_stops_an_untrusted_session(self):
        """A folder can lose its trust with no second account: `git init` makes it a trust boundary of its own."""
        plain = os.path.join(self.home, "dev", "plain")
        os.makedirs(plain + "/.git")
        self.trust(None, os.path.dirname(plain))   # trusted through its parent, until the `git init`
        with sessions.registry_locked() as reg:
            reg["s"] = {"name": "s", "cwd": plain, "kind": "sdk", "config_dir": None}
        st = self.daemon(live={"s"})
        st._session("s")["state"] = "idle"
        with mock.patch.object(st.lifecycle, "kill") as kill, mock.patch.object(st.lifecycle, "resume", return_value="resumed") as resume:
            code, why = st.restart("s")
            self.assertEqual((code, why.folder), (428, plain))
            kill.assert_not_called()
            self.assertEqual(st.restart("s", trust=why.folder)[0], 200)
        resume.assert_called_once_with("s", trust=plain)

    def test_a_refused_second_daemon_does_not_change_the_default(self):
        Path(core.sock_path()).touch()
        with mock.patch.object(grovyd.client, "sock_request", return_value={}), mock.patch("sys.stderr", io.StringIO()), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/other"}):
            self.assertEqual(grovyd.serve("127.0.0.1", 0), 1)
        self.assertFalse(os.path.exists(accounts._default_path()))

    def test_resume_trust_on_another_machine(self):
        """Regression: --trust was dropped silently. A trunk gets it over ssh; a graft's API can't, which is said."""
        def args():
            return argparse.Namespace(cmd="resume", name="m:x", fresh=False, trust=True)
        with mock.patch.object(remote, "resolve", return_value=("trunk", "host")), \
                mock.patch.object(remote, "on_trunk", return_value=0) as on:
            remote.run(args())
        self.assertEqual(on.call_args.args[1], ["resume", "x", "--trust"])
        with mock.patch.object(remote, "resolve", return_value=("graft", mock.Mock())), mock.patch.object(remote, "_call") as call, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertRaises(SystemExit, remote.run, args())
        self.assertIn("--trust", err.getvalue())
        call.assert_not_called()

    def test_registry_read_failure_keeps_profile(self):
        daemon = store.Store(self.home, tmux_live=lambda: {"a"})
        daemon._session("a")["profile"] = "work"
        with mock.patch.object(sessions, "registry", return_value={}), \
                mock.patch.object(sessions, "registry_readable", return_value=False):
            daemon.reconcile()
        self.assertEqual(daemon.sessions["a"]["profile"], "work")


if __name__ == "__main__":
    unittest.main()
