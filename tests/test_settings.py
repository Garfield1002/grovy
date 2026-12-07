"""grovylib/settings.py: the allowlisted, typed settings document other machines read and write (`/api/config`)."""
import importlib.util
import os
import tempfile
import types
import unittest
from unittest import mock

import _base as base   # shared bootstrap (private state, config)

from grovylib import appearance, claude, core, graft, setupflow, settings   # noqa: E402

spec = importlib.util.spec_from_file_location("idle_plugin", os.path.join(base.ROOT, "plugins", "idle.py"))
idle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(idle)


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=base.TMP)
        p = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.dir, "GROVY_TRUNK_ONLY": "0",
                                         "XDG_CONFIG_HOME": os.path.join(self.dir, "cfg")})
        p.start()
        self.addCleanup(p.stop)

    def keys(self, doc):
        return {s["key"]: s for s in doc["settings"]}


class TestDocument(Sandbox):
    def test_the_document_is_typed_and_keyed_by_setting_name(self):
        s = self.keys(settings.document(False))
        self.assertEqual({k: v["type"] for k, v in s.items()},
                         {"idle.on": "bool", "idle.minutes": "int", "model.default": "choice"})
        self.assertEqual((s["idle.on"]["value"], s["idle.on"]["default"]), (False, False))
        self.assertEqual((s["idle.minutes"]["value"], s["idle.minutes"]["min"], s["idle.minutes"]["max"]), (30, 1, 1440))
        self.assertEqual(s["model.default"]["value"], "")
        self.assertEqual([c["value"] for c in s["model.default"]["choices"]],
                         [""] + [m for m, _ in claude.MODELS])   # as /api/model lists them
        for v in s.values():
            self.assertTrue(v["label"])

    def test_read_only_items_are_yes_or_no_never_a_value_or_a_path(self):
        os.makedirs(os.path.join(self.dir, "cfg", "grovy", "plugins"))
        with mock.patch.dict(os.environ, {"GROVY_NOTIFY_CMD": "/secret/path --token abc", "GROVY_TERMINAL": "on"}):
            ro = {r["key"]: r["value"] for r in settings.document(False)["readonly"]}
            raw = repr(settings.document(False))
        self.assertEqual(ro, {"terminal": True, "notify": True, "plugins": True, "instructions": False})
        self.assertNotIn("secret", raw)
        self.assertNotIn(self.dir, raw)

    def test_a_gateway_has_no_settings_of_its_own(self):
        doc = settings.document(True)
        self.assertEqual(doc["settings"], [])
        self.assertTrue(doc["readonly"])
        self.assertEqual(settings.apply({"key": "idle.on", "value": True}, True)[0], 400)


