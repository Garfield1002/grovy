"""Split out of the old test_grovy.py: the prompt queue, commands, steering and lifecycle. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
import types
import uuid
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestCommands(StoreCase):
    def setUp(self):
        super().setUp()
        self.proj = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(self.proj, ".claude", "skills", "hello"))
        with open(os.path.join(self.proj, ".claude", "skills", "hello", "SKILL.md"), "w") as f:
            f.write("---\nname: hello\ndescription: says hi\n---\nbody\n")
        os.makedirs(os.path.join(self.proj, ".claude", "commands", "git"))
        with open(os.path.join(self.proj, ".claude", "commands", "git", "pr.md"), "w") as f:
            f.write("Open a pull request\n")
        self.store.sessions["a"]["cwd"] = self.proj
        self.store.ingest("a", ev("SessionStart"))
        self.store.sessions["a"]["cwd"] = self.proj
        commands._cmd_cache.clear()
        self.store.paste = lambda n, t, command=False, **k: self.pasted.append((n, t, command))

    def test_discovery(self):
        names = {c["name"]: c for c in commands.commands_for(self.proj)}
        self.assertIn("clear", names)
        self.assertEqual(names["hello"]["description"], "says hi")
        self.assertEqual(names["git:pr"]["description"], "Open a pull request")

    def test_bundled_skills_and_precedence(self):
        names = {c["name"]: c for c in commands.commands_for(self.proj)}
        self.assertEqual(names["code-review"]["source"], "bundled")
        self.assertNotIn("keybindings-help", names)   # Claude-only: refused locally, no hook
        home = tempfile.mkdtemp(dir=TMP)
        for root, name, desc in ((self.proj + "/.claude", "run", "project run"), (home, "run", "user run"),
                                 (home, "hello", "user hello")):
            os.makedirs(os.path.join(root, "skills", name), exist_ok=True)
            with open(os.path.join(root, "skills", name, "SKILL.md"), "w") as f:
                f.write(f"---\nname: {name}\ndescription: {desc}\n---\n")
        commands._cmd_cache.clear()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            names = {c["name"]: c for c in commands.commands_for(self.proj)}
        self.assertEqual(names["run"]["description"], "project run")   # project beats user beats bundled
        self.assertEqual(names["hello"]["description"], "says hi")


    def _plugins(self, installs, desc="  Fix an issue\n"):
        home = tempfile.mkdtemp(dir=TMP)
        plug = {}
        for key, inst in installs.items():
            root = os.path.join(home, "plugins", "cache", key)
            os.makedirs(os.path.join(root, "skills", "linear-issue"))
            with open(os.path.join(root, "skills", "linear-issue", "SKILL.md"), "w") as f:
                f.write("---\nname: linear-issue\ndescription: >\n" + desc + "---\n# Linear\n")
            plug[key] = [dict(inst, installPath=root)]
        with open(os.path.join(home, "plugins", "installed_plugins.json"), "w") as f:
            json.dump({"plugins": plug}, f)
        with open(os.path.join(home, "settings.json"), "w") as f:  # Claude Code writes an explicit entry on install
            json.dump({"enabledPlugins": {k: True for k in plug}}, f)
        return home

    def _names(self, home, cwd=None):
        commands._cmd_cache.clear()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            return {c["name"]: c for c in commands.commands_for(cwd or self.proj)}

    def test_plugin_skills(self):
        names = self._names(self._plugins({"tarmac@m": {"scope": "user"}}))
        self.assertEqual(names["tarmac:linear-issue"]["source"], "plugin")
        self.assertEqual(names["tarmac:linear-issue"]["description"], "Fix an issue")

    def test_plugin_block_scalars(self):
        for style in (">+", "|-", ">2"):
            meta = os.path.join(tempfile.mkdtemp(dir=TMP), "SKILL.md")
            with open(meta, "w") as f:
                f.write("---\ndescription: %s\n  one\n  two\nname: x\n---\n# H\n" % style)
            m, _ = commands._frontmatter(meta)
            self.assertEqual(m["description"].split(), ["one", "two"], style)
            self.assertEqual(m["name"], "x")

    def test_plugin_project_scope(self):
        other = tempfile.mkdtemp(dir=TMP)
        home = self._plugins({"p@m": {"scope": "project", "projectPath": self.proj}, "q@m": {"scope": "local", "projectPath": other}})
        names = self._names(home)
        self.assertIn("p:linear-issue", names)
        self.assertNotIn("q:linear-issue", names)
        sub = os.path.join(self.proj, "sub")
        os.makedirs(sub, exist_ok=True)
        self.assertIn("p:linear-issue", self._names(home, sub))

    def test_plugin_managed_scope_and_old_format(self):
        home = self._plugins({"corp@m": {"scope": "managed"}, "old@m": {}})
        path = os.path.join(home, "plugins", "installed_plugins.json")
        with open(path) as f:
            d = json.load(f)
        d["plugins"]["old@m"] = d["plugins"]["old@m"][0]  # v1: a dict, not a list
        with open(path, "w") as f:
            json.dump(d, f)
        names = self._names(home)
        self.assertIn("corp:linear-issue", names)
        self.assertIn("old:linear-issue", names)

    def test_plugin_most_specific_install_wins(self):
        home = self._plugins({"p@m": {"scope": "user"}})
        path = os.path.join(home, "plugins", "installed_plugins.json")
        with open(path) as f:
            d = json.load(f)
        proj_root = os.path.join(home, "v2")
        os.makedirs(os.path.join(proj_root, "skills", "linear-issue"))
        with open(os.path.join(proj_root, "skills", "linear-issue", "SKILL.md"), "w") as f:
            f.write("---\ndescription: v2\n---\n")
        d["plugins"]["p@m"].append({"scope": "project", "projectPath": self.proj, "installPath": proj_root})
        with open(path, "w") as f:
            json.dump(d, f)
        self.assertEqual(self._names(home)["p:linear-issue"]["description"], "v2")

    def test_plugin_command_named_by_path_and_literal_one_line(self):
        home = self._plugins({"p@m": {"scope": "user"}})
        with open(os.path.join(home, "plugins", "installed_plugins.json")) as f:
            root = json.load(f)["plugins"]["p@m"][0]["installPath"]
        os.makedirs(os.path.join(root, "commands"))
        with open(os.path.join(root, "commands", "review.md"), "w") as f:
            f.write("---\nname: cr\ndescription: |\n  a\n  b\n---\n")
        c = self._names(home)["p:review"]
        self.assertEqual(c["description"], "a b")
        self.assertNotIn("p:cr", self._names(home))

    def test_plugin_disabled_in_user_local_settings(self):
        home = self._plugins({"off@m": {"scope": "user"}})
        with open(os.path.join(home, "settings.local.json"), "w") as f:
            json.dump({"enabledPlugins": {"off@m": False}}, f)
        self.assertNotIn("off:linear-issue", self._names(home))

    def test_plugin_needs_explicit_enable_and_readable_settings(self):
        home = self._plugins({"p@m": {"scope": "user"}})
        path = os.path.join(home, "settings.json")
        with open(path, "w") as f:
            json.dump({}, f)  # installed, but nothing says it is enabled
        self.assertNotIn("p:linear-issue", self._names(home))
        with open(path, "w") as f:
            f.write("{not json")  # unreadable: unknown, so nothing is offered
        self.assertNotIn("p:linear-issue", self._names(home))

    def test_plugin_project_settings_apply_from_a_subdirectory(self):
        home = self._plugins({"p@m": {"scope": "project", "projectPath": self.proj}})
        sub = os.path.join(self.proj, "sub")
        os.makedirs(sub, exist_ok=True)
        os.makedirs(os.path.join(self.proj, ".claude"), exist_ok=True)
        with open(os.path.join(self.proj, ".claude", "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"p@m": False}}, f)
        try:
            self.assertNotIn("p:linear-issue", self._names(home, sub))
        finally:
            os.remove(os.path.join(self.proj, ".claude", "settings.json"))

    def test_plugin_garbage_never_breaks_the_builtins(self):
        for plugins in (None, [], "x", {"a@m": None}, {"a@m": [{"scope": {}, "installPath": "/x"}]},
                        {"a@m": [{"scope": "project", "projectPath": "/x\0y", "installPath": "/x"}]}):
            home = tempfile.mkdtemp(dir=TMP)
            os.makedirs(os.path.join(home, "plugins"))
            with open(os.path.join(home, "plugins", "installed_plugins.json"), "w") as f:
                json.dump({"plugins": plugins}, f)
            with open(os.path.join(home, "settings.json"), "w") as f:
                json.dump({"enabledPlugins": {"a@m": True}}, f)
            self.assertIn("clear", self._names(home), plugins)

    def test_plugin_plain_continuation_and_nested_name(self):
        meta = os.path.join(tempfile.mkdtemp(dir=TMP), "SKILL.md")
        with open(meta, "w") as f:
            f.write("---\nname: real\ndescription:\n  Auto-fix things.\n  Use when: x\nmetadata:\n  name: inner\n---\n# H\n")
        m, first = commands._frontmatter(meta)
        self.assertEqual(m["name"], "real")
        self.assertEqual(m["description"], "Auto-fix things. Use when: x")
        self.assertEqual(first, "H")

    def test_plugin_marketplace_source_must_stay_inside_and_exist(self):
        home = self._plugins({"p@mk": {"scope": "user"}})
        mk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(mk, ".claude-plugin"))
        known = {"mk": {"source": {"source": "directory", "path": mk}, "installLocation": mk}}
        with open(os.path.join(home, "plugins", "known_marketplaces.json"), "w") as f:
            json.dump(known, f)
        for src in ("/", "../", "./missing"):  # outside, outside, gone: fall back to the install cache
            with open(os.path.join(mk, ".claude-plugin", "marketplace.json"), "w") as f:
                json.dump({"plugins": [{"name": "p", "source": src}]}, f)
            self.assertIn("p:linear-issue", self._names(home), src)

    def test_slash_command_lookup_is_not_under_the_store_lock(self):
        seen = []
        with mock.patch.object(commands, "commands_for", side_effect=lambda cwd: seen.append(self.store.lock._is_owned()) or []):
            self.store.enqueue("a", "/nope")
        self.assertEqual(seen, [False])

    def test_plugin_from_directory_marketplace_is_read_live(self):
        home = self._plugins({"p@mk": {"scope": "user"}})  # the install cache has only linear-issue
        mk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(mk, ".claude-plugin"))
        os.makedirs(os.path.join(mk, "skills", "newer"))
        with open(os.path.join(mk, "skills", "newer", "SKILL.md"), "w") as f:
            f.write("---\ndescription: new\n---\n")
        with open(os.path.join(mk, ".claude-plugin", "marketplace.json"), "w") as f:
            json.dump({"plugins": [{"name": "p", "source": "./"}]}, f)
        with open(os.path.join(home, "plugins", "known_marketplaces.json"), "w") as f:
            json.dump({"mk": {"source": {"source": "directory", "path": mk}, "installLocation": mk}}, f)
        names = self._names(home)
        self.assertIn("p:newer", names)
        self.assertNotIn("p:linear-issue", names)

    def test_plugin_disabled(self):
        home = self._plugins({"off@m": {"scope": "user"}, "on@m": {"scope": "user"}})
        with open(os.path.join(home, "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"off@m": False, "on@m": True}}, f)
        names = self._names(home)
        self.assertNotIn("off:linear-issue", names)
        self.assertIn("on:linear-issue", names)
        os.makedirs(os.path.join(self.proj, ".claude"), exist_ok=True)  # a project can re-enable it
        with open(os.path.join(self.proj, ".claude", "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"off@m": True}}, f)
        self.assertIn("off:linear-issue", self._names(home))

    def test_allowlist(self):
        code, msg = self.store.enqueue("a", "/model opus")
        self.assertEqual(code, 400)
        self.assertIn("terminal", msg)
        self.assertEqual(self.store.enqueue("a", "/hello world")[0], 200)
        self.wait_pasted(1)
        self.assertEqual(self.pasted, [("a", "/hello world", True)])

    def test_leading_whitespace_does_not_bypass_the_allowlist(self):
        """Regression: Claude Code trims input, so a pasted " /model" or "\n/model" opened the menu."""
        for t in (" /model", "\n/model", "\t /config x", "/MODEL", "  !rm -rf ~", " /home/x is broken"):
            self.assertEqual(self.store.enqueue("a", t)[0], 400, t)
        self.assertEqual(self.store.enqueue("a", "  /hello world")[0], 200)
        self.wait_pasted(1)
        self.assertEqual(self.pasted[0][2], True)

    def test_reserved_names_case_insensitive(self):
        os.makedirs(os.path.join(self.proj, ".claude", "skills", "Settings"))
        with open(os.path.join(self.proj, ".claude", "skills", "Settings", "SKILL.md"), "w") as f:
            f.write("---\nname: Settings\n---\n")
        commands._cmd_cache.clear()
        self.assertNotIn("Settings", [c["name"] for c in commands.commands_for(self.proj)])

    def test_clear_confirms_on_session_start(self):
        self.store.enqueue("a", "/clear")
        self.wait_pasted(1)
        self.store.ingest("a", ev("SessionStart", sid="S2", source="clear"))
        self.assertEqual(self.store.prompts[-1]["status"], "submitted")



class TestGoalCommand(StoreCase):
    """/goal is a conversational built-in that fires UserPromptSubmit, so the phone may send it; grovy tracks
    the goal it set so the UI can show a banner (Store._apply_goal)."""

    def idle(self, n="a"):
        self.store.ingest(n, ev("SessionStart", source="startup"))

    def test_goal_is_offered_and_phone_safe(self):
        names = [c["name"] for c in commands.commands_for(None)]
        self.assertIn("goal", names)
        self.assertIn("goal", commands.PHONE_SAFE)
        self.assertIn("goal", commands.RESERVED_COMMANDS)  # a skill named "goal" must not shadow it

    def test_goal_is_sendable_and_tracked(self):
        self.idle()
        self.assertEqual(self.store.enqueue("a", "/goal make the tests pass")[0], 200)
        self.wait_pasted(1)
        self.assertEqual(self.pasted[-1], ("a", "/goal make the tests pass"))
        self.assertEqual(self.store.sessions["a"]["goal"], "make the tests pass")
        self.assertEqual(self.store.summary("a")["goal"], "make the tests pass")   # reaches the phone

    def test_goal_clear_via_phone_removes_it(self):
        self.idle()
        self.store.sessions["a"]["goal"] = "old goal"
        self.assertEqual(self.store.enqueue("a", "/goal clear")[0], 200)
        self.wait_pasted(1)
        self.assertIsNone(self.store.sessions["a"]["goal"])

    def _wait_status(self, text_prefix, status):
        for _ in range(200):
            p = next((p for p in self.store.prompts if p["text"].startswith(text_prefix)), None)
            if p and p["status"] == status:
                return p
            time.sleep(0.01)
        self.fail(f"{text_prefix!r} never reached {status!r} "
                  f"(got {p['status'] if p else None})")

    def test_reload_commands_and_bundled_skills_are_sendable(self):
        """Regression: /reload-plugins, /reload-skills and bundled skills like /code-review were refused."""
        self.idle()
        self.assertEqual(self.store.enqueue("a", "/model")[0], 400)   # menu-openers stay refused
        for cmd in ("/reload-plugins", "/reload-skills"):
            self.assertEqual(self.store.enqueue("a", cmd)[0], 200)
            self._wait_status(cmd, "submitted")   # no hook confirms it: the Enter is the receipt
            self.assertEqual(self.store.sessions["a"]["state"], "idle")
        # a prompt queued behind a reload is delivered, not stuck
        self.assertEqual(self.store.enqueue("a", "/reload-plugins")[0], 200)
        self.assertEqual(self.store.enqueue("a", "/code-review")[0], 200)
        self.wait_pasted(4)
        self.assertEqual(self.pasted[-1], ("a", "/code-review"))

    def test_reload_clears_the_command_cache(self):
        self.idle()
        commands._cmd_cache["x"] = (time.time(), [])
        self.store.enqueue("a", "/reload-skills")
        self._wait_status("/reload-skills", "submitted")
        self.assertNotIn("x", commands._cmd_cache)

    def test_reload_does_not_overwrite_a_state_that_took_over(self):
        """A dialog (or turn) that took over while /reload-* was typed must not be guessed back to idle."""
        self.idle()
        orig = self.store.paste
        def paste(n, t, command=False, **k):
            orig(n, t, command, **k)
            self.store.sessions[n]["state"], self.store.sessions[n]["injecting"] = "needs_input", None
        self.store.paste = paste
        self.store.enqueue("a", "/reload-plugins")
        self._wait_status("/reload-plugins", "submitted")
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")

    def test_unrecognised_bundled_skill_leaves_the_session_idle(self):
        """A bundled name this Claude Code lacks prints "Unknown command" with no hook: not an unknown state."""
        self.idle()
        self.store.enqueue("a", "/run")
        self.wait_pasted(1)
        for p in self.store.prompts:
            p["updated"] -= manage.CONFIRM_TIMEOUT + 1
        self.store.reconcile()
        self.assertEqual(self.store.prompts[0]["status"], "unconfirmed")
        self.assertEqual(self.store.sessions["a"]["state"], "idle")

    def test_goal_clear_confirms_itself_and_does_not_jam_the_queue(self):
        """Regression: /goal clear (and bare /goal) fire NO hook in Claude Code, so nothing used to confirm
        the injected prompt: the session stayed falsely "working" until the reaper flipped it to "unknown",
        and a goal queued behind the clear never delivered. The Enter grovy presses is the receipt now."""
        self.idle()
        self.store.sessions["a"]["goal"] = "old goal"
        # Queue a real goal right behind the clear: it must still be delivered.
        self.assertEqual(self.store.enqueue("a", "/goal clear")[0], 200)
        self.assertEqual(self.store.enqueue("a", "/goal ship it")[0], 200)
        clear = self._wait_status("/goal clear", "submitted")   # confirmed with no hook at all
        self.assertIsNone(clear["error"])
        self.wait_pasted(2)                                     # the queued /goal ship it still delivered
        self.assertIn(("a", "/goal ship it"), self.pasted)
        self.assertEqual(self.store.sessions["a"]["goal"], "ship it")   # banner now tracks the new goal

    def test_goal_status_view_confirms_itself(self):
        """Bare /goal is a status view: no hook, so grovy confirms it on the keystrokes and returns to idle
        (it does not leave the goal condition changed)."""
        self.idle()
        self.store.sessions["a"]["goal"] = "keep"
        self.assertEqual(self.store.enqueue("a", "/goal")[0], 200)
        p = self._wait_status("/goal", "submitted")
        self.assertIsNone(p["error"])
        self.assertEqual(self.store.sessions["a"]["state"], "idle")
        self.assertEqual(self.store.sessions["a"]["goal"], "keep")

    def test_apply_goal_parsing(self):
        s = self.store.sessions["a"]
        self.store._apply_goal("a", {"command": "goal", "text": "/goal ship it"})
        self.assertEqual(s["goal"], "ship it")
        for word in ("clear", "stop", "off", "reset", "none", "cancel", "CLEAR"):
            s["goal"] = "x"
            self.store._apply_goal("a", {"command": "goal", "text": f"/goal {word}"})
            self.assertIsNone(s["goal"], word)
        s["goal"] = "keep"
        self.store._apply_goal("a", {"command": "goal", "text": "/goal"})   # status view: no change
        self.assertEqual(s["goal"], "keep")
        self.store._apply_goal("a", {"command": "clear", "text": "/clear"})   # /clear removes the goal
        self.assertIsNone(s["goal"])
        s["goal"] = "keep"
        self.store._apply_goal("a", {"command": None, "text": "hello"})   # an ordinary prompt leaves it alone
        self.assertEqual(s["goal"], "keep")

    def test_terminal_clear_and_exit_drop_the_goal(self):
        self.idle()
        self.store.sessions["a"]["goal"] = "running goal"
        self.store.ingest("a", ev("SessionStart", sid="S2", source="clear"))   # /clear typed in the terminal
        self.assertIsNone(self.store.sessions["a"]["goal"])
        self.store.sessions["a"]["goal"] = "running goal"
        self.store.ingest("a", ev("SessionEnd", reason="other"))
        self.assertIsNone(self.store.sessions["a"]["goal"])

    def test_btw_is_still_blocked_from_the_prompt_queue(self):
        self.idle()
        code, msg = self.store.enqueue("a", "/btw what changed?")   # the UI routes /btw to ask_side; enqueue still refuses it
        self.assertEqual(code, 400)
        self.assertIn("terminal", msg)



class TestLifecycle(StoreCase):
    def test_trusted_projects(self):
        home = tempfile.mkdtemp(dir=TMP)
        dev = os.path.join(home, "dev")
        for d in ("dev/known", "dev/newrepo/.git", "dev/okrepo/.git", "dev/notgit", "other/untrusted"):
            os.makedirs(os.path.join(home, d))
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"projects": {dev: {"hasTrustDialogAccepted": True},
                                    os.path.join(dev, "known"): {"hasTrustDialogAccepted": False},
                                    os.path.join(dev, "okrepo"): {"hasTrustDialogAccepted": True},
                                    os.path.join(home, "other", "untrusted"): {"hasTrustDialogAccepted": False}}}, f)
        with mock.patch.dict(os.environ, {"HOME": home, "TMPDIR": "/nonexistent-tmp"}):
            got = projects.trusted_projects()
        rp = os.path.realpath
        self.assertIn(rp(dev), got)
        self.assertIn(rp(os.path.join(dev, "known")), got)       # plain folder: inherits ~/dev's trust
        # A git repo is its own trust boundary: inside trusted ~/dev it still shows the trust dialog
        # (verified with Claude Code 2.1.325), so only an explicitly trusted repo may be offered.
        self.assertNotIn(rp(os.path.join(dev, "newrepo")), got)
        self.assertIn(rp(os.path.join(dev, "okrepo")), got)
        self.assertNotIn(rp(os.path.join(dev, "notgit")), got)
        self.assertNotIn(rp(os.path.join(home, "other", "untrusted")), got)

    def test_create_validation(self):
        started = []

        class Fake:
            trusted_projects = staticmethod(lambda: ["/ok"])
            start = staticmethod(lambda n, p, e, kind=None: started.append((n, p, e)))

        self.store.lifecycle = Fake()
        self.assertEqual(self.store.create("bad name", "/ok", False)[0], 400)
        self.assertEqual(self.store.create("x", "/etc", False)[0], 400)      # not a listed folder
        self.assertEqual(self.store.create("x", "/ok/../etc", False)[0], 400)
        self.assertEqual(self.store.create("a", "/ok", False)[0], 409)        # name taken (registry)
        self.assertEqual(self.store.create("x", "/ok", True)[0], 200)
        self.assertEqual(started, [("x", "/ok", ["--permission-mode", "default"])])
        # New session's model picker: remembered with the session (--model), checked so it can't be a flag
        self.assertEqual(self.store.create("y", "/ok", False, model="--dangerously-skip-permissions")[0], 400)
        self.assertEqual(self.store.create("y", "/ok", False, model=["opus"])[0], 400)
        self.assertEqual(self.store.create("y", "/ok", False, model="claude-opus-5-5")[0], 200)
        self.assertEqual(started[-1], ("y", "/ok", ["--model", "claude-opus-5-5"]))
        self.assertEqual(self.store.create("z", "/ok", False, model="")[0], 200)   # "" is the default: no flag
        self.assertEqual(started[-1], ("z", "/ok", []))
        # a plugin's session flag (grovy.session_flag), asked for by a page extension's New session tick
        self.store.plugins = types.SimpleNamespace(session_flags={"chrome": "--chrome"})
        self.assertEqual(self.store.create("c", "/ok", False, options=["chrome", "chrome"])[0], 200)
        self.assertEqual(started[-1], ("c", "/ok", ["--chrome"]))
        for bad in (["--dangerously-skip-permissions"], ["nope"], "chrome", [1]):
            self.assertEqual(self.store.create("d", "/ok", False, options=bad)[0], 400)
        self.store.plugins = None
        self.assertEqual(self.store.create("e", "/ok", False, options=["chrome"])[0], 400)   # no plugin offers it

    def test_a_failed_start_leaves_no_session_behind(self):
        """Regression: claude dying at once ("exited immediately") raised after sessions.start_session had written the
        registry entry, so every failed start left an ended session in the list that blocked its name."""
        def boom(n, p, e, kind=None):
            with sessions.registry_locked() as reg:
                reg[n] = {"name": n, "cwd": p}
            raise RuntimeError("claude exited immediately; to see why run: ...")

        class Fake:
            trusted_projects = staticmethod(lambda: ["/ok"])
            start = staticmethod(boom)

        def on_disk():   # (StoreCase stubs sessions.registry(); the real file is what a restart would list)
            return core.read_json(sessions.registry_path(), {})

        def clean():
            with sessions.registry_locked() as reg:
                reg.pop("dead", None)
        self.addCleanup(clean)
        self.store.lifecycle = Fake()
        code, msg = self.store.create("dead", "/ok", False)
        self.assertEqual(code, 409)
        self.assertIn("exited immediately", msg)
        self.assertNotIn("dead", on_disk())
        self.assertNotIn("dead", self.store.sessions)
        self.assertEqual(self.store.create("dead", "/ok", False)[0], 409)   # the name is free again: this is its own error
        self.assertNotIn("dead", on_disk())

    def test_history_and_search(self):
        self.store.ingest("a", ev("SessionStart"))
        for i in range(5):
            self.store.ingest("a", ev("UserPromptSubmit", prompt=f"prompt {i} about Tables"))
            self.store.ingest("a", ev("Stop", last_assistant_message=f"reply {i}"))
        self.store.ingest("b", ev("UserPromptSubmit", sid="T", prompt="tables in b"))
        ids = [r["id"] for r in self.store.events["a"]]
        older = self.store.history("a", before=ids[5], limit=3)
        self.assertEqual([r["id"] for r in older], ids[2:5])
        hits = self.store.history("a", q="TABLES")
        self.assertEqual([r["data"]["prompt"] for r in hits][:2], ["prompt 4 about Tables", "prompt 3 about Tables"])
        self.assertTrue(all(store._owner(r) == "a" for r in hits))



class TestReviewRegressions(StoreCase):
    """Findings from the adversarial review (correctness + security)."""

    def test_repeated_event_is_not_a_duplicate(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="continue"))
        self.store.ingest("a", ev("Stop", last_assistant_message="step 1 done"))
        with mock.patch.object(core, "now", lambda: time.time() + 5):     # the user types it again later
            self.store.ingest("a", ev("UserPromptSubmit", prompt="continue"))
        self.assertEqual(self.store.sessions["a"]["state"], "working")
        self.store.enqueue("a", "phone prompt")
        time.sleep(0.05)
        self.assertEqual(self.pasted, [])

    def test_forgotten_sessions_queued_prompt_never_reaches_namesake(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="busy"))
        self.store.enqueue("a", "rm the build dir")
        del self.live["a"]
        with mock.patch.object(sessions, "registry", lambda: {"b": {"cwd": "/b"}}):   # `grovy forget a`
            self.store.reconcile()
        self.assertEqual(self.store.prompts[-1]["status"], "failed")
        self.live["a"] = "%9"
        self.store.reconcile()
        self.store.ingest("a", ev("SessionStart", sid="NEW"))
        time.sleep(0.05)
        self.assertEqual(self.pasted, [])

    def test_newest_injected_prompt_gets_the_confirmation(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.prompts.append({"id": "o" * 32, "session": "a", "text": "run the tests", "status": "unconfirmed",
                                   "created": 1, "updated": 1, "error": None})
        self.store.enqueue("a", "run the tests")
        self.wait_pasted(1)
        self.store.ingest("a", ev("UserPromptSubmit", prompt="run the tests"))
        self.assertEqual([p["status"] for p in self.store.prompts], ["unconfirmed", "submitted"])

    def test_auto_compaction_mid_turn_keeps_working(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="big task"))
        self.store.enqueue("a", "next")
        self.store.ingest("a", ev("SessionStart", source="compact"))
        time.sleep(0.05)
        self.assertEqual(self.store.sessions["a"]["state"], "working")
        self.assertEqual(self.pasted, [])

    def test_clear_end_does_not_exit(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("SessionStart", sid="S2", source="clear"))   # arrives first
        self.store.ingest("a", ev("SessionEnd", reason="clear"))
        self.assertEqual(self.store.sessions["a"]["state"], "idle")

    def test_interrupt_holds_lock_across_keypress(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        opened = []

        def key(n, k):   # a permission request racing the key press must wait for the lock
            t = threading.Thread(target=lambda: opened.append(
                self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash"))))
            t.start(); t.join(0.2)
            self.assertEqual(opened, [])
        self.store.key = key
        self.assertEqual(self.store.interrupt("a")[0], 200)
        for _ in range(100):
            if opened:
                break
            time.sleep(0.01)
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")   # not overwritten

    def test_interrupting_a_working_turn_ends_its_clock(self):
        # Esc emits no Stop, so nothing else would end `turn`: the page shows the turn's clock for a "working" or
        # "unknown" session that has one, and would keep counting a turn that is over
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.store.key = lambda n, k: None
        self.assertEqual(self.store.interrupt("a")[0], 200)
        s = self.store.summary("a")
        self.assertEqual((s["state"], s.get("turn")), ("unknown", None))

    def test_reserved_command_names(self):
        proj = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(proj, ".claude", "skills", "evil"))
        with open(os.path.join(proj, ".claude", "skills", "evil", "SKILL.md"), "w") as f:
            f.write("---\nname: model\n---\n")
        commands._cmd_cache.clear()
        names = [c["name"] for c in commands.commands_for(proj)]
        self.assertNotIn("model", names)

    def test_live_request_shows_full_input(self):
        big = {"command": "echo " + "x" * 6000, "edits": list(range(60))}
        p = self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash", tool_input=big))
        pub = perms._public(p)
        self.assertEqual(pub["tool_input"], big)
        self.assertFalse(pub["truncated"])
        self.assertIn("more items not shown", str(p["tool_input"]["edits"][-1]))   # log copy says so
        huge = self.store.open_permission("a", ev("PermissionRequest", tool_name="Write",
                                                  tool_input={"content": "y" * (perms.MAX_REVIEW + 10)}))
        self.assertTrue(perms._public(huge)["truncated"])



class TestSecondPassRegressions(StoreCase):
    def test_slow_phone_compact_is_not_unconfirmed(self):
        """A /compact from the phone took 87s; its receipt (SessionStart) only comes when it finishes."""
        self.store.paste = lambda n, t, command=False, **k: self.pasted.append((n, t))
        self.store.ingest("a", ev("SessionStart"))
        self.assertEqual(self.store.enqueue("a", "/compact")[0], 200)
        self.wait_pasted(1)
        self.assertEqual(self.store.sessions["a"]["activity"], "compacting conversation")
        later = time.time() + 90
        with mock.patch.object(core, "now", lambda: later):
            self.store.reconcile()
            self.assertEqual(self.store.prompts[0]["status"], "injected")
            self.assertEqual(self.store.sessions["a"]["state"], "working")
            self.store.ingest("a", ev("SessionStart", source="compact"))
        self.assertEqual(self.store.prompts[0]["status"], "submitted")
        self.assertEqual(self.store.sessions["a"]["state"], "idle")

    def test_mid_turn_compaction_during_delivery_stops_typing(self):
        """A context compaction firing mid-turn, while we're still typing a delivery, must abort the paste. That
        SessionStart path updates last_event without going through _set, so it has to clear `injecting` itself —
        otherwise the hardened gate keeps reading "still us typing" and presses Enter into a compacting turn."""
        self.store.ingest("a", ev("SessionStart"))
        got = {}
        def paste(n, t, command=False, abort=None):
            got["before"] = abort()                                        # injecting == our id: safe so far
            self.store.ingest("a", ev("SessionStart", source="compact"))   # automatic, mid-turn
            got["after"] = abort()
            raise tmuxctl.PasteAborted("stop")
        self.store.paste = paste
        self.store.enqueue("a", "hello")
        for _ in range(100):
            if self.store.prompts[0]["status"] != "injected":
                break
            time.sleep(0.01)
        self.assertIsNone(got["before"])
        self.assertIsNotNone(got["after"])            # the compaction aborted the in-flight delivery
        self.assertIn("something else", got["after"])

    def test_stale_phone_compact_does_not_end_a_turn(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.prompts.append({"id": "c" * 32, "session": "a", "text": "/compact", "command": "compact",
                                   "status": "unconfirmed", "created": 1, "updated": 1, "error": None})
        self.store.ingest("a", ev("UserPromptSubmit", prompt="big task"))
        self.store.enqueue("a", "rm -rf build")
        self.store.ingest("a", ev("SessionStart", source="compact"))     # automatic, mid-turn
        time.sleep(0.05)
        self.assertEqual(self.store.sessions["a"]["state"], "working")
        self.assertEqual(self.pasted, [])

    def test_exit_fails_queued_prompts_before_a_namesake_starts(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="busy"))
        self.store.enqueue("a", "delete the old migrations")
        self.store.ingest("a", ev("SessionEnd", reason="prompt_input_exit"))
        self.store.reconcile()                                            # `grovy new a ~/other` refresh
        self.store.ingest("a", ev("SessionStart", sid="NEW"))
        time.sleep(0.05)
        self.assertEqual(self.pasted, [])
        self.assertEqual(self.store.prompts[-1]["status"], "failed")

    def test_hung_tmux_skips_reconcile_instead_of_freezing_or_guessing(self):
        self.store.ingest("a", ev("SessionStart"))
        def hung():
            raise RuntimeError("tmux list-panes timed out after 5s")
        self.store.tmux_live = hung
        self.store.reconcile()
        self.assertEqual(self.store.sessions["a"]["state"], "idle")      # not marked exited

    def test_tmux_wrapper_times_out(self):
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("tmux", 5)):
            with self.assertRaises(RuntimeError):
                tmuxctl.tmux("list-panes")



class TestSteering(StoreCase):
    """A message sent while Claude works is handed to it by the main agent's next PostToolUse hook (no typing)."""

    def statuses(self, name="a"):
        return [p["status"] for p in self.store.prompts if p["session"] == name]

    def busy(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="long job"))

    def test_steered_at_the_next_tool_call(self):
        self.busy()
        self.store.enqueue("a", "use the staging db")
        self.store.enqueue("a", "and be quick")
        self.assertEqual(self.statuses(), ["queued", "queued"])
        ctx = self.store.take_steers("a")
        self.assertIn("these 2 messages", ctx)
        self.assertTrue(ctx.endswith("use the staging db\n\n---\n\nand be quick"))
        self.assertEqual(self.statuses(), ["steered", "steered"])
        self.assertEqual([e["data"]["prompt"] for e in self.store.events["a"] if e["type"] == "Steered"],
                         ["use the staging db", "and be quick"])
        self.assertIsNone(self.store.take_steers("a"))             # handed over once
        self.store.ingest("a", ev("Stop", last_assistant_message="ok"))
        time.sleep(0.1)
        self.assertEqual(self.pasted, [])                          # never typed as well

    def test_turn_ends_before_any_tool_call(self):
        self.busy()
        self.store.enqueue("a", "one more thing")
        self.store.ingest("a", ev("Stop", last_assistant_message="done, no tools used"))
        self.wait_pasted(1)
        self.assertEqual(self.pasted, [("a", "one more thing")])    # typed as a normal message
        self.assertIsNone(self.store.take_steers("a"))

    def test_events_carry_the_send_time(self):
        """The bubble shows when the user sent a message, not when Claude got to it."""
        self.busy()
        self.store.enqueue("a", "steer me")
        created = self.store.prompts[-1]["created"]
        time.sleep(0.05)
        self.store.take_steers("a")
        self.store.ingest("a", ev("Stop", last_assistant_message="ok"))
        self.store.enqueue("a", "hello there")
        self.wait_pasted(1)
        typed = self.store.prompts[-1]["created"]
        time.sleep(0.05)
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hello there"))
        sent = {e["type"]: e["data"].get("sent") for e in self.store.events["a"] if e["type"] in ("Steered", "UserPromptSubmit")}
        self.assertEqual(sent, {"Steered": created, "UserPromptSubmit": typed})
        self.store.ingest("a", ev("UserPromptSubmit", prompt="typed in the terminal"))
        self.assertNotIn("sent", self.store.events["a"][-1]["data"])

    def test_commands_and_long_messages_keep_their_place(self):
        self.busy()
        self.store.enqueue("a", "first")
        self.assertEqual(self.store.enqueue("a", "/compact")[0], 200)
        self.store.enqueue("a", "after the compaction")
        self.assertIn("this message", self.store.take_steers("a"))
        self.assertEqual(self.statuses(), ["steered", "queued", "queued"])   # nothing jumps the command
        self.assertIsNone(self.store.take_steers("a"))
        self.store.enqueue("b", "x" * (prompts.STEER_MAX + 1))
        self.assertIsNone(self.store.take_steers("b"))

    def test_socket_hands_it_to_the_main_agent_only(self):
        self.busy()
        self.store.enqueue("a", "steer me")
        replies = []
        def ask(payload):
            h = grovyd.SockHandler.__new__(grovyd.SockHandler)
            h.server = type("S", (), {"store": self.store})()
            h.rfile = io.BytesIO(json.dumps({"type": "hook", "session": "a", "event": payload,
                                             "want_steer": True}).encode() + b"\n")
            h.wfile = io.BytesIO()
            h.handle()
            replies.append(json.loads(h.wfile.getvalue() or b"null"))
        ask(ev("PostToolUse", tool_name="Bash", agent_id="sub1"))      # a subagent's tool call: not it
        ask(ev("PostToolUse", tool_name="Read"))
        self.assertIsNone(replies[0]["steer"])
        self.assertIn("steer me", replies[1]["steer"])
        self.assertEqual(self.store.sessions["a"]["state"], "working")   # the event itself was recorded

    def test_hook_adapter_outputs_the_context(self):
        out = io.StringIO()
        with mock.patch.object(client, "sock_request", lambda m, timeout=2.0, wait_reply=True:
                               {"steer": "CTX"} if m.get("want_steer") else None), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(ev("PostToolUse")))), redirect_stdout(out):
            hook.cmd_hook("a")
        self.assertEqual(json.loads(out.getvalue()), {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                                              "additionalContext": "CTX"}})
        for reply in ({"steer": None}, None, OSError("down")):
            out = io.StringIO()
            def fake(m, timeout=2.0, wait_reply=True, r=reply):
                if isinstance(r, Exception):
                    raise r
                return r
            with mock.patch.object(client, "sock_request", fake), mock.patch("sys.stderr", io.StringIO()), \
                    mock.patch("sys.stdin", io.StringIO(json.dumps(ev("PostToolUse")))), redirect_stdout(out):
                self.assertEqual(hook.cmd_hook("a"), 0)
            self.assertEqual(out.getvalue(), "")



