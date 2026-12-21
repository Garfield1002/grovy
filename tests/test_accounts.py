import os
import tempfile
import unittest
from unittest import mock

from grovylib import accounts, cli, sessions


class Accounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        override = mock.patch.dict(os.environ, GROVY_STATE_DIR=self.home, ANTHROPIC_API_KEY="dummy")
        override.start()
        self.addCleanup(override.stop)

    def test_login(self):
        with mock.patch.object(accounts.subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(cli.main(["account", "work"]), 1)
            self.assertEqual(accounts.profiles(), [])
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
        path = accounts.root() / "work"
        path.mkdir(parents=True)
        (path / ".signed-in").touch()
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
