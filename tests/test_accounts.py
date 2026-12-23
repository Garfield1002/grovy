import json
from pathlib import Path
import os
import tempfile
import unittest
from unittest import mock

from grovylib import accounts, cli, commands, projects, sessions, store


class Accounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        override = mock.patch.dict(os.environ, HOME=self.home, CLAUDE_CONFIG_DIR=self.home + "/.claude", GROVY_STATE_DIR=self.home + "/grovy", ANTHROPIC_API_KEY="dummy")
        override.start()
        self.addCleanup(override.stop)

    def test_login(self):
        with mock.patch.object(accounts.subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(cli.main(["account", "work"]), 1)
            self.assertEqual(accounts.profiles(), ["work"])
            run.return_value.returncode = 0
            self.assertEqual(cli.main(["account", "work", "--email", "a@example.org"]), 0)
            self.assertEqual(accounts.profiles(), ["work"])
            env = run.call_args.kwargs["env"]
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], accounts.directory("work"))
        for bad in ("../work", "/tmp", "missing", []):
            with self.assertRaises(ValueError):
                accounts.directory(bad)

    def test_launch_and_resume(self):
        path = Path(self.home) / ".claude-work"
        path.mkdir(parents=True)
        project = path / "projects" / "test"
        project.mkdir(parents=True)
        (project / "saved.jsonl").touch()
        with mock.patch.object(sessions.tmuxctl, "tmux") as tmux, \
                mock.patch.object(sessions.tmuxctl, "tmux_alive", return_value=False), \
                mock.patch.object(sessions.shutil, "which", return_value="claude"), \
                mock.patch.object(sessions.client, "notify_daemon"), mock.patch.object(sessions, "check_started"):
            tmux.return_value.returncode = 1
            for kind in ("sdk", "tui"):
                sessions.start_session(kind, self.home, kind=kind, profile="work")
                with sessions.registry_locked() as reg:
                    self.assertEqual(reg[kind]["profile"], "work")
                    reg[kind]["claude_session_id"] = "saved"
                sessions.resume_session(kind)
            calls = [c.args for c in tmux.call_args_list if c.args[0] == "new-session"]
            self.assertEqual(len(calls), 4)
            for args in calls:
                self.assertIn("CLAUDE_CONFIG_DIR=" + str(path), args)
            self.assertEqual(sum("--resume" in args for args in calls), 2)

    def test_account_commands(self):
        for alias in ("work", "personal"):
            folder = Path(self.home) / (".claude-" + alias) / "commands"
            folder.mkdir(parents=True)
            (folder / (alias + ".md")).write_text("Do something")
        for alias, other in (("work", "personal"), ("personal", "work")):
            names = [c["name"] for c in commands.commands_for(self.home, alias)]
            self.assertIn(alias, names)
            self.assertNotIn(other, names)

    def test_transfer(self):
        (Path(self.home) / ".claude-work").mkdir()
        daemon = store.Store(self.home, tmux_live=lambda: set())
        sid = "11111111-1111-4111-8111-111111111111"
        folder = Path(projects._project_dir(self.home))
        folder.mkdir(parents=True)
        src = folder / (sid + ".jsonl")
        original = json.dumps({"sessionId": sid, "cwd": self.home, "type": "user", "message": {"content": "hello"}})
        src.write_text(original)
        with mock.patch.object(daemon.lifecycle, "trusted_projects", return_value=[self.home]), \
                mock.patch.object(daemon.lifecycle, "start") as launch:
            for source, target in [(None, "work"), ("work", "")]:
                code, msg = daemon.create("new", self.home, False, resume=sid, profile=source, copy_to=target)
                self.assertEqual(code, 200, msg)
                self.assertEqual(launch.call_args.kwargs.get("profile"), target or None)
                flag, new = launch.call_args.args[2]
                self.assertEqual(flag, "--resume")
                self.assertNotEqual(new, sid)
                dst = Path(projects._project_dir(self.home, accounts.directory(target or None))) / (new + ".jsonl")
                self.assertEqual(json.loads(dst.read_text()), dict(json.loads(original), sessionId=new))
                self.assertEqual(src.read_text(), original)
                sid = new
            self.assertEqual(daemon.create("bad", self.home, False, resume=sid, copy_to="../bad")[0], 400)
            src.write_text(original + "\n{")
            self.assertEqual(daemon.create("bad", self.home, False, resume=src.stem, copy_to="work")[0], 409)
            self.assertEqual(len(projects.conversations(self.home, home=accounts.directory("work"))), 1)

    def test_registry_read_failure_keeps_profile(self):
        daemon = store.Store(self.home, tmux_live=lambda: {"a"})
        daemon._session("a")["profile"] = "work"
        with mock.patch.object(sessions, "registry", return_value={}), \
                mock.patch.object(sessions, "registry_readable", return_value=False):
            daemon.reconcile()
        self.assertEqual(daemon.sessions["a"]["profile"], "work")