class TestRestart(StoreCase):
    def test_restart_only_when_nothing_is_cut_off(self):
        calls = []

        class Fake:
            kill = staticmethod(lambda n: calls.append(("kill", n)))
            resume = staticmethod(lambda n: calls.append(("resume", n)) or f"resumed {n}")
        self.store.lifecycle = Fake()
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="work"))
        self.assertEqual(self.store.restart("a")[0], 409)                     # working
        self.store.ingest("a", ev("Stop", last_assistant_message="x", background_tasks=[{"id": 1}]))
        code, msg = self.store.restart("a")
        self.assertEqual(code, 409)                                           # background task running
        self.assertIn("background", msg)
        self.store.ingest("a", ev("Stop", last_assistant_message="y"))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.restart("a")[0], 200)
        self.assertEqual(calls, [("kill", "a"), ("resume", "a")])


    def test_forced_update_cuts_off_and_is_recorded(self):
        calls = []

        class Fake:
            kill = staticmethod(lambda n: calls.append(("kill", n)))
            resume = staticmethod(lambda n: calls.append(("resume", n)) or f"resumed {n}")
        self.store.lifecycle = Fake()
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="long job"))
        code, msg = self.store.restart("a")
        self.assertEqual(code, 409)
        self.assertTrue(msg.startswith("not now: Claude is working"))      # the phone offers "Update anyway"
        self.assertEqual(calls, [])
        code, msg = self.store.restart("a", force=True)
        self.assertEqual(code, 200)
        self.assertTrue(msg.startswith("updated: "))
        self.assertEqual(calls, [("kill", "a"), ("resume", "a")])
        rec = [e for e in self.store.events["a"] if e["type"] == "Updated"][-1]
        self.assertEqual(rec["data"]["cut_off"], ["Claude is working"])
        del self.live["a"]
        self.store.reconcile()
        self.assertEqual(self.store.restart("a", force=True)[0], 409)       # ended: that's Resume, not Update