class TestApply(Sandbox):
    def test_a_value_lands_in_the_backend_the_one_machine_screens_use(self):
        code, doc = settings.apply({"key": "idle.on", "value": True}, False)
        self.assertEqual(code, 200)
        self.assertEqual(self.keys(doc)["idle.on"]["value"], True)
        self.assertNotIn("idle", appearance.extensions_off())   # ⚙ → Extensions' own backend
        settings.apply({"values": {"idle.minutes": 45, "model.default": "claude-haiku-5-5"}}, False)
        self.assertEqual(settings.load_idle_minutes(os.path.join(self.dir, "plugins", "idle", "config.json")), 45)
        self.assertEqual(claude.default_model(), "claude-haiku-5-5")   # ⚙ → Model's own backend
        self.assertEqual(claude.model_info()["model"], "claude-haiku-5-5")
        settings.apply({"key": "idle.on", "value": False}, False)
        self.assertIn("idle", appearance.extensions_off())
        settings.apply({"key": "model.default", "value": ""}, False)
        self.assertIsNone(claude.default_model())

    def test_the_idle_plugins_route_and_the_setting_share_one_file(self):
        routes = {}
        grovy = types.SimpleNamespace(data_dir=lambda: os.path.join(self.dir, "plugins", "idle"),
                                      route=lambda m, p: (lambda fn: routes.setdefault((m, p), fn)),
                                      extension_on=lambda n: False, log=lambda m: None, setting=settings.get,
                                      set_setting=lambda k, v: settings.apply({"key": k, "value": v}, False))
        os.makedirs(grovy.data_dir())
        with mock.patch.object(idle.threading, "Thread"):
            idle.setup(grovy)
        req = lambda b: types.SimpleNamespace(body=b)   # noqa: E731
        self.assertEqual(routes[("POST", "config")](req({"minutes": 12}))[0], 200)
        self.assertEqual(self.keys(settings.document(False))["idle.minutes"]["value"], 12)
        settings.apply({"key": "idle.minutes", "value": 90}, False)
        self.assertEqual(routes[("GET", "config")](req(None))["minutes"], 90)
        self.assertEqual(routes[("POST", "config")](req({"minutes": 0}))[0], 400)   # the same validation

    def test_bounds_and_types(self):
        for key, bad in [("idle.minutes", 0), ("idle.minutes", 1441), ("idle.minutes", "5"), ("idle.minutes", True),
                         ("idle.minutes", 2.5), ("idle.minutes", None), ("idle.on", 1), ("idle.on", "true"),
                         ("model.default", 5), ("model.default", "-rm"), ("model.default", "a b")]:
            with self.subTest(key=key, bad=bad):
                self.assertEqual(settings.apply({"key": key, "value": bad}, False)[0], 400)
        self.assertEqual(settings.apply({"key": "idle.minutes", "value": 1440}, False)[0], 200)
        self.assertEqual(settings.apply({"key": "idle.minutes", "value": 1}, False)[0], 200)

    def test_nothing_off_the_list_is_settable(self):
        for key in ("terminal", "notify", "plugins", "instructions", "GROVY_TERMINAL", "claude", "port", "token",
                    "__proto__", ""):
            with self.subTest(key=key):
                code, res = settings.apply({"key": key, "value": True}, False)
                self.assertEqual(code, 400)
                self.assertIn("not a setting", res["error"])
        for body in ({}, {"key": "idle.on"}, {"values": {}}, {"values": 5}, {"key": 3, "value": 1}):
            self.assertEqual(settings.apply(body, False)[0], 400, body)

    def test_one_bad_value_applies_none(self):
        code, _ = settings.apply({"values": {"idle.on": True, "idle.minutes": 0}}, False)
        self.assertEqual(code, 400)
        self.assertIn("idle", appearance.extensions_off())
        code, _ = settings.apply({"values": {"idle.on": True, "terminal": True}}, False)
        self.assertEqual(code, 400)
        self.assertIn("idle", appearance.extensions_off())
        code, _ = settings.apply({"values": {"idle.on": True, "model.default": "not a model!"}}, False)
        self.assertEqual(code, 400)   # the model backend's refusal is checked up front, before idle.on is saved
        self.assertIn("idle", appearance.extensions_off())

    def test_each_change_is_logged_on_the_daemon(self):
        with mock.patch("sys.stderr") as err:
            settings.apply({"key": "idle.minutes", "value": 20}, False)
        self.assertIn("idle.minutes", "".join(c.args[0] for c in err.write.call_args_list))


class TestGraftTerminalDefault(unittest.TestCase):
    def test_setup_of_a_graft_offers_no_terminal_unless_chosen_before(self):
        seen = []
        for rec in ({}, {"terminal": True}):
            plan = mock.Mock(return_value=[])
            with mock.patch.object(setupflow.shutil, "which", return_value="/bin/x"), \
                    mock.patch.object(graft, "ask_trunk", return_value=("hub", set())), \
                    mock.patch.object(graft, "ask_name", return_value="pc"), \
                    mock.patch.object(graft, "plan", return_value=[]), \
                    mock.patch.object(setupflow, "plan_trunk", plan), \
                    mock.patch.object(setupflow.install, "have_systemd", return_value=False), \
                    mock.patch.object(setupflow.tui, "step"), mock.patch.object(setupflow.tui, "interactive", return_value=False), \
                    mock.patch.object(setupflow, "review_and_apply", return_value=False):
                a = types.SimpleNamespace(trunk=None, name=None, port=7400, no_service=True, dry_run=True)
                setupflow._setup_graft(a, rec, 4)
            seen.append(plan.call_args.kwargs["terminal"])
        self.assertEqual(seen, [False, True])


if __name__ == "__main__":
    unittest.main()
