"""The Idle extension: Store.stop_if_quiet (the rules for what may be stopped), the plugin's sweep and its setting."""
import importlib.util
import os
import tempfile
import types
import unittest
from unittest import mock

from _base import ROOT, StoreCase, ev
from grovylib import appearance, core, plugins

spec = importlib.util.spec_from_file_location("idle_plugin", os.path.join(ROOT, "plugins", "idle.py"))
idle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(idle)


class TestIdle(StoreCase):
    def setUp(self):
        super().setUp()
        self.killed = []
        self.store.lifecycle = types.SimpleNamespace(kill=self.killed.append)
        self.store.ingest("a", ev("SessionStart", source="startup"))
        self.store.sessions["a"]["last_event"] -= 3600   # quiet for an hour

    def stop(self, quiet=1800):
        return self.store.stop_if_quiet("a", quiet, "test")

    def test_idle_session_is_stopped_and_recorded(self):
        self.assertEqual(self.stop()[0], 200)
        self.assertEqual(self.killed, ["a"])
        self.assertEqual(self.store.events["a"][-1]["type"], "Idle stop")

    def test_error_state_counts_as_idle(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))
        self.store.ingest("a", ev("StopFailure", error="rate_limit"))
        self.store.sessions["a"]["last_event"] -= 3600
        self.assertEqual(self.stop()[0], 200)

    def test_not_quiet_long_enough(self):
        self.assertEqual(self.stop(7200)[0], 409)
        self.assertEqual(self.killed, [])

    def test_working_agent_is_not_idle(self):
        self.store.ingest("a", ev("UserPromptSubmit", prompt="x"))
        self.store.sessions["a"]["last_event"] -= 3600
        self.assertEqual(self.stop()[0], 409)

    def test_background_work_is_not_idle(self):   # a background command or a subagent
        self.store.sessions["a"]["background"] = 1
        self.assertEqual(self.stop()[0], 409)

    def test_waiting_for_an_answer_is_not_idle(self):   # AskUserQuestion / ExitPlanMode
        for tool in ("AskUserQuestion", "ExitPlanMode"):
            self.store.open_permission("a", ev("PermissionRequest", tool_name=tool))
            self.store.sessions["a"]["last_event"] -= 3600
            self.assertEqual(self.stop()[0], 409, tool)
            self.store.perms.clear()

    def test_terminal_dialog_and_prompt_in_flight_are_not_idle(self):
        self.store.ingest("a", ev("Notification", notification_type="permission_prompt", message="x"))
        self.store.sessions["a"]["last_event"] -= 3600
        self.assertEqual(self.stop()[0], 409)
        self.store.sessions["a"]["state"] = "idle"
        self.store.prompts.append({"session": "a", "status": "queued"})
        self.assertEqual(self.stop()[0], 409)

    def test_sweep_skips_peers_and_exited(self):
        grovy = mock.Mock()
        grovy.sessions.return_value = [{"name": "a", "state": "idle"}, {"name": "p", "state": "idle", "machine": "m"},
                                       {"name": "x", "state": "exited"}]
        grovy.stop_if_quiet.return_value = (200, "stopped")
        self.assertEqual(idle.sweep(grovy, 5), ["a"])
        grovy.stop_if_quiet.assert_called_once_with("a", 300, "idle for 5 min")

    def test_minutes_setting(self):
        p = os.path.join(tempfile.mkdtemp(dir=self.dir), "c.json")
        self.assertEqual(idle.load_minutes(p), 30)
        for bad in ('{"minutes": 0}', '{"minutes": 1441}', '{"minutes": "9"}', '{"minutes": true}', "junk"):
            with open(p, "w") as f:
                f.write(bad)
            self.assertEqual(idle.load_minutes(p), 30, bad)
        with open(p, "w") as f:
            f.write('{"minutes": 45}')
        self.assertEqual(idle.load_minutes(p), 45)

    def test_off_by_default_until_switched_on(self):
        with mock.patch.object(core, "state_dir", lambda: self.dir):
            api = plugins.Api(types.SimpleNamespace(), "idle")
            self.assertFalse(api.extension_on("idle"))
            self.assertTrue(api.extension_on("git"))
            appearance.set_extension("idle", True)
            self.assertTrue(api.extension_on("idle"))
            appearance.set_extension("idle", False)
            self.assertFalse(api.extension_on("idle"))
            appearance.set_extension("git", False)
            self.assertFalse(api.extension_on("git"))


if __name__ == "__main__":
    unittest.main()