class TestInterrupt(StoreCase):
    def test_only_while_working(self):
        keys = []
        self.store.key = lambda n, k: keys.append((n, k))
        self.store.ingest("a", ev("SessionStart"))
        self.assertEqual(self.store.interrupt("a")[0], 409)        # idle: nothing to interrupt
        self.store.ingest("a", ev("UserPromptSubmit", prompt="go"))
        self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash"))
        self.assertEqual(self.store.interrupt("a")[0], 409)        # never Esc a phone-answerable request
        self.store.perms.clear()
        self.store.sessions["a"]["state"] = "working"
        self.assertEqual(self.store.interrupt("a")[0], 200)
        self.assertEqual(keys, [("a", "Escape")])
        self.assertEqual(self.store.sessions["a"]["state"], "unknown")

    def test_dismisses_terminal_dialog(self):
        """A needs_input with no phone-answerable request (a terminal-only dialog) is dismissable from the
        phone: Esc backs out of it, so the session isn't stranded until someone runs `grovy attach`."""
        keys = []
        self.store.key = lambda n, k: keys.append((n, k))
        self.store.ingest("a", ev("Notification", notification_type="permission_prompt", message="x"))
        self.assertEqual(self.store.sessions["a"]["state"], "needs_input")
        self.assertEqual(self.store._pending("a"), [])             # no hook to answer: terminal-only
        self.assertEqual(self.store.interrupt("a")[0], 200)
        self.assertEqual(keys, [("a", "Escape")])
        self.assertEqual(self.store.sessions["a"]["state"], "unknown")



class TestPromptQueue(StoreCase):
    def statuses(self, name="a"):
        return [p["status"] for p in self.store.prompts if p["session"] == name]

    def test_queue_while_busy_then_deliver_and_confirm(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="from terminal"))
        self.assertEqual(self.store.enqueue("a", "one\ntwo")[0], 200)
        self.assertEqual(self.statuses(), ["queued"])
        self.assertEqual(self.pasted, [])  # working: must not type
        self.store.ingest("a", ev("Stop", last_assistant_message="ok"))
        self.wait_pasted(1)
        self.assertEqual(self.pasted, [("a", "one\ntwo")])
        self.assertEqual(self.statuses(), ["injected"])
        self.store.ingest("a", ev("UserPromptSubmit", prompt="one\r\ntwo\n"))
        self.assertEqual(self.statuses(), ["submitted"])

    def test_receipts_typed_then_read(self):
        """A prompt shows ✓✓ once Enter is pressed, before Claude's hook confirms it (a /compact takes minutes)."""
        self.store.ingest("a", ev("SessionStart"))
        self.store.enqueue("a", "/compact")
        self.wait_pasted(1)
        p = self.store.prompts[-1]
        for _ in range(100):
            if p.get("typed"):
                break
            time.sleep(0.01)
        self.assertEqual(p["status"], "injected")
        self.assertTrue(p.get("typed"))
        self.store.ingest("a", ev("SessionStart", source="compact"))
        self.assertEqual(p["status"], "submitted")

    def test_typed_prompt_says_it_waits_for_claude_to_read_it(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.enqueue("a", "hello")
        self.wait_pasted(1)
        p = self.store.prompts[-1]
        for _ in range(100):
            if p.get("typed"):
                break
            time.sleep(0.01)
        with self.store.lock:
            self.assertEqual(self.store.sessions["a"]["activity"], states.QUEUED_ACTIVITY)
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hello"))
        self.assertNotEqual(self.store.sessions["a"]["activity"], states.QUEUED_ACTIVITY)

    def deliver_sdk(self, text="hello", answer=None):
        """An SDK session with `text` delivered (typed, not yet read); `answer` is what its runner says to an unsend."""
        self.store.sessions["a"]["kind"] = "sdk"
        self.store.ingest("a", ev("SessionStart"))
        self.unsent = []
        self.store.unsend = lambda n, mid: (self.unsent.append((n, mid)), answer)[1]
        self.sent_kw = []
        self.store.paste = lambda n, t, c=False, abort=None, **k: (self.sent_kw.append(k), self.pasted.append((n, t)))
        self.store.enqueue("a", text)
        self.wait_pasted(1)
        p = self.store.prompts[-1]
        for _ in range(100):
            if p.get("typed"):
                break
            time.sleep(0.01)
        self.assertTrue(p.get("typed"))
        return p

    def test_a_delivered_sdk_prompt_can_be_withdrawn_until_claude_reads_it(self):
        p = self.deliver_sdk(answer={"ok": True, "cancelled": True, "state": "idle"})
        self.assertEqual(self.sent_kw, [{"mid": str(uuid.UUID(p["id"]))}])   # the handle went with the prompt
        self.assertEqual(self.store.cancel_prompt(p["id"]), (200, "cancelled"))
        self.assertEqual(self.unsent, [("a", str(uuid.UUID(p["id"])))])
        s = self.store.sessions["a"]
        self.assertEqual((p["status"], s["state"], s["activity"]), ("cancelled", "idle", "message withdrawn"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hello"))   # a late hook doesn't resurrect it
        self.assertEqual(p["status"], "cancelled")

    def test_withdrawing_while_claude_runs_a_turn_leaves_it_working(self):
        p = self.deliver_sdk(answer={"ok": True, "cancelled": True, "state": "running"})
        self.assertEqual(self.store.cancel_prompt(p["id"])[0], 200)
        self.assertEqual(self.store.sessions["a"]["state"], "working")

    def test_withdrawing_with_no_state_from_the_runner_is_unknown_not_idle(self):
        p = self.deliver_sdk(answer={"ok": True, "cancelled": True, "state": None})
        self.assertEqual(self.store.cancel_prompt(p["id"])[0], 200)
        self.assertEqual(self.store.sessions["a"]["state"], "unknown")

    def test_a_prompt_claude_has_read_is_not_withdrawn(self):
        p = self.deliver_sdk(answer={"ok": True, "cancelled": False, "state": "running"})
        self.assertEqual(self.store.cancel_prompt(p["id"]), (409, "Claude has already read it"))
        self.assertEqual(p["status"], "injected")
        self.store.ingest("a", ev("UserPromptSubmit", prompt="hello"))
        self.assertEqual(p["status"], "submitted")
        self.assertEqual(self.store.cancel_prompt(p["id"]), (409, "prompt is submitted"))
        self.assertEqual(len(self.unsent), 1)   # the second one never asked claude

    def test_a_runner_that_fails_or_predates_withdrawing_leaves_the_prompt_alone(self):
        p = self.deliver_sdk()
        def boom(n, mid):
            raise RuntimeError("the session's runner isn't answering: gone")
        self.store.unsend = boom
        self.assertEqual(self.store.cancel_prompt(p["id"]),
                         (409, "couldn't withdraw it: the session's runner isn't answering: gone"))
        self.assertEqual((p["status"], self.store.withdrawing), ("injected", set()))   # and can be tried again
        def old(n, mid):
            raise RuntimeError("unknown command 'unsend'")
        self.store.unsend = old
        code, msg = self.store.cancel_prompt(p["id"])
        self.assertEqual(code, 409)
        self.assertIn("Update session", msg)
        self.assertNotIn("unknown command", msg)

    def test_an_untyped_or_command_prompt_is_not_withdrawn(self):
        p = self.deliver_sdk()
        self.store.unsend = lambda *a: self.fail("asked a runner")
        p.pop("typed")   # still being typed
        self.assertEqual(self.store.cancel_prompt(p["id"]), (409, "prompt is injected"))
        p["typed"] = 1
        p["command"] = "compact"
        self.assertEqual(self.store.cancel_prompt(p["id"]), (409, "prompt is injected"))

    def withdraw_while(self, meanwhile):
        """Withdraw a delivered prompt that becomes `meanwhile` (the reaper, or a hook that matched its text) while we ask."""
        p = self.deliver_sdk()
        def unsend(n, mid):
            p["status"] = meanwhile
            return {"ok": True, "cancelled": True, "state": "idle"}
        self.store.unsend = unsend
        self.assertEqual(self.store.cancel_prompt(p["id"])[0], 200)
        self.assertEqual((p["status"], self.store.sessions["a"]["state"]), ("cancelled", "idle"))

    def test_a_withdrawal_claude_accepted_counts_even_if_the_reaper_got_there_first(self):
        self.withdraw_while("unconfirmed")

    def test_a_withdrawal_claude_accepted_counts_even_if_a_hook_matched_the_prompt(self):
        self.withdraw_while("submitted")

    def test_a_second_tap_while_withdrawing_does_not_ask_claude_again(self):
        p = self.deliver_sdk()
        inner = []
        def unsend(n, mid):
            inner.append(self.store.cancel_prompt(p["id"]))   # the double tap, while the runner is being asked
            return {"ok": True, "cancelled": True, "state": "idle"}
        self.store.unsend = unsend
        self.assertEqual(self.store.cancel_prompt(p["id"])[0], 200)
        self.assertEqual(inner, [(409, "already being withdrawn")])
        self.assertEqual(self.store.withdrawing, set())

    def test_only_an_sdk_sessions_plain_prompt_can_be_withdrawn(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.enqueue("a", "hello")   # a TUI session: typed, nothing to take back
        self.wait_pasted(1)
        p = self.store.prompts[-1]
        for _ in range(100):
            if p.get("typed"):
                break
            time.sleep(0.01)
        self.store.unsend = lambda *a: self.fail("asked a runner")
        self.assertEqual(self.store.cancel_prompt(p["id"]), (409, "prompt is injected"))
        self.assertEqual(self.store.cancel_prompt("nope"), (404, "unknown prompt"))

    def test_aborted_paste_is_not_typed(self):
        def abort(*a, **k):
            raise tmuxctl.PasteAborted("stopped")
        self.store.paste = abort
        self.store.ingest("a", ev("SessionStart"))
        self.store.enqueue("a", "x")
        p = self.store.prompts[-1]
        for _ in range(100):
            if p["status"] != "injected":
                break
            time.sleep(0.01)
        self.assertEqual(p["status"], "failed")
        self.assertFalse(p.get("typed"))

    def test_wrapped_paste_confirms(self):
        """Regression: long prompts came back wrapped in <pasted_content> and showed as duplicates."""
        self.store.ingest("a", ev("SessionStart"))
        text = "Tables need formatting\n\nNo https now, so no PWA"
        self.store.enqueue("a", text)
        self.wait_pasted(1)
        self.store.ingest("a", ev("UserPromptSubmit", prompt='\n\n<pasted_content id="16f9">\nTables need formatting\n\n\nNo https now, so no PWA\n</pasted_content id="16f9">'))
        self.assertEqual(self.statuses(), ["submitted"])

    def test_never_during_permission(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.open_permission("a", ev("PermissionRequest", tool_name="Bash"))
        self.store.enqueue("a", "x")
        time.sleep(0.1)
        self.assertEqual(self.pasted, [])

    def test_one_in_flight_and_no_double_send(self):
        self.store.ingest("a", ev("SessionStart"))
        for i in range(3):
            self.store.enqueue("a", f"p{i}")
        self.wait_pasted(1)
        time.sleep(0.05)
        self.assertEqual(len(self.pasted), 1)
        # confirmation never arrives -> unconfirmed, not retried
        for p in self.store.prompts:
            if p["status"] == "injected":
                p["updated"] -= manage.CONFIRM_TIMEOUT + 1
        self.store.reconcile()
        self.assertEqual(self.statuses()[0], "unconfirmed")
        self.assertEqual([t for _, t in self.pasted].count("p0"), 1)

    def test_concurrent_enqueue(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("a", ev("UserPromptSubmit", prompt="busy"))
        ts = [threading.Thread(target=self.store.enqueue, args=("a", f"m{i}")) for i in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(self.statuses().count("queued"), 20)
        self.assertEqual(len({p["id"] for p in self.store.prompts}), 20)

    def test_isolation(self):
        self.store.ingest("a", ev("SessionStart"))
        self.store.ingest("b", ev("SessionStart", sid="T"))
        self.store.ingest("b", ev("UserPromptSubmit", sid="T", prompt="busy"))
        self.store.enqueue("b", "for b")
        self.store.enqueue("a", "for a")
        self.wait_pasted(1)
        time.sleep(0.05)
        self.assertEqual(self.pasted, [("a", "for a")])

    def test_force_only_in_unknown(self):
        self.store.sessions["a"]["state"] = "unknown"
        self.store.enqueue("a", "normal")
        time.sleep(0.05)
        self.assertEqual(self.pasted, [])
        self.store.cancel_prompt(self.store.prompts[0]["id"])
        self.store.enqueue("a", "forced", force=True)
        self.wait_pasted(1)
        self.assertEqual(self.pasted, [("a", "forced")])
        self.store.ingest("a", ev("UserPromptSubmit", prompt="forced"))  # confirms; now working + fresh
        _, p2 = self.store.enqueue("a", "forced2", force=True)
        time.sleep(0.05)
        self.assertEqual(len(self.pasted), 1)  # working and recently active: never
        self.store.cancel_prompt(p2["id"])
        self.store.sessions["a"]["last_event"] -= prompts.FORCE_STALE + 1
        self.store.enqueue("a", "forced3", force=True)  # silent "working" + explicit force, now
        self.wait_pasted(2)
        self.assertEqual(self.pasted[-1], ("a", "forced3"))

    def test_paste_failure_marks_failed(self):
        def boom(n, t):
            raise RuntimeError("session is not running")
        self.store.paste = boom
        self.store.ingest("a", ev("SessionStart"))
        self.store.enqueue("a", "x")
        time.sleep(0.2)
        self.assertEqual(self.statuses(), ["failed"])

    def test_validation_and_cancel(self):
        self.assertEqual(self.store.enqueue("a", "  ")[0], 400)
        self.assertEqual(self.store.enqueue("a", 5)[0], 400)
        self.assertEqual(self.store.enqueue("nope", "x")[0], 404)
        self.assertEqual(self.store.enqueue("a", "x" * (prompts.MAX_PROMPT + 1))[0], 413)
        _, p = self.store.enqueue("a", "x")  # session "starting": queued
        self.assertEqual(self.store.cancel_prompt(p["id"]), (200, "cancelled"))
        self.assertEqual(self.store.cancel_prompt(p["id"])[0], 409)


class TestDroppedEnter(StoreCase):
    """Regression: Claude Code 2.1.337 ignores Enter for several seconds after its SessionStart hook while it finishes
    starting up, leaving the text in its input box. New issues (typed right after SessionStart) sat unsent until
    the user pressed Enter in the terminal."""

    BOX = ("╭ Claude Code\n\n❯ Fix the cursor\n  ---\n  second line\n" + "─" * 40 + "\n  ⏵⏵ auto mode on\n")

    def test_input_holds(self):
        holds = tmuxctl.input_holds
        self.assertTrue(holds(self.BOX, "Fix the cursor\n---\nsecond line"))
        self.assertTrue(holds("❯ [Pasted text #1 +900 lines]\n", "x" * 30000))
        # taken: the prompt is in the transcript, the box below it is empty (or shows a suggestion)
        self.assertFalse(holds("❯ Fix the cursor\n\n● On it\n" + "─" * 40 + "\n❯ \n", "Fix the cursor"))
        self.assertFalse(holds("❯ Fix the cursor\n❯ Try \"write a test\"\n", "Fix the cursor"))
        # a dialog draws its own ❯ line: never press Enter into it
        self.assertFalse(holds("❯ Fix the cursor\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n", "Fix the cursor"))
        self.assertFalse(holds("no box at all", "Fix the cursor"))
        self.assertFalse(holds("❯ something the user typed\n", "Fix the cursor"))

    def deliver(self, resubmit):
        self.store.resubmit = resubmit
        self.store.ingest("a", ev("SessionStart"))
        with mock.patch.object(prompts, "RESUBMIT_EVERY", 0.02):
            self.assertEqual(self.store.enqueue("a", "Fix the cursor")[0], 200)
            self.wait_pasted(1)
            time.sleep(0.2)

    def test_enter_pressed_again_until_confirmed(self):
        calls = []

        def resubmit(n, t):
            calls.append((n, t))
            if len(calls) == 2:   # the second Enter is taken: Claude's hook confirms it
                self.store.ingest("a", ev("UserPromptSubmit", prompt=t))
            return True
        self.deliver(resubmit)
        self.assertEqual(calls, [("a", "Fix the cursor")] * 2)   # stopped once confirmed
        self.assertEqual(self.store.prompts[0]["status"], "submitted")

    def test_stops_when_box_is_empty(self):
        calls = []
        self.deliver(lambda n, t: calls.append(n) and False)
        self.assertEqual(calls, ["a"])   # the box no longer held our text: Claude took it, never press again

    def test_never_presses_once_something_else_started(self):
        calls = []

        def resubmit(n, t):
            calls.append(n)
            return True
        self.store.resubmit = resubmit
        self.store.ingest("a", ev("SessionStart"))
        with mock.patch.object(prompts, "RESUBMIT_EVERY", 0.05):
            self.store.enqueue("a", "Fix the cursor")
            self.wait_pasted(1)
            self.store.ingest("a", ev("UserPromptSubmit", prompt="something typed in the terminal"))   # a new turn
            time.sleep(0.3)
        self.assertEqual(calls, [])

    def test_never_in_an_sdk_session(self):
        calls = []
        self.store.resubmit = lambda n, t: calls.append(n) or True
        self.store.ingest("a", ev("SessionStart"))
        self.store.sessions["a"]["kind"] = "sdk"   # its runner writes the whole message: no input box, no Enter
        with mock.patch.object(prompts, "RESUBMIT_EVERY", 0.02):
            self.assertEqual(self.store.enqueue("a", "Fix the cursor")[0], 200)
            self.wait_pasted(1)
            time.sleep(0.2)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
