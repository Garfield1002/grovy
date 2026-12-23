"""Split out of the old test_grovy.py: the CLI, setup, cleanup and update. Shared bootstrap/fixtures are in tests/_base.py."""
from _base import *  # noqa: F401,F403  (bootstrap env + grovy/grovylib modules + StoreCase, ev, slow, ...)
from _base import StoreCase, ev, slow  # noqa: F401  explicit for readability


class TestRunCleanup(unittest.TestCase):
    def test_the_runs_temporary_folder_is_removed_at_exit(self):
        code = "import _base, os; open(os.path.join(_base.TMP, 'f'), 'w').close(); print(_base.TMP)"
        r = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.abspath(__file__)),
                           capture_output=True, text=True, timeout=60)
        tmp = r.stdout.strip().splitlines()[-1]
        self.assertTrue(tmp.startswith("/tmp/grovy-test-"), r.stderr)
        self.assertFalse(os.path.exists(tmp))



class TestCleanup(unittest.TestCase):
    """`grovy cleanup` undoes `grovy setup`, from its record or (older installs) from what it finds."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.state = os.path.join(self.home, "state", "grovy")
        self.cfg = os.path.join(self.home, "cfg", "grovy")
        os.makedirs(self.state)
        os.makedirs(self.cfg)
        env = {"HOME": self.home, "GROVY_STATE_DIR": self.state, "XDG_CONFIG_HOME": os.path.join(self.home, "cfg"),
               "TMPDIR": os.path.join(self.home, "tmp"), "PATH": "/usr/bin:/bin"}
        for k in ("GROVY_SESSION", "CCS_SESSION"):
            env[k] = ""
        self.runs = []
        fake_run = lambda argv, **kw: (self.runs.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1]  # noqa: E731
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(install, "have_systemd", lambda: False),
                  mock.patch.object(install, "linger_on", lambda: False),
                  mock.patch.object(cleanup.subprocess, "run", fake_run),
                  mock.patch.object(tmuxctl, "tmux_managed", lambda: {}),
                  mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError))):
            p.start()
            self.addCleanup(p.stop)

    def run_cleanup(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys.stdin, "isatty", lambda: False), redirect_stdout(out):
            rc = grovy.main(["cleanup", *args])
        return rc, out.getvalue()

    def link(self, target):
        os.makedirs(os.path.join(self.home, ".local", "bin"), exist_ok=True)
        link = os.path.join(self.home, ".local", "bin", "grovy")
        os.symlink(target, link)
        return link

    def test_removes_state_link_and_unit_keeps_home_and_code(self):
        link = self.link(os.path.join(core.HERE, "grovy"))
        unit = os.path.join(self.home, ".config", "systemd", "user", "grovy.service")
        os.makedirs(os.path.dirname(unit))
        for p in (unit, unit + ".bak"):
            with open(p, "w") as f:
                f.write(f"[Service]\nExecStart={os.path.join(core.HERE, 'grovy')} serve\n")
        install.update_record(role="trunk", link=link)
        rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(os.path.exists(unit) or os.path.exists(unit + ".bak"))
        self.assertTrue(os.path.isdir(self.cfg))                       # the grovy home is kept by default
        self.assertTrue(os.path.exists(os.path.join(core.HERE, "grovy")))
        self.assertNotIn(["loginctl", "disable-linger"], self.runs)  # setup never turned linger on

    def test_remove_home_and_linger_only_when_setup_turned_it_on(self):
        install.update_record(linger=True)
        install.update_record(linger=False)           # a later setup that found it on doesn't forget who did it
        self.assertTrue(install.read_record()["linger"])
        rc, out = self.run_cleanup("-y", "--remove-home")
        self.assertEqual(rc, 0, out)
        self.assertIn(["loginctl", "disable-linger"], self.runs)
        self.assertFalse(os.path.exists(self.cfg))

    def test_a_link_to_another_grovy_is_left_alone(self):
        link = self.link("/elsewhere/grovy")
        rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.lexists(link))

    def test_dry_run_changes_nothing(self):
        link = self.link(os.path.join(core.HERE, "grovy"))
        rc, out = self.run_cleanup("--dry-run", "--remove-home")
        self.assertIn("remove ~/.local/bin/grovy", out)
        self.assertTrue(os.path.lexists(link) and os.path.isdir(self.state) and os.path.isdir(self.cfg))

    def test_never_removes_a_folder_that_isnt_grovys(self):
        self.assertFalse(cleanup.safe_to_remove(self.home))                  # GROVY_STATE_DIR=~ by mistake
        self.assertFalse(cleanup.safe_to_remove("/"))
        self.assertFalse(cleanup.safe_to_remove(os.path.dirname(self.home)))  # a parent of the home
        self.assertFalse(cleanup.safe_to_remove(core.HERE))                    # the code
        plain = tempfile.mkdtemp(dir=self.home, prefix="data")
        self.assertFalse(cleanup.safe_to_remove(plain))
        self.assertTrue(cleanup.safe_to_remove(self.state))
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": plain}):
            rc, out = self.run_cleanup("-y")
        self.assertTrue(os.path.isdir(plain))

    def unit(self, exe):
        unit = os.path.join(self.home, ".config", "systemd", "user", "grovy.service")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        with open(unit, "w") as f:
            f.write(f"[Service]\nExecStart={exe} serve\n")
        return unit

    def test_refuses_a_service_that_runs_another_grovy(self):
        """Review: from a scratch checkout, cleanup removed the live service of ~/dev/grovy and its shared state."""
        unit = self.unit("/somewhere/else/grovy")
        with self.assertRaises(SystemExit):
            self.run_cleanup("-y")
        self.assertTrue(os.path.exists(unit) and os.path.isdir(self.state))
        self.assertEqual(cleanup.unit_owner(self.unit("%h/dev/grovy/grovy")), os.path.join(self.home, "dev", "grovy"))

    def test_a_failed_step_keeps_the_record_for_the_rerun(self):
        """Review: a step failed, then the state folder (holding the record) was removed anyway, so the rerun said
        "Done" and never retried it; the tunnel key was deleted too."""
        os.makedirs(os.path.dirname(graft.KEY), exist_ok=True)
        open(graft.KEY, "w").close()
        install.update_record(linger=True, graft={"key": graft.KEY})
        with mock.patch.object(cleanup.subprocess, "run",
                               lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "denied")):
            rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.exists(install.record_path()) and os.path.exists(graft.KEY))
        self.assertIn("skipped", out)

    def test_a_trunk_that_is_gone_doesnt_block_cleanup(self):
        """Second review: an unreachable (decommissioned) trunk made every cleanup fail and keep everything."""
        os.makedirs(os.path.dirname(graft.KEY), exist_ok=True)
        open(graft.KEY, "w").close()
        install.update_record(graft={"trunk": "u@gone", "name": "pc", "key": graft.KEY},
                              old_grafts=[{"trunk": "u@older", "name": "pc"}])
        with mock.patch.object(graft, "remove_on_trunk", side_effect=RuntimeError("unreachable")) as rm:
            rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 0, out)
        self.assertEqual(rm.call_count, 2)
        self.assertIn("unreachable", out)
        self.assertFalse(os.path.exists(graft.KEY) or os.path.exists(self.state))

    def test_stop_pid_doesnt_take_a_busy_daemon_for_gone(self):
        """Second review: a status timeout counted as "already gone", so the state was removed under it."""
        with mock.patch.object(client, "sock_request", side_effect=socket.timeout("timed out")), \
                mock.patch.object(os, "kill") as kill:
            with self.assertRaises(RuntimeError):
                cleanup._stop_pid(4242)
            kill.assert_not_called()
        with mock.patch.object(client, "sock_request", side_effect=ConnectionRefusedError), \
                mock.patch.object(os, "kill") as kill:
            cleanup._stop_pid(4242)                       # really gone: fine, nothing to kill
            kill.assert_not_called()

    def test_unit_owner_reads_the_forms_systemd_allows(self):
        here = os.path.realpath(core.HERE)
        for line in (f"ExecStart=-{here}/grovy serve", f"ExecStart = {here}/grovy serve",
                     f"ExecStart=/usr/bin/python3 {here}/grovy.py serve", f'ExecStart="{here}/grovy" serve'):
            self.assertEqual(cleanup.unit_owner(self.unit_text(line)), here, line)

    def unit_text(self, line):
        path = os.path.join(self.home, "u.service")
        with open(path, "w") as f:
            f.write(f"[Service]\nExecStart=\n{line}\n")
        return path

    def test_linger_off_failing_is_a_failure(self):
        install.update_record(linger=True)
        with mock.patch.object(cleanup.subprocess, "run",
                               lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "denied")):
            rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 1)
        self.assertIn("denied", out)
        self.assertTrue(install.read_record()["linger"])          # still recorded, so a rerun tries again

    def test_a_daemon_that_wont_stop_stops_everything(self):
        with mock.patch.object(client, "sock_request", lambda *a, **k: {"url": "x", "pid": 4242}), \
                mock.patch.object(cleanup, "_stop_pid", side_effect=RuntimeError("didn't stop")):
            rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.isdir(self.state))               # not removed under a daemon still running

    def test_dry_run_on_a_clean_computer_leaves_no_folder(self):
        shutil.rmtree(self.state)
        rc, out = self.run_cleanup("--dry-run")
        self.assertFalse(os.path.exists(self.state), out)
        self.assertIn("Nothing to remove", out)

    def test_a_trailing_slash_doesnt_see_through_a_link(self):
        target = os.path.join(self.home, "real-grovy")
        os.makedirs(target)
        open(os.path.join(target, "keep"), "w").close()
        link = os.path.join(self.home, "link-grovy")
        os.symlink(target, link)
        self.assertFalse(cleanup.safe_to_remove(link + "/"))
        self.assertFalse(cleanup.safe_to_remove(link))

    def test_refuses_inside_a_grovy_session(self):
        with mock.patch.dict(os.environ, {"GROVY_SESSION": "me"}), self.assertRaises(SystemExit):
            self.run_cleanup("-y")
        self.assertTrue(os.path.isdir(self.state))

    def test_daemon_outside_the_service_is_stopped_and_an_old_one_refused(self):
        with mock.patch.object(client, "sock_request", lambda *a, **k: {"url": "x", "pid": 4242}), \
                mock.patch.object(cleanup, "_stop_pid") as stop:
            rc, out = self.run_cleanup("-y")
        self.assertEqual(rc, 0, out)
        stop.assert_called_once_with(4242)
        os.makedirs(self.state, exist_ok=True)
        with mock.patch.object(client, "sock_request", lambda *a, **k: {"url": "x"}), self.assertRaises(SystemExit):
            self.run_cleanup("-y")
        self.assertTrue(os.path.isdir(self.state))      # nothing removed under a daemon we can't stop

    def test_sessions_are_ended_only_when_asked(self):
        with mock.patch.object(tmuxctl, "tmux_managed", lambda: {"s1": "%1"}), \
                mock.patch.object(tmuxctl, "tmux") as tm:
            rc, out = self.run_cleanup("-y")
            self.assertFalse(tm.called)
            self.assertIn("keep running", out)
            os.makedirs(self.state, exist_ok=True)
            rc, out = self.run_cleanup("-y", "--end-sessions")
            tm.assert_called_once_with("kill-session", "-t", "=grovy-s1", check=False)

    def test_setup_writes_the_record(self):
        with mock.patch.object(shutil, "which", lambda x: "/bin/true"), \
                mock.patch.object(install, "cmd_url", lambda a: None), mock.patch.object(setupflow.time, "sleep"), \
                redirect_stdout(io.StringIO()):
            rc = grovy.main(["setup", "-y", "--bind", "127.0.0.1", "--port", "7399", "--no-service"])
        self.assertEqual(rc, 0)
        rec = install.read_record()
        self.assertEqual((rec["role"], rec["bind"], rec["port"]), ("trunk", "127.0.0.1", 7399))
        self.assertEqual(rec["link"], os.path.join(self.home, ".local", "bin", "grovy"))



class TestCompletion(unittest.TestCase):
    """bash's tab: `grovy __complete LINE` answers from the CLI's own parser."""
    real_other_names = staticmethod(completion.other_names)   # setUp replaces it

    def complete(self, line, wordbreaks=":"):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.dict(os.environ, {"GROVY_WORDBREAKS": wordbreaks}):
            self.assertEqual(cli.main(["__complete", line]), 0)
        return out.getvalue().splitlines()

    def setUp(self):
        for p in (mock.patch.object(completion, "local_sessions", lambda: ["Grovy", "Tups"]),
                  mock.patch.object(completion, "machines", lambda: {"pc": "peer", "trunk": "trunk"}),
                  mock.patch.object(remote, "peer_lines", lambda only=None: ([("pc:build", "idle", "/x")], [])),
                  mock.patch.object(remote, "trunk_host", lambda: "me@hub"),
                  mock.patch.object(remote, "trunk_lines", lambda host: ([("trunk:Tups", "idle", "/y")], [])),
                  mock.patch.object(completion, "other_names", lambda: [])):
            p.start()
            self.addCleanup(p.stop)

    def test_commands_options_and_choices(self):
        cmds = self.complete("grovy ")
        self.assertIn("attach", cmds)
        self.assertIn("completion", cmds)
        self.assertNotIn("hook", cmds)   # Claude Code's, not yours
        self.assertEqual(self.complete("grovy at"), ["attach"])
        self.assertEqual(self.complete("grovy page "), ["publish", "rm", "ls"])
        self.assertEqual(self.complete("grovy note --tone "), ["ok", "warn", "bad"])
        self.assertEqual(self.complete("grovy logs --l"), ["--lines"])
        self.assertEqual(self.complete("grovy logs -n 50 T"), ["Tups"])   # an option's value isn't a positional
        self.assertEqual(self.complete("grovy nope "), [])
        self.assertEqual(self.complete("grovy new t1 "), [])      # a folder: bash completes file names
        self.assertEqual(self.complete("grovy x share "), [])     # a plugin's own arguments
        self.assertEqual(self.complete("grovy rename Tups "), [])  # the new name is yours to pick

    def test_session_names_here_and_on_other_machines(self):
        self.assertEqual(self.complete("grovy attach "), ["Grovy", "Tups", "pc:", "trunk:"])
        self.assertEqual(self.complete("grovy attach p"), ["pc:"])
        self.assertEqual(self.complete("grovy kill pc:"), ["build"])          # bash replaces what follows the ':'
        self.assertEqual(self.complete("grovy kill pc:", wordbreaks=" "), ["pc:build"])
        self.assertEqual(self.complete("grovy logs trunk:T"), ["Tups"])
        self.assertEqual(self.complete("grovy ls "), ["pc", "trunk"])
        self.assertEqual(self.complete("grovy attach 'Tu"), ["Tups"])        # an unfinished quote

    def test_other_machines_names_alone_when_unambiguous(self):
        with mock.patch.object(completion, "other_names", lambda: ["pc:build", "pc:Grovy", "pc:x", "trunk:x"]):
            # build: on pc only; Grovy: here wins; x: on two machines, so it needs its MACHINE:
            self.assertEqual(self.complete("grovy attach "), ["Grovy", "Tups", "build", "pc:", "trunk:"])

    def test_the_names_cache_is_refreshed_in_the_background(self):
        spawned = []
        with mock.patch.object(completion, "other_names", self.real_other_names), \
                mock.patch.object(completion.subprocess, "Popen", lambda argv, **kw: spawned.append((argv, kw))):
            if os.path.exists(completion.cache_path()):
                os.unlink(completion.cache_path())
            self.assertEqual(completion.other_names(), [])   # never waits: nothing known yet
            self.assertEqual(len(spawned), 1)
            self.assertEqual(spawned[0][0][-2:], ["__complete", "--refresh"])
            self.assertTrue(spawned[0][1]["start_new_session"])
            completion.other_names()                          # a refresh is under way: no second one
            self.assertEqual(len(spawned), 1)
            with mock.patch.object(remote, "elsewhere", lambda: (["pc:build"], [])):
                self.assertEqual(completion.complete(["--refresh"]), 0)
            self.assertEqual(completion.other_names(), ["pc:build"])
            with mock.patch.object(completion.time, "time", lambda: 10 ** 11):
                completion.other_names()                      # stale: asked again
            self.assertEqual(len(spawned), 2)

    def test_a_failure_prints_nothing(self):
        with mock.patch.object(completion, "candidates", mock.Mock(side_effect=RuntimeError("x"))):
            self.assertEqual(self.complete("grovy "), [])

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_the_bash_function(self):
        """The script as bash runs it, asking the real `grovy __complete`."""
        d = tempfile.mkdtemp(dir=TMP)
        os.symlink(os.path.join(ROOT, "grovy"), os.path.join(d, "grovy"))
        script = ('eval "$(grovy completion bash)"; complete -p grovy; '
                  'for line in "grovy at" "grovy page " "grovy attach x" "grovy ls --"; do COMP_LINE="$line"; '
                  'COMP_POINT=${#line}; read -ra COMP_WORDS <<<"$line"; _grovy 2>&1; '
                  'echo "$line|${COMPREPLY[*]}"; done')
        out = subprocess.run(["bash", "--norc", "-c", script], capture_output=True, text=True, timeout=30,
                             env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]}).stdout.splitlines()
        self.assertEqual(out[0], "complete -o default -F _grovy grovy")
        self.assertIn("grovy at|attach", out)
        self.assertIn("grovy page |publish rm ls", out)
        self.assertIn("grovy attach x|", out)   # no session x: nothing (and bash falls back to file names)
        self.assertIn("grovy ls --|--help --here --plain", out)

    def test_cleanup_removes_only_its_own_file(self):
        path = completion.path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for content, removed in ((completion.SCRIPT, True), ("# someone's own grovy completion\n", False)):
            with open(path, "w") as f:
                f.write(content)
            with mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError)), \
                    mock.patch.object(cleanup, "_unit_path", lambda n: os.path.join(TMP, n + ".service")):   # not the real ~
                steps, why = cleanup.plan({}, False, state_existed=False)
            labels = [l for l, _ in steps]
            self.assertEqual(any("tab completion" in (l or "") for l in labels), removed, labels)
        os.unlink(path)



class TestTrunkFromAGraft(unittest.TestCase):
    """On a graft, `grovy ls` shows the trunk's own sessions too (reported: `grovy ls` there showed none)."""

    def test_rows_are_the_trunks_own(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "NAME             STATE        PATH\n"
                                               "Tups             idle         /home/me/tups\n"
                                               "pc:build         idle         /x\n"
                                               "evil\x1b]52;c;x\x07  idle   /z\n", "")
        rows, notes = remote.trunk_lines("me@hub", run=run)
        self.assertEqual(rows, [("trunk:Tups", "idle", "/home/me/tups")])   # not the grafts' (this one included)
        self.assertEqual(notes, [])
        self.assertIn("BatchMode=yes", seen[0])
        self.assertIn("ls --here", seen[0][-1])
        self.assertEqual(seen[0][-2:-1], ["me@hub"])

    def test_a_failed_login_is_a_note(self):
        rows, notes = remote.trunk_lines("me@hub", run=lambda argv, **kw: subprocess.CompletedProcess(
            argv, 255, "", "me@hub: Permission denied (publickey,password).\n"))
        self.assertEqual(rows, [])
        self.assertIn("Permission denied", notes[0])
        self.assertIn("grovy ls trunk", notes[0])
        self.assertEqual(remote.trunk_lines("-oProxyCommand=x")[0], [])

    def test_ls_lists_them_and_attach_points_there(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "trunk_host", lambda: "me@hub"), \
                mock.patch.object(remote, "trunk_lines", lambda host: ([("trunk:Tups", "idle", "/t")], [])), \
                mock.patch.object(remote, "peer_lines", lambda only=None: ([], [])), \
                mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            cli.main(["ls"])
            self.assertIn("trunk:Tups", out.getvalue())
            out.truncate(0)
            cli.main(["ls", "--here"])
            self.assertNotIn("trunk:", out.getvalue())
            with mock.patch.object(remote, "run", lambda a: a.name):
                self.assertEqual(cli.main(["attach", "Tups"]), "trunk:Tups")   # the name alone is enough
        self.assertIn("(Tups is trunk:Tups)", err.getvalue())



class FakeTty(io.StringIO):
    def isatty(self):
        return True



class TestLsLooks(unittest.TestCase):
    """`grovy ls` is a coloured table on a terminal, and exactly the plain columns it always was anywhere else:
    remote.trunk_lines parses `grovy ls --here` from a graft by whitespace, and scripts may too."""
    PLAIN = ("NAME             STATE        PATH\n"
             "a                idle         /home/me/a\n"
             "b                needs_input  /w/b\n"
             "old              exited       /o\n"
             "pc:build         working      /x\n")

    def ls(self, argv, out, env=None, remote_rows=(("pc:build", "working", "/x"),)):
        err = io.StringIO()
        reg = {"a": {"cwd": "/home/me/a"}, "b": {"cwd": "/w/b"}, "old": {"cwd": "/o"}}
        status = {"sessions": {"a": {"state": "idle"}, "b": {"state": "needs_input"}}}
        with mock.patch.object(sessions, "registry", lambda: reg), \
                mock.patch.object(tmuxctl, "tmux_managed", lambda: {"a": "%1", "b": "%2"}), \
                mock.patch.object(client, "sock_request", lambda msg, **kw: status), \
                mock.patch.object(remote, "trunk_host", lambda: None), \
                mock.patch.object(remote, "peer_lines", lambda only=None: (list(remote_rows), ["laptop: offline"])), \
                mock.patch.object(completion, "remember", lambda names: None), \
                mock.patch.dict(os.environ, {"TERM": "xterm", **(env or {})}), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            if not env or "NO_COLOR" not in env:
                os.environ.pop("NO_COLOR", None)
            cli.main(argv)
        return out.getvalue(), err.getvalue()

    def test_plain_when_not_a_terminal_byte_for_byte(self):
        out, err = self.ls(["ls"], io.StringIO())
        self.assertEqual(out, self.PLAIN)
        self.assertEqual(err, "laptop: offline\n")
        self.assertEqual(self.ls(["ls"], FakeTty(), env={"NO_COLOR": "1"})[0], self.PLAIN)
        self.assertEqual(self.ls(["ls", "--plain"], FakeTty())[0], self.PLAIN)
        out, _ = self.ls(["ls"], io.StringIO(), remote_rows=())
        self.assertEqual(out, self.PLAIN.replace("pc:build         working      /x\n", ""))

    def test_trunk_lines_still_parses_it(self):
        out, _ = self.ls(["ls", "--here"], io.StringIO())
        rows, notes = remote.trunk_lines("me@hub", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, out, ""))
        self.assertEqual([r[:2] for r in rows], [("trunk:a", "idle"), ("trunk:b", "needs_input"), ("trunk:old", "exited")])

    def test_a_table_with_colours_on_a_terminal(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/me"}), mock.patch.object(tui, "width", lambda: 80), \
                mock.patch.object(shutil, "get_terminal_size", lambda *a: os.terminal_size((80, 24))):
            out, err = self.ls(["ls"], FakeTty())
            # pc:build is wider than this machine's names: the 4 lines shown at once are drawn again, lined up
            self.assertIn("\x1b[4A\x1b[J", out)
            screen = out.split("\x1b[J")[-1]
            with mock.patch.object(shutil, "get_terminal_size", lambda *a: os.terminal_size((80, 4))):
                tail = self.ls(["ls"], FakeTty())[0]   # too tall to be sure it's on the screen: a block of its own
            self.assertNotIn("\x1b[J", tail)
            self.assertTrue(tui._ANSI.sub("", tail).endswith("pc:build  ● working      /x\n"))
        out = screen
        self.assertIn("\x1b[", out)
        lines = [tui._ANSI.sub("", x) for x in out.splitlines()]
        self.assertEqual(lines[0].split(), ["NAME", "STATE", "PATH"])
        self.assertIn("~/a", lines[1])   # the home folder as ~
        self.assertIn("needs input", lines[2])
        self.assertTrue(lines[4].startswith("pc:build"))
        col = lines[0].index("PATH")
        self.assertEqual({x[col - 1:col + 1] for x in lines[1:]}, {" ~", " /"}, lines)   # one table, lined up
        self.assertIn("\x1b[33;1m▲ needs input", out)   # what wants you stands out
        self.assertIn("laptop: offline", err)



class TestCliLooks(unittest.TestCase):
    def test_die_is_red_on_a_terminal_only(self):
        for stream, coloured in ((io.StringIO(), False), (FakeTty(), True)):
            with mock.patch("sys.stderr", stream), mock.patch.dict(os.environ, {"TERM": "xterm"}), \
                    self.assertRaises(SystemExit):
                os.environ.pop("NO_COLOR", None)
                core.die("nope")
            self.assertEqual(tui._ANSI.sub("", stream.getvalue()), "grovy: nope\n")
            self.assertEqual("\x1b[" in stream.getvalue(), coloured)

    def test_done_lines_are_unchanged_off_a_terminal(self):
        out = io.StringIO()
        tui.done("started x in tmux session grovy-x", "  (grovy attach x)", stream=out)
        self.assertEqual(out.getvalue(), "started x in tmux session grovy-x  (grovy attach x)\n")

    def test_peer_ls_plain_unchanged(self):
        out = io.StringIO()
        conf = {"pc": {"socket": "/s/pc.sock"}, "lap": {"socket": "/s/lap.sock"}, "new": {"socket": "/s/n.sock"}}
        live = {"peers": [{"name": "pc", "state": "online"},
                          {"name": "lap", "state": "offline", "last_seen": None, "error": "refused"}]}
        with mock.patch.object(peers, "read_config", lambda: (conf, [])), \
                mock.patch.object(tunnel, "_sock_request", lambda msg: live), mock.patch("sys.stdout", out):
            tunnel.cmd_ls(None)
        self.assertEqual(out.getvalue(), f"lap\t/s/lap.sock\toffline, last seen {peers.ago(None)}: refused\n"
                                         "new\t/s/n.sock\tnot loaded yet\npc\t/s/pc.sock\tonline\n")

    def test_doctor_keeps_an_earlier_failure(self):
        """grovy doctor said all was well (exit 0) when tmux was missing but grovy's certificate matched: the
        certificate check overwrote the result so far."""
        which = lambda c: None if c == "tmux" else "/bin/" + c   # noqa: E731
        with mock.patch.object(shutil, "which", which), \
                mock.patch.object(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "1.0", "")), \
                mock.patch.object(tls, "cert_paths", lambda: (tls.own_cert(), None)), \
                mock.patch.object(tls, "context", lambda *a: None), \
                mock.patch.object(tls, "expires_soon", lambda p: False), \
                mock.patch.object(tls, "matches", lambda *a: True), \
                mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError("down"))), \
                mock.patch.object(tmuxctl, "tmux_managed", lambda: {}), \
                mock.patch.object(sessions, "registry", lambda: {}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(install.cmd_doctor(None), 1)
        self.assertIn("[FAIL] tmux: not found", out.getvalue())



class TestPlainNamesAcrossMachines(unittest.TestCase):
    """A session name without MACHINE: that isn't here is looked for on the other machines (the user: local and
    remote should be as transparent as possible)."""

    def main(self, argv, found, local=False):
        ran, err = [], io.StringIO()
        with mock.patch.object(remote, "find", mock.Mock(return_value=(found, ["laptop: offline"]))) as find, \
                mock.patch.object(cli, "here", lambda n: local), \
                mock.patch.object(remote, "run", lambda a: ran.append(("remote", a.name, getattr(a, "new", None)))), \
                mock.patch.object(cli, "cmd_attach", lambda a: ran.append(("local", a.name))), \
                mock.patch.object(cli, "cmd_rename", lambda a: ran.append(("local", a.name))), \
                mock.patch("sys.stderr", err):
            try:
                cli.main(argv)
            except SystemExit:
                ran.append("died")
        return ran, find, err.getvalue()

    def test_one_machine_has_it(self):
        ran, _, _ = self.main(["attach", "Tups"], ["pc:Tups"])
        self.assertEqual(ran, [("remote", "pc:Tups", None)])
        ran, _, _ = self.main(["rename", "Tups", "T2"], ["pc:Tups"])
        self.assertEqual(ran, [("remote", "pc:Tups", "T2")])

    def test_here_wins_and_isnt_looked_up(self):
        ran, find, _ = self.main(["attach", "Tups"], ["pc:Tups"], local=True)
        self.assertEqual(ran, [("local", "Tups")])
        find.assert_not_called()

    def test_two_machines_ask_which(self):
        ran, _, err = self.main(["attach", "Tups"], ["pc:Tups", "laptop:Tups"])
        self.assertEqual(ran, ["died"])
        self.assertIn("pc:Tups or laptop:Tups", err)

    def test_nowhere_is_the_usual_error_with_the_machines_that_didnt_answer(self):
        ran, _, err = self.main(["attach", "Tups"], [])
        self.assertEqual(ran, [("local", "Tups")])
        self.assertIn("laptop: offline", err)

    def test_new_stays_here(self):
        with mock.patch.object(cli, "cmd_new", lambda a: "local"), mock.patch.object(remote, "find") as find:
            self.assertEqual(cli.main(["new", "t9", "/tmp"]), "local")
        find.assert_not_called()

    def test_find_matches_whole_names(self):
        with mock.patch.object(remote, "elsewhere", lambda: (["pc:Tups", "pc:Tups2", "trunk:Tups"], [])):
            self.assertEqual(remote.find("Tups"), (["pc:Tups", "trunk:Tups"], []))



class TestSetupFlow(unittest.TestCase):
    """The guided `grovy setup`: what it plans, that a rerun with the same answers changes nothing, its defaults."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.runs = []

        def fake_run(argv, **kw):
            self.runs.append(argv)
            out = "inactive\n" if argv[:3] == ["systemctl", "--user", "is-active"] else ""
            if argv[:2] == ["loginctl", "show-user"]:
                out = "Linger=yes\n" if ["loginctl", "enable-linger"] in self.runs else "Linger=no\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        for p in (mock.patch.dict(os.environ, {"HOME": self.home, "GROVY_STATE_DIR": os.path.join(self.home, "st-grovy"),
                                               "XDG_CONFIG_HOME": os.path.join(self.home, "cfg"),
                                               "XDG_DATA_HOME": os.path.join(self.home, "data")}),
                  mock.patch.object(setupflow, "UNIT", os.path.join(self.home, "grovy.service")),
                  mock.patch.object(setupflow.subprocess, "run", fake_run),
                  mock.patch.object(install.subprocess, "run", fake_run),   # systemctl/linger moved to install.py
                  mock.patch.object(setupflow, "addresses", lambda: [("vpn", "100.64.1.2"), ("lan", "192.168.1.9")]),
                  mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError)),
                  mock.patch("sys.stdout", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)

    def apply(self, steps):
        for _, action in steps:
            action()

    def test_first_setup_plans_everything_a_rerun_nothing(self):
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, True, install.read_record())
        labels = " | ".join(l for l, _ in steps if l)
        for want in ("link ~/.local/bin/grovy", "your grovy home", "grovy service, listening on 127.0.0.1:7390",
                     "start grovy", "linger", "tab completion for bash"):
            self.assertIn(want, labels)
        self.apply(steps)
        with open(completion.path()) as f:
            self.assertEqual(f.read(), completion.SCRIPT)
        self.assertTrue(completion.path().startswith(self.home))
        self.assertIn("Environment=GROVY_PORT=7390", open(setupflow.UNIT).read())
        rec = install.read_record()
        self.assertEqual((rec["role"], rec["port"], rec["https"], rec["linger"]), ("trunk", 7390, False, True))
        with mock.patch.object(setupflow.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
                argv, 0, "active\n" if "is-active" in argv else "Linger=yes\n", "")):
            again = setupflow.plan_trunk("127.0.0.1", 7390, False, True, install.read_record())
        self.assertEqual(again, [])                                  # same answers: nothing to change

    def test_a_graft_gets_the_headless_marker_and_no_page_templates(self):
        marker = os.path.join(core.config_dir(), "graft")
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, True, {}, role="graft")
        self.assertIn("managed from the trunk", " | ".join(l for l, _ in steps if l))
        self.apply(steps)
        self.assertTrue(os.path.exists(marker))
        self.assertFalse(os.path.exists(os.path.join(core.config_dir(), "custom.css")))   # no page, no templates
        self.assertTrue(install.read_record()["headless"])
        with mock.patch.dict(os.environ, {"GROVY_GRAFT": ""}):
            self.assertTrue(core.graft())
        with mock.patch.dict(os.environ, {"GROVY_GRAFT": "0"}):
            self.assertFalse(core.graft())
        with mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError)), \
                mock.patch.object(cleanup, "_unit_path", lambda n: os.path.join(TMP, n + ".service")):
            csteps, _ = cleanup.plan(install.read_record(), False, state_existed=False)
        self.assertTrue(any("graft marker" in (l or "") for l, _ in csteps))
        for l, act in csteps:
            if l and "graft marker" in l:
                act()
        self.assertFalse(os.path.exists(marker))

    def test_setup_as_another_role_removes_the_graft_marker(self):
        marker = os.path.join(core.config_dir(), "graft")
        os.makedirs(core.config_dir())
        open(marker, "w").close()
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, True, {"role": "graft"})
        self.assertIn("no longer a graft", " | ".join(l for l, _ in steps if l))
        self.apply(steps)
        self.assertFalse(os.path.exists(marker))
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, True, {}, trunk_only=True)   # never both markers
        self.apply(steps)
        self.assertTrue(os.path.exists(os.path.join(core.config_dir(), "trunk-only")))
        self.assertFalse(os.path.exists(marker))

    def test_no_phone_link_on_a_headless_graft(self):
        os.makedirs(core.config_dir())
        open(os.path.join(core.config_dir(), "graft"), "w").close()
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit):
            install.cmd_url(None)
        self.assertIn("managed from its trunk", err.getvalue())
        with mock.patch.dict(os.environ, {"GROVY_GRAFT_UI": "1"}):
            self.assertIsNone(install.headless_note())

    def test_a_machines_malformed_choices_never_crash_grovy_config(self):
        entry = {"key": "model.default", "type": "text", "label": "m"}
        for bad in (None, "opus", 5, {"value": "x"}, [None, "x", 3], [[1]]):
            self.assertEqual(remote.allowed(dict(entry, choices=bad)), "text")
        self.assertEqual(remote.allowed(dict(entry, choices=["junk", {"value": "a"}, {"value": "b"}])), "a|b")

    def test_headless_is_what_the_running_daemon_says_not_this_shells_env(self):
        """The daemon read its unit's GROVY_GRAFT_UI, this shell may not have it: the status reply decides, and only with
        no daemon is it the markers and this environment."""
        os.makedirs(core.config_dir())
        open(os.path.join(core.config_dir(), "graft"), "w").close()
        with mock.patch.object(client, "sock_request", return_value={"headless": False}):   # the unit has GROVY_GRAFT_UI=1
            self.assertIsNone(install.headless_note())
        with mock.patch.object(client, "sock_request", return_value={"headless": True}), \
                mock.patch.dict(os.environ, {"GROVY_GRAFT_UI": "1"}):   # this shell has it, the unit doesn't
            self.assertIn("managed from its trunk", install.headless_note())
        with mock.patch.object(client, "sock_request", side_effect=OSError):   # no daemon: the env and the marker
            self.assertIn("managed from its trunk", install.headless_note())
            with mock.patch.dict(os.environ, {"GROVY_GRAFT_UI": "1"}):
                self.assertIsNone(install.headless_note())

    real_addresses = staticmethod(setupflow.addresses)   # setUp stubs it; this test checks the real one

    def test_addresses_without_a_hostname_command(self):
        """No `hostname` binary (Arch without inetutils): setup said the computer had no address and `grovy url`
        on a 0.0.0.0 bind crashed. The `ip` fallback must not add loopback, which `hostname -I` leaves out."""
        ip_out = ("1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever\n"
                  "3: wlan0    inet 192.168.1.16/24 brd 192.168.1.255 scope global wlan0\n")

        def missing(argv, **kw):
            if argv[0] == "hostname":
                raise FileNotFoundError("hostname")
            return subprocess.CompletedProcess(argv, 0, ip_out, "")

        def no_dash_i(argv, **kw):   # e.g. busybox: unknown option, usage on stdout, exit 1
            if argv[0] == "hostname":
                return subprocess.CompletedProcess(argv, 1, "Usage: hostname [-sf] [NAME]\n", "")
            return subprocess.CompletedProcess(argv, 0, ip_out, "")

        for run in (missing, no_dash_i):
            with self.subTest(run.__name__), mock.patch.object(install.subprocess, "run", run):
                self.assertEqual(install.host_ips(), ["192.168.1.16"])
                self.assertEqual(self.real_addresses(), [("lan", "192.168.1.16")])
                self.assertEqual(install.lan_bases("http://0.0.0.0:7333"), ["http://192.168.1.16:7333"])

    def test_a_changed_address_says_what_it_was(self):
        self.apply(setupflow.plan_trunk("127.0.0.1", 7390, False, True, {}))
        steps = setupflow.plan_trunk("100.64.1.2", 7390, False, True, install.read_record())
        self.assertTrue(any(l and "100.64.1.2:7390" in l and "(was 127.0.0.1:7390)" in l for l, _ in steps))

    def test_an_install_older_than_the_record_keeps_its_settings(self):
        """Review: a main-era install (unit, no setup.json) rerun with -y was rebound to 127.0.0.1 with HTTPS off."""
        with open(setupflow.UNIT, "w") as f:
            f.write(install.service_unit("100.64.1.2", 7444))
        os.makedirs(os.path.dirname(tls.own_cert()), exist_ok=True)
        open(tls.own_cert(), "w").close()
        rec = setupflow.current({})
        self.assertEqual((rec["bind"], rec["port"], rec["https"], rec["role"]), ("100.64.1.2", 7444, True, "trunk"))
        with mock.patch.object(tui, "interactive", lambda: False):
            self.assertEqual(setupflow.ask_bind(rec), "100.64.1.2")
            self.assertTrue(setupflow.ask_https("100.64.1.2", rec))

    def test_a_recorded_address_thats_down_stays_the_default(self):
        """Review: with the VPN down, -y rebound the service to 127.0.0.1."""
        with mock.patch.object(tui, "interactive", lambda: False), mock.patch.object(setupflow, "addresses", lambda: []):
            self.assertEqual(setupflow.ask_bind({"bind": "100.64.9.9"}), "100.64.9.9")

    def test_dry_run_and_no_terminal_change_nothing(self):
        """Review: a dry run with only the record to update wrote it; without a terminal or -y, setup applied
        defaults (and could cut the phone off)."""
        install.update_record(role="graft", bind="127.0.0.1", port=7390)
        before = open(install.record_path()).read()
        steps = [(None, lambda: install.update_record(role="trunk"))]
        self.assertFalse(setupflow.review_and_apply("t", steps, True))
        self.assertEqual(open(install.record_path()).read(), before)
        ran = []
        with mock.patch.object(tui, "interactive", lambda: False):
            self.assertFalse(setupflow.review_and_apply("t", [("x", lambda: ran.append(1))], False))
        self.assertEqual(ran, [])
        with mock.patch.object(tui, "AUTO", True):
            self.assertTrue(setupflow.review_and_apply("t", [("x", lambda: ran.append(1))], False))
        self.assertEqual(ran, [1])

    def test_linger_failing_is_only_a_warning(self):
        def run(argv, **kw):
            if argv[:2] == ["loginctl", "enable-linger"]:
                return subprocess.CompletedProcess(argv, 1, "", "denied by polkit")
            return subprocess.CompletedProcess(argv, 0, "Linger=no\n" if "show-user" in argv else "inactive\n", "")
        with mock.patch.object(setupflow.subprocess, "run", run):
            steps = setupflow.plan_trunk("127.0.0.1", 7390, False, True, {})
            linger = next(a for l, a in steps if l and "linger" in l)
            linger()                                       # no exception: setup goes on to the record and the link
        self.assertFalse(install.read_record().get("linger"))

    def test_becoming_a_trunk_takes_the_graft_down(self):
        """Review: a graft switched to trunk kept tunnelling into its old trunk, which could still drive it."""
        rec = {"role": "graft", "bind": "127.0.0.1", "port": 7390, "graft": {"trunk": "hub", "name": "pc"}}
        steps = setupflow.plan_trunk("127.0.0.1", 7390, False, False, rec)
        leave = [a for l, a in steps if l and "stop the tunnel to hub" in l]
        self.assertEqual(len(leave), 1)
        with mock.patch.object(graft, "leave") as lv:
            leave[0]()
        lv.assert_called_once_with({"trunk": "hub", "name": "pc"}, "now a trunk")
        self.assertIsNone(install.read_record()["graft"])

    def test_https_without_any_name_is_refused(self):
        with mock.patch.object(setupflow, "addresses", lambda: []), mock.patch.object(tls, "default_names", lambda: []):
            with self.assertRaises(SystemExit):
                setupflow.plan_trunk("0.0.0.0", 7390, True, False, {})

    def test_an_address_thats_down_doesnt_move_the_port(self):
        """Second review: binding an address that isn't up fails, which read as "busy", so -y moved the port."""
        self.assertFalse(install._port_busy("10.255.255.254", 7333))

    def test_the_port_check_probes_the_address_itself(self):
        """Review: for 0.0.0.0 it probed 127.0.0.1 and missed a listener on one specific address."""
        seen = []
        with mock.patch.object(install, "_port_busy", lambda b, p: seen.append(b) or False), \
                mock.patch.object(tui, "interactive", lambda: False):
            setupflow.ask_port("0.0.0.0", {}, None)
        self.assertEqual(seen, ["0.0.0.0"])

    def test_https_off_is_written_into_the_unit(self):
        self.assertIn("Environment=GROVY_TLS=off", install.service_unit("1.2.3.4", 1, tls_off=True))
        self.assertNotIn("GROVY_TLS", install.service_unit("1.2.3.4", 1))

    def test_defaults_are_this_computer_only_and_no_https(self):
        with mock.patch.object(tui, "interactive", lambda: False):
            self.assertEqual(setupflow.ask_role({}), "trunk")
            self.assertEqual(setupflow.ask_bind({}), "127.0.0.1")
            self.assertEqual(setupflow.ask_bind({"bind": "100.64.1.2"}), "100.64.1.2")   # a rerun keeps the answer
            self.assertFalse(setupflow.ask_https("100.64.1.2", {}))
        self.assertFalse(setupflow.ask_https("127.0.0.1", {"https": True}))          # never asked for local only

    def test_yes_on_a_terminal_takes_the_defaults_and_doesnt_leak(self):
        with mock.patch.object(sys.stdin, "isatty", lambda: True), mock.patch.object(sys.stdout, "isatty", lambda: True,
                                                                                         create=True), \
                mock.patch.object(shutil, "which", lambda x: "/bin/true"), mock.patch.object(setupflow.time, "sleep"), \
                mock.patch("builtins.input", side_effect=AssertionError("asked a question")):
            rc = grovy.main(["setup", "-y", "--no-service", "--port", "7391"])
            self.assertEqual(rc, 0)
            self.assertFalse(tui.AUTO)
        self.assertEqual(install.read_record()["bind"], "127.0.0.1")

    def test_rerun_menu_can_remove(self):
        install.update_record(role="trunk", bind="127.0.0.1", port=7390)
        with mock.patch.object(tui, "interactive", lambda: True), \
                mock.patch.object(tui, "select", lambda q, opts, default=0: "remove"), \
                mock.patch.object(cleanup, "cmd_cleanup", lambda a: 7) as c:
            self.assertEqual(grovy.main(["setup"]), 7)



class TestGraft(unittest.TestCase):
    """The graft half of setup: probing the trunk, the scripts it runs there, the tunnel key and unit, cleanup."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        # HOME for every test here: graft.leave() and cleanup reach ~/.config/systemd/user/... by expanduser, and
        # patching KEY/UNIT alone left the user's real tunnel link in their way
        for p in (mock.patch.dict(os.environ, {"HOME": self.home}),
                  mock.patch.object(graft, "KEY", os.path.join(self.home, ".ssh", "grovy_tunnel")),
                  mock.patch.object(graft, "UNIT", os.path.join(self.home, "grovy-tunnel.service"))):
            p.start()
            self.addCleanup(p.stop)

    def run_remote(self, script, stdin, home=None):
        """Run a trunk-side script for real, in a fake trunk home whose `grovy` logs its arguments and stdin."""
        home = home or self.home
        os.makedirs(os.path.join(home, ".local", "bin"), exist_ok=True)
        fake = os.path.join(home, ".local", "bin", "grovy")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\nif [ "$1 $2" = "peer -h" ]; then exit 0; fi\n'
                    'printf "%s|%s\\n" "$*" "$(cat)" >> "$HOME/grovy.log"\n')
        os.chmod(fake, 0o755)
        env = {"HOME": home, "PATH": "/usr/bin:/bin",
               **{k: os.environ[k] for k in ("LANG", "LC_ALL") if k in os.environ}}   # a trunk's locale reaches it
        return subprocess.run(["sh", "-c", script], input=stdin, capture_output=True, text=True, env=env, timeout=20)

    def keypair(self):
        os.makedirs(os.path.dirname(graft.KEY), exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "t", "-f", graft.KEY], check=True,
                       capture_output=True)
        return graft.public_key()

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_add_script_writes_a_restricted_line_and_keeps_the_others(self):
        trunk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(trunk, ".ssh"))
        ak = os.path.join(trunk, ".ssh", "authorized_keys")
        with open(ak, "w") as f:
            f.write("ssh-ed25519 AAAAothersothersothersothers me@laptop\n")
        pub = self.keypair()
        script = graft.ADD_SCRIPT.replace("@NAME@", "pc").replace("@RMOLD@", ":")
        for _ in range(2):   # a rerun replaces our line rather than adding a second
            r = self.run_remote(script, f"TOKEN123\n{pub}\n", trunk)
            self.assertEqual(r.returncode, 0, r.stderr)
        sock = os.path.join(trunk, ".local", "state", "grovy", "peers", "pc.sock")
        self.assertIn("SOCKET=" + sock, r.stdout)
        lines = open(ak).read().splitlines()
        self.assertEqual(lines[0], "ssh-ed25519 AAAAothersothersothersothers me@laptop")
        self.assertEqual(lines[1:], [f'restrict,port-forwarding,permitopen="127.0.0.1:9",permitlisten="127.0.0.1:9",'
                                     f'command="rm -f {sock}; echo {sock}" {pub} grovy-tunnel:pc'])
        self.assertEqual(os.stat(os.path.join(trunk, ".local", "state", "grovy", "peers")).st_mode & 0o777, 0o700)
        log = open(os.path.join(trunk, "grovy.log")).read()
        self.assertIn(f"peer add pc --socket {sock}|TOKEN123", log)     # the token on stdin, never in argv
        out = subprocess.run(["ssh-keygen", "-l", "-f", ak], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)                   # OpenSSH reads our line, options and all
        self.assertIn("grovy-tunnel:pc", out.stdout)

    def trunk_with(self, content):
        trunk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(trunk, ".ssh"))
        ak = os.path.join(trunk, ".ssh", "authorized_keys")
        with open(ak, "wb") as f:
            f.write(content)
        return trunk, ak

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_add_script_keeps_lines_that_arent_utf8_and_replaces_the_names_old_key(self):
        """Review: in a UTF-8 locale grep silently dropped a line with a Latin-1 comment; a NUL byte dropped the
        rest; and another computer's line under the same name stayed, so both tunnels fought over one socket."""
        pub = self.keypair()
        other = b'restrict,command="x" ssh-ed25519 AAAAotherpcotherpcotherpc grovy-tunnel:pc\n'
        content = (b"ssh-ed25519 AAAAlatin1latin1latin1latin1 jos\xe9@laptop\n" + other +
                   b"ssh-ed25519 AAAAnulnulnulnulnulnul a\x00b\nssh-ed25519 AAAAlastlastlastlastlast last-no-newline")
        trunk, ak = self.trunk_with(content)
        env_utf8 = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        with mock.patch.dict(os.environ, env_utf8):
            r = self.run_remote(graft.ADD_SCRIPT.replace("@NAME@", "pc").replace("@RMOLD@", ":"), f"T\n{pub}\n", trunk)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = open(ak, "rb").read().split(b"\n")
        self.assertIn(b"ssh-ed25519 AAAAlatin1latin1latin1latin1 jos\xe9@laptop", got)
        self.assertIn(b"ssh-ed25519 AAAAnulnulnulnulnulnul a\x00b", got)
        self.assertIn(b"ssh-ed25519 AAAAlastlastlastlastlast last-no-newline", got)
        self.assertNotIn(other.rstrip(b"\n"), got)                     # the name's previous key is replaced
        self.assertEqual(sum(1 for x in got if x.endswith(b"grovy-tunnel:pc")), 1)
        self.assertEqual(oct(os.stat(ak).st_mode & 0o777), "0o600")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_scripts_leave_the_file_alone_when_anything_fails(self):
        """Review: when mktemp failed, the remove script emptied authorized_keys and still said REMOVED."""
        pub = self.keypair()
        content = f"ssh-ed25519 AAAAkeepkeepkeepkeepkeep me\nrestrict {pub} grovy-tunnel:pc\n".encode()
        trunk, ak = self.trunk_with(content)
        bad = os.path.join(trunk, "badbin")
        os.makedirs(bad)
        with open(os.path.join(bad, "awk"), "w") as f:
            f.write("#!/bin/sh\nexit 2\n")
        os.chmod(os.path.join(bad, "awk"), 0o755)
        fake = os.path.join(trunk, ".local", "bin", "grovy")
        for script in (graft.REMOVE_SCRIPT.replace("@NAME@", "pc"),
                       graft.ADD_SCRIPT.replace("@NAME@", "pc").replace("@RMOLD@", ":")):
            self.run_remote("true", "", trunk)   # makes the fake grovy
            r = subprocess.run(["sh", "-c", script], input=f"T\n{pub}\n" if "SOCKET" in script else pub + "\n",
                               capture_output=True, text=True, timeout=20,
                               env={"HOME": trunk, "PATH": f"{bad}:/usr/bin:/bin"})
            self.assertNotIn("REMOVED", r.stdout)
            self.assertNotIn("SOCKET=", r.stdout)
            self.assertEqual(open(ak, "rb").read(), content)
        os.chmod(os.path.join(trunk, ".ssh"), 0o500)                      # no temporary file can be made there
        try:
            r = self.run_remote(graft.REMOVE_SCRIPT.replace("@NAME@", "pc"), pub + "\n", trunk)
        finally:
            os.chmod(os.path.join(trunk, ".ssh"), 0o700)
        self.assertNotIn("REMOVED", r.stdout)
        self.assertEqual(open(ak, "rb").read(), content)
        self.assertTrue(os.path.exists(fake))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_remove_leaves_the_computer_that_took_the_name(self):
        """Second review: removal matched the name too, so a computer that had been replaced deleted its
        replacement's key line on the trunk."""
        pub = self.keypair()
        theirs = "restrict ssh-ed25519 AAAAreplacementreplacement grovy-tunnel:pc"
        trunk, ak = self.trunk_with(f"{theirs}\n".encode())
        r = self.run_remote(graft.REMOVE_SCRIPT.replace("@NAME@", "pc"), pub + "\n", trunk)
        self.assertIn("REMOVED", r.stdout)
        self.assertEqual(open(ak).read(), theirs + "\n")
        r = self.run_remote(graft.REMOVE_SCRIPT.replace("@NAME@", "pc"), "\n", trunk)   # no key known: by name
        self.assertEqual(open(ak).read(), "")

    def test_leave_without_systemctl_and_from_the_unit(self):
        """Second review: leave() crashed where there is no systemctl; a graft without a record lost its trunk."""
        with open(graft.UNIT, "w") as f:
            f.write(graft.tunnel_unit("me@hub", "pc", 7334, path="/bin"))
        self.assertEqual(graft.from_unit(), {"trunk": "me@hub", "name": "pc"})
        # leave() unlinks ~/.config/systemd/user/default.target.wants/grovy-tunnel.service: it used to be the real one
        # (the suite removed the user's tunnel link at every run), so the link in the fake HOME (setUp) must go instead
        wants = os.path.join(self.home, ".config", "systemd", "user", "default.target.wants", "grovy-tunnel.service")
        os.makedirs(os.path.dirname(wants))
        os.symlink(graft.UNIT, wants)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": os.path.join(self.home, "st-grovy")}), \
                mock.patch.object(shutil, "which", lambda x: None), mock.patch.object(graft, "remove_on_trunk") as rm, \
                redirect_stdout(io.StringIO()):
            graft.leave({"trunk": "me@hub", "name": "pc"}, "now a trunk")
        rm.assert_called_once()
        self.assertFalse(os.path.exists(graft.UNIT))
        self.assertFalse(os.path.lexists(wants))

    def test_add_script_refuses_an_empty_key(self):
        """An empty pattern would make `grep -v` drop every line of authorized_keys."""
        trunk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(trunk, ".ssh"))
        ak = os.path.join(trunk, ".ssh", "authorized_keys")
        with open(ak, "w") as f:
            f.write("ssh-ed25519 AAAAkeepkeepkeepkeepkeep me\n")
        r = self.run_remote(graft.ADD_SCRIPT.replace("@NAME@", "pc").replace("@RMOLD@", ":"), "TOKEN\n\n", trunk)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(open(ak).read(), "ssh-ed25519 AAAAkeepkeepkeepkeepkeep me\n")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_remove_script_takes_only_our_line(self):
        trunk = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(trunk, ".ssh"))
        pub = self.keypair()
        ak = os.path.join(trunk, ".ssh", "authorized_keys")
        with open(ak, "w") as f:
            f.write(f"ssh-ed25519 AAAAkeepkeepkeepkeepkeep me\nrestrict,command=\"x\" {pub} grovy-tunnel:pc\n")
        r = self.run_remote(graft.REMOVE_SCRIPT.replace("@NAME@", "pc"), pub + "\n", trunk)
        self.assertIn("REMOVED", r.stdout)
        self.assertEqual(open(ak).read(), "ssh-ed25519 AAAAkeepkeepkeepkeepkeep me\n")
        self.assertIn("peer rm pc", open(os.path.join(trunk, "grovy.log")).read())

    def test_probe_reads_the_trunk(self):
        def answer(out, code=0, err=""):
            return lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, err)
        names, why = graft.probe("hub", run=answer("OK\npc\t/s/pc.sock\tonline\nbox\t/s/box.sock\toffline, last seen\n"))
        self.assertEqual(names, {"pc": "online", "box": "offline, last seen"})
        self.assertIn("isn't installed", graft.probe("hub", run=answer("NOGROVY\n"))[1])
        self.assertIn("too old", graft.probe("hub", run=answer("OLDGROVY\n"))[1])
        self.assertIn("Permission denied", graft.probe("hub", run=answer("", 255, "Permission denied"))[1])
        self.assertIn("isn't an ssh destination", graft.probe("-oProxyCommand=x")[1])

    def test_ssh_hosts_and_default_name(self):
        cfg = os.path.join(self.home, "config")
        with open(cfg, "w") as f:
            f.write("Host *\n  User x\nHost hub hub2\n  HostName 1.2.3.4\nhost !bad box-*  srv\n")
        self.assertEqual(graft.ssh_hosts(cfg), ["hub", "hub2", "srv"])
        with mock.patch.object(socket, "gethostname", lambda: "My_Laptop.local"):
            self.assertEqual(graft.default_name(), "my_laptop")
        with mock.patch.object(socket, "gethostname", lambda: "..."):
            self.assertEqual(graft.default_name(), "pc")

    def test_tunnel_unit_and_the_tunnel_uses_the_key(self):
        u = graft.tunnel_unit("me@hub%1", "pc", 7334, path="/bin")
        self.assertIn(f"peer tunnel me@hub%%1 --name pc --port 7334 --identity {graft.KEY}", u)
        self.assertIn("Restart=always", u)
        argv = tunnel.tunnel_argv("hub", "/s/pc.sock", 7334, identity="/k")
        self.assertEqual(argv[argv.index("-i") + 1], "/k")
        self.assertIn("IdentitiesOnly=yes", argv)
        self.assertNotIn("-i", tunnel.tunnel_argv("hub", "/s/pc.sock", 7334))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_plan_makes_the_key_adds_to_the_trunk_and_records_it(self):
        sent = {}

        def fake_ssh(host, script, input=None, **kw):
            sent.update(host=host, script=script, input=input)
            return subprocess.CompletedProcess([], 0, "SOCKET=/h/.local/state/grovy/peers/pc.sock\n", "")
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": os.path.join(self.home, "st-grovy")}), \
                mock.patch.object(graft, "ssh", fake_ssh), mock.patch.object(core, "load_token", lambda **k: "TOK"):
            steps = graft.plan("hub", "pc", 7334, False, {})
            self.assertEqual(len(steps), 2)          # key, trunk (no systemd: no unit)
            for _, act in steps:
                act()
            rec = install.read_record()
            self.assertEqual(rec["graft"], {"trunk": "hub", "name": "pc", "socket": "/h/.local/state/grovy/peers/pc.sock",
                                            "key": graft.KEY})
            self.assertEqual(sent["input"].splitlines(), ["TOK", graft.public_key()])
            self.assertNotIn("TOK", sent["script"])  # the token travels on stdin only
            self.assertEqual(graft.plan("hub", "pc", 7334, False, rec), [])   # same answers: nothing to do

    def test_cleanup_takes_the_graft_off_its_trunk_and_removes_the_key(self):
        os.makedirs(os.path.dirname(graft.KEY))
        for p in (graft.KEY, graft.KEY + ".pub"):
            open(p, "w").close()
        rec = {"graft": {"trunk": "hub", "name": "pc", "key": graft.KEY}}
        with mock.patch.object(graft, "remove_on_trunk") as rm, mock.patch.object(client, "sock_request",
                                                                                 mock.Mock(side_effect=OSError)), \
                mock.patch.object(cleanup, "_unit_path", lambda n: os.path.join(TMP, n + ".service")):   # not the real ~
            steps, _ = cleanup.plan(rec, False)
            labels = [l for l, _ in steps]
            self.assertIn("on hub: remove this computer (pc) and its tunnel key line", labels)
            for label, act in steps:
                if "hub" in label or "tunnel key" in label:
                    act()
        rm.assert_called_once_with(rec["graft"])
        self.assertFalse(os.path.exists(graft.KEY) or os.path.exists(graft.KEY + ".pub"))



class TestUpdate(unittest.TestCase):
    """`grovy update` on a throwaway clone of a throwaway upstream: fast-forward only, checked, restart mocked."""

    def g(self, cwd, *args):
        return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True,
                              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()

    def commit(self, repo, name, text="x"):
        with open(os.path.join(repo, name), "w") as f:
            f.write(text)
        self.g(repo, "add", name)
        self.g(repo, "commit", "-q", "-m", f"add {name}")

    def setUp(self):
        root = tempfile.mkdtemp(dir=TMP)
        self.up, self.work, self.here = (os.path.join(root, x) for x in ("up.git", "work", "here"))
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.up], check=True)
        subprocess.run(["git", "clone", "-q", self.up, self.work], check=True, capture_output=True)
        self.commit(self.work, "a")
        self.g(self.work, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", self.up, self.here], check=True, capture_output=True)
        self.restarted = []
        for p in (mock.patch.object(core, "HERE", self.here),
                  mock.patch.object(update, "imports_ok", lambda: (True, "")),
                  mock.patch.object(update, "plan_restart",
                                    lambda: ([("restart the grovy service", lambda: self.restarted.append(1))], None)),
                  mock.patch.object(update, "_wait_daemon", lambda seconds=15: True),
                  mock.patch("sys.stdout", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)

    def run_update(self, *args):
        try:
            return grovy.main(["update", *args])
        except SystemExit as e:
            return e.code

    def head(self):
        return self.g(self.here, "rev-parse", "HEAD")

    def test_up_to_date_does_nothing(self):
        self.assertEqual(self.run_update("-y"), 0)
        self.assertEqual(self.restarted, [])

    def test_fast_forwards_then_restarts(self):
        self.commit(self.work, "b")
        self.g(self.work, "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.run_update("--check"), 0)          # --check: shows, changes nothing
        self.assertFalse(os.path.exists(os.path.join(self.here, "b")))
        self.assertEqual(self.run_update("-y"), 0)
        self.assertTrue(os.path.exists(os.path.join(self.here, "b")))
        self.assertEqual(self.restarted, [1])

    def test_new_code_that_doesnt_load_is_undone(self):
        before = self.head()
        self.commit(self.work, "b")
        self.g(self.work, "push", "-q", "origin", "HEAD:main")
        with mock.patch.object(update, "imports_ok", lambda: (False, "SyntaxError: boom")):
            self.assertEqual(self.run_update("-y"), 1)
        self.assertEqual(self.head(), before)
        self.assertFalse(os.path.exists(os.path.join(self.here, "b")))
        self.assertEqual(self.restarted, [])                    # nothing restarted onto broken code

    def test_refuses_local_changes_and_own_commits(self):
        self.commit(self.work, "b")
        self.g(self.work, "push", "-q", "origin", "HEAD:main")
        with open(os.path.join(self.here, "a"), "w") as f:
            f.write("edited")
        before = self.head()
        self.assertEqual(self.run_update("-y"), 1)              # uncommitted change to a tracked file
        self.g(self.here, "commit", "-q", "-am", "mine")
        mine = self.head()
        self.assertEqual(self.run_update("-y"), 1)              # diverged: no merge, no rebase
        self.assertEqual(self.head(), mine)
        self.assertNotEqual(mine, before)

    def test_without_a_terminal_or_yes_nothing_changes(self):
        self.commit(self.work, "b")
        self.g(self.work, "push", "-q", "origin", "HEAD:main")
        with mock.patch.object(tui, "interactive", lambda: False):
            self.assertEqual(self.run_update(), 2)
        self.assertFalse(os.path.exists(os.path.join(self.here, "b")))

    def test_the_daemon_pane_is_found_by_its_pid(self):
        out = "%1\t111\tbash\n%7\t4242\tbash -lc \"exec python3 /x/grovy serve\"\n"
        with mock.patch.object(update.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, "")):
            self.assertEqual(update.daemon_pane(4242), ("%7", ["bash", "-lc", "exec python3 /x/grovy serve"]))
            self.assertIsNone(update.daemon_pane(999))
            self.assertIsNone(update.daemon_pane(None))

    def test_a_respawned_pane_runs_the_same_command(self):
        """Regression: tmux shows a pane's start command shell-quoted; passed back to respawn-pane as one string, a
        pane started from one string ran a program named after the whole line, died, and took the daemon's tmux
        session with it. Real tmux, private server: both ways a pane can have been started."""
        mark = os.path.join(TMP, f"respawned-{os.getpid()}")
        for n, how in enumerate((["sh -c \"echo one >> " + mark + "; exec sleep 60\""],     # one string (a shell runs it)
                                 ["sh", "-c", "echo two >> " + mark + "; exec sleep 60"])):   # an argument array
            sock = f"grovy-respawn-{os.getpid()}-{n}"   # one server each: a new one started while the last is exiting fails
            self.addCleanup(subprocess.run, ["tmux", "-L", sock, "kill-server"], capture_output=True)
            subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "d", *how], check=True)

            def ran(k):   # the pane's command has run k times in all (it starts asynchronously: never a fixed sleep)
                for _ in range(100):
                    if os.path.exists(mark):
                        with open(mark) as f:
                            if len(f.read().split()) >= k:
                                return
                    time.sleep(0.1)
                self.fail(f"the pane's command didn't run (wanted {k} runs in all, with {how})")
            ran(2 * n + 1)
            pid = subprocess.run(["tmux", "-L", sock, "list-panes", "-t", "=d:", "-F", "#{pane_pid}"],
                                 capture_output=True, text=True).stdout.strip()
            real = subprocess.run
            with mock.patch.object(update.subprocess, "run",
                                   lambda argv, **k: real(argv[:1] + ["-L", sock] + argv[1:], **k)):
                target, argv = update.daemon_pane(int(pid))
                update._run(["tmux", "respawn-pane", "-k", "-t", target, *argv])
            ran(2 * n + 2)
            alive = subprocess.run(["tmux", "-L", sock, "has-session", "-t", "=d"], capture_output=True).returncode
            self.assertEqual(alive, 0, f"the pane died after respawning {how}")
            subprocess.run(["tmux", "-L", sock, "kill-session", "-t", "=d"], capture_output=True)
        self.assertEqual(open(mark).read().split(), ["one", "one", "two", "two"])



class TestSetupAndCustomCss(unittest.TestCase):
    def test_service_unit(self):
        u = install.service_unit("100.1.2.3", 7333, path="/a:/b:/a:/x%y")
        self.assertIn("KillMode=process", u)              # restarting the daemon must not kill tmux
        self.assertIn("Environment=GROVY_BIND=100.1.2.3", u)
        self.assertIn('Environment="PATH=/a:/b:/x%%y"\n', u)  # de-duplicated, % escaped, quoted for systemd
        self.assertIn(os.path.join(core.HERE, "grovy") + " serve", u)

    def test_pick_port_prompts_and_avoids_a_taken_port(self):
        """Interactively, setup asks for a port and steers off one another program (e.g. another user's grovy
        bound to 0.0.0.0) already holds, suggesting a free one; our own daemon's port is never flagged."""
        import socket
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen()
        self.addCleanup(s.close)
        busy = s.getsockname()[1]
        self.assertTrue(install._port_busy("127.0.0.1", busy))
        free = install._free_port("127.0.0.1", busy + 1)
        self.assertFalse(install._port_busy("127.0.0.1", free))

        tty = mock.patch.object(tui, "interactive", lambda: True)
        quiet = redirect_stdout(io.StringIO())
        ask = lambda bind, own=None: setupflow.ask_port(bind, {"port": free}, own)  # noqa: E731
        # a plain, free answer is honoured (surrounding spaces stripped)
        with tty, quiet, mock.patch("builtins.input", side_effect=[f" {free} "]):
            self.assertEqual(ask("127.0.0.1"), free)
        # a taken port is refused; pressing enter takes the suggested free port
        with tty, quiet, mock.patch("builtins.input", side_effect=[str(busy), ""]):
            self.assertEqual(ask("127.0.0.1"), free)
        # typing the taken port again uses it anyway (consent is in-session only, like --port)
        with tty, quiet, mock.patch("builtins.input", side_effect=[str(busy), str(busy)]):
            self.assertEqual(ask("127.0.0.1"), busy)
        # garbage is re-asked
        with tty, quiet, mock.patch("builtins.input", side_effect=["nope", str(free)]):
            self.assertEqual(ask("127.0.0.1"), free)
        # our own already-running daemon's port is not treated as a conflict
        with tty, quiet, mock.patch("builtins.input", side_effect=[str(busy)]):
            self.assertEqual(ask("127.0.0.1", busy), busy)
        # a port that was ours but is now taken is steered off before asking
        with tty, quiet, mock.patch("builtins.input", side_effect=[""]):
            self.assertNotEqual(setupflow.ask_port("127.0.0.1", {"port": busy}, None), busy)
        # non-interactive: no prompt, env/default port
        with mock.patch.object(tui, "interactive", lambda: False), mock.patch.dict(os.environ, {"GROVY_PORT": "7340"}):
            self.assertEqual(setupflow.ask_port("127.0.0.1", {}, None), 7340)

    def test_dry_run_changes_nothing(self):
        home = tempfile.mkdtemp(dir=TMP)
        env = {"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, "cfg"), "PATH": "/usr/bin:/bin"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(shutil, "which", lambda x: "/bin/true"), \
                mock.patch.object(client, "sock_request", mock.Mock(side_effect=OSError)), redirect_stdout(out):
            rc = grovy.main(["setup", "--dry-run", "--bind", "0.0.0.0", "--no-service"])
        self.assertEqual(rc, 0)
        self.assertIn("link ~/.local/bin/grovy", out.getvalue())
        self.assertEqual(os.listdir(home), [])

    def test_setup_finishes_with_the_phone_qr(self):
        """It ends by rendering a QR code of the login link (not the long URL), then keeps going without a
        NameError (the custom.css path variable was once gone right after printing the link)."""
        home = tempfile.mkdtemp(dir=TMP)
        env = {"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, "cfg"), "PATH": "/usr/bin:/bin"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(shutil, "which", lambda x: "/bin/true"), \
                mock.patch.object(client, "sock_request",
                                  lambda *a, **k: {"url": "http://10.0.0.5:7333"}), redirect_stdout(out):
            rc = grovy.main(["setup", "-y", "--bind", "10.0.0.5", "--no-service"])
        self.assertEqual(rc, 0)
        self.assertIn("Scan it, or open the link, once on each device", out.getvalue())
        self.assertIn("▀", out.getvalue())                       # the half-block the QR is drawn with
        self.assertIn("http://10.0.0.5:7333/?token=", out.getvalue())  # and the link, for a device without a camera
        self.assertIn("~/cfg/grovy", out.getvalue())
        self.assertLessEqual({"custom.css", "custom.js"}, set(os.listdir(os.path.join(home, "cfg", "grovy"))))

    def test_config_dir_changes_the_fingerprint_only_when_set(self):
        base = claude.session_fingerprint("fp")
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": "/somewhere"}):
            old = claude.session_fingerprint("fp")
            self.assertNotEqual(old, base)
        with mock.patch.dict(os.environ, {"GROVY_HOME": "/somewhere"}):   # the new name: same folder, same fingerprint
            self.assertEqual(claude.session_fingerprint("fp"), old)
        self.assertEqual(claude.session_fingerprint("fp"), base)

    def test_instructions_change_an_sdk_fingerprint_only(self):
        """An SDK session gets instructions.md as --append-system-prompt at start: editing it makes the session outdated.
        (A TUI session reads it at each SessionStart.)"""
        sdk, tui_ = claude.session_fingerprint("fp", "sdk"), claude.session_fingerprint("fp")
        with mock.patch.object(claude, "user_instructions", lambda: "be brief"):
            self.assertNotEqual(claude.session_fingerprint("fp", "sdk"), sdk)
            self.assertEqual(claude.session_fingerprint("fp"), tui_)

    def test_grovy_home_names_the_config_folder(self):
        with mock.patch.dict(os.environ, {"GROVY_HOME": "/h", "GROVY_CONFIG_DIR": "/c"}):
            self.assertEqual(core.config_dir(), "/h")        # the new name wins
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": "/c"}):
            self.assertEqual(core.config_dir(), "/c")        # the old one still works
        self.assertEqual(core.config_dir(), os.path.join(os.environ["XDG_CONFIG_HOME"], "grovy"))

    def test_custom_css_is_served_and_reloaded(self):
        d = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": d}):
            base, csp = grovyd.load_index()
            with open(os.path.join(d, "custom.css"), "w") as f:
                f.write(":root { --user:#123456; }")
            html, csp2 = grovyd.load_index()
            self.assertIn(b'<style id="custom-css">\n:root { --user:#123456; }', html)
            self.assertLess(html.index(b"</style>"), html.index(b"custom-css"))   # after the built-in styles
            self.assertEqual(csp, csp2)                                         # scripts (and hashes) unchanged
            with open(os.path.join(d, "custom.css"), "w") as f:
                f.write("/* no <script> tags here */ body{}")
            self.assertEqual(grovyd.load_index()[1], csp)   # grovy's script keeps its hash (it broke the page)
            with open(os.path.join(d, "custom.css"), "w") as f:
                f.write("a{}</style><script>alert(1)</script>")
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(grovyd.load_index()[0], base)                  # can't close the style block
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
            srv.index_mtime = None
            with open(os.path.join(d, "custom.css"), "w") as f:
                f.write("b{color:red}")
            srv.refresh_index()
            self.assertIn(b"b{color:red}", srv.index)
            with open(os.path.join(d, "custom.css"), "w") as f:
                f.write("b{color:blue}")
            os.utime(os.path.join(d, "custom.css"), ns=(1, 1))
            srv.refresh_index()
            self.assertIn(b"b{color:blue}", srv.index)                          # hot reload, no restart

    def test_crlf_checkout_keeps_the_hash(self):
        """Second review: with index.html checked out with CR LF, grovy's own script hash didn't match the browser's."""
        import base64
        import hashlib
        d = tempfile.mkdtemp(dir=TMP)
        page = os.path.join(d, "index.html")
        with open(page, "wb") as f:
            f.write(b"<html><script>\r\nlet a = 1;\r\n</script></html>\r\n")
        with mock.patch.object(grovyd, "INDEX_PATH", page), mock.patch.object(grovyd, "EXTENSIONS_DIR", d):
            html, csp = grovyd.load_index()
        self.assertNotIn(b"\r", html)
        self.assertIn(base64.b64encode(hashlib.sha256(b"\nlet a = 1;\n").digest()).decode(), csp)

    def test_builtin_extensions_come_before_custom_js(self):
        import base64
        import hashlib
        cfg, exts = tempfile.mkdtemp(dir=TMP), tempfile.mkdtemp(dir=TMP)
        for name, code in (("b.js", "grovy.extension('b', g => 0);"), ("a.js", "grovy.extension('a', g => 0);"),
                           ("notes.txt", "not a script")):
            with open(os.path.join(exts, name), "w") as f:
                f.write(code)
        with open(os.path.join(cfg, "custom.js"), "w") as f:
            f.write("grovy.disable('a');")
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": cfg}), mock.patch.object(grovyd, "EXTENSIONS_DIR", exts):
            html, csp = grovyd.load_index()
            order = [html.index(x) for x in (b"DOMContentLoaded", b"extension('a'", b"extension('b'", b"disable('a')")]
            self.assertEqual(order, sorted(order))                  # grovy, built-ins by name, then the user's file
            self.assertNotIn(b"not a script", html)
            for block in (b"\ngrovy.extension('a', g => 0);\n", b"\ngrovy.disable('a');\n"):
                self.assertIn(base64.b64encode(hashlib.sha256(block).digest()).decode(), csp)
            self.assertEqual(csp.count("sha256-"), 4)
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
            srv.index_mtime = None
            srv.refresh_index()
            with open(os.path.join(exts, "a.js"), "w") as f:
                f.write("grovy.extension('a', g => 1); // edited")
            os.utime(os.path.join(exts, "a.js"), ns=(1, 1))
            srv.refresh_index()
            self.assertIn(b"// edited", srv.index)                  # reloaded without a restart
            with open(os.path.join(exts, "a.js"), "w") as f:
                f.write("x = '</script>';")
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertNotIn(b"x = '", grovyd.load_index()[0])  # same rules as custom.js
        self.assertTrue(os.path.exists(os.path.join(ROOT, "extensions", "context-bar.js")))
        self.assertIn(b'grovy.extension("context-bar"', grovyd.load_index()[0])   # the real one ships and loads

    def test_every_built_in_extension_is_inlined(self):
        """The page loader drops an extension whose source holds text that could end its <script> early (an HTML comment
        opener, a closing script tag) and only logs it: the whole feature silently vanishes. Each file must load."""
        names = [os.path.basename(p) for p in grovyd.builtin_extensions()]
        self.assertGreater(len(names), 10)
        for path in grovyd.builtin_extensions():
            self.assertTrue(appearance.page_file(path, appearance.CUSTOM["custom.js"]), f"{os.path.basename(path)} is refused by the page loader")
        page = grovyd.load_index()[0]
        for path in grovyd.builtin_extensions():
            with open(path, encoding="utf-8") as f:
                src = f.read()
            m = re.search(r'grovy\.extension\("([\w.-]+)"', src)
            if m:
                self.assertIn(b'grovy.extension("' + m.group(1).encode() + b'"', page, f"{m.group(1)} missing from the page")

    def test_custom_js_is_served_hashed_and_reloaded(self):
        import base64
        import hashlib
        d = tempfile.mkdtemp(dir=TMP)
        js = os.path.join(d, "custom.js")
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": d}):
            base, csp = grovyd.load_index()
            with open(js, "w") as f:
                f.write('grovy.menu("Hi", () => grovy.say("hi"));')
            html, csp2 = grovyd.load_index()
            block = b'\ngrovy.menu("Hi", () => grovy.say("hi"));\n'
            self.assertIn(b"<script>" + block + b"</script>", html)
            self.assertLess(html.index(b"DOMContentLoaded"), html.index(block))   # after grovy's own script
            self.assertTrue(html.endswith(base[base.rindex(b"</script>") + 9:]))  # and nothing else moved
            h = "'sha256-%s'" % base64.b64encode(hashlib.sha256(block).digest()).decode()
            self.assertNotIn(h, csp)
            self.assertIn(h, csp2)                                                # allowed by its hash, nothing looser
            self.assertEqual(csp2.replace(" " + h, ""), csp)
            for bad in ('x = "</script><script>alert(1)";', "x = 1 <!-- 2", "y = '</SCRIPT >'"):
                with open(js, "w") as f:
                    f.write(bad)
                with mock.patch("sys.stderr", io.StringIO()) as err:
                    self.assertEqual(grovyd.load_index(), (base, csp))           # refused, page unchanged
                self.assertIn("ignoring", err.getvalue())
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
            srv.index_mtime = None
            with open(js, "w") as f:
                f.write("let a = 1;")
            srv.refresh_index()
            self.assertIn(b"let a = 1;", srv.index)
            with open(js, "w") as f:
                f.write("let a = 2;")
            os.utime(js, ns=(1, 1))
            srv.refresh_index()
            self.assertIn(b"let a = 2;", srv.index)                               # hot reload, no restart
            os.unlink(js)
            srv.refresh_index()
            self.assertEqual(srv.index, base)
            with open(js, "wb") as f:                                             # saved on Windows: CR LF
                f.write(b"let a = 3;\r\nlet b = 4;\r")
            html, csp3 = grovyd.load_index()
            lf = b"\nlet a = 3;\nlet b = 4;\n\n"
            self.assertIn(b"<script>" + lf + b"</script>", html)                  # the browser hashes the LF text
            self.assertIn(base64.b64encode(hashlib.sha256(lf).digest()).decode(), csp3)
            for bad in (b"let a = '\0';", b"let a = '\xff';"):
                with open(js, "wb") as f:
                    f.write(bad)
                with mock.patch("sys.stderr", io.StringIO()):
                    self.assertEqual(grovyd.load_index(), (base, csp))
            os.unlink(js)
            os.mkfifo(js)                                                          # would block the page request
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(grovyd.load_index(), (base, csp))
            self.assertIn("not a regular file", err.getvalue())
            os.unlink(js)
            shutil.copyfile(os.path.join(ROOT, "examples", "custom.js"), js)      # what `grovy setup` installs
            self.assertIn(b"grovy.widget(type, render)", grovyd.load_index()[0])

    def test_extensions_menu_switches_are_kept_and_sent_with_the_page(self):
        """⋯ → Extensions: one list for every device, in the state dir, handed to the page before extensions start."""
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP)}):
            self.assertIn(b'<meta name="grovy-off" content="[&quot;idle&quot;]">', grovyd.load_index()[0])   # Idle starts off
            self.assertEqual(appearance.set_extension("math", False), (200, {"off": ["idle", "math"]}))
            self.assertEqual(appearance.set_extension("git", False), (200, {"off": ["git", "idle", "math"]}))
            self.assertEqual(appearance.set_extension("git", True), (200, {"off": ["idle", "math"]}))
            self.assertEqual(appearance.set_extension("math", False), (200, {"off": ["idle", "math"]}))   # twice is once
            self.assertEqual(appearance.set_extension("idle", True), (200, {"off": ["math"]}))
            html = grovyd.load_index()[0]
            self.assertIn(b'<meta name="grovy-off" content="[&quot;math&quot;]">', html)
            self.assertLess(html.index(b"grovy-off"), html.index(b"<script>"))
            for bad in ("", "../x", "a b", '"><script>', "x" * 65, None, 3):
                self.assertEqual(appearance.set_extension(bad, False)[0], 400, bad)
            self.assertEqual(appearance.set_extension("math", "no")[0], 400)
            with open(appearance.extensions_off_path(), "w") as f:   # a hand-edited file can't put markup in the page
                json.dump(["ok", '"><script>alert(1)</script>', 5], f)
            self.assertEqual(appearance.extensions_off(), ["ok"])   # idle was switched on above
            with open(appearance.extensions_off_path(), "w") as f:
                f.write("not json")
            self.assertEqual(appearance.extensions_off(), [])

    def test_theme_is_chosen_for_every_device_and_added_before_custom_css(self):
        """⋯ → Theme: kept in the state dir; the theme's CSS goes after grovy's styles and before custom.css; the
        user's own themes are listed too, and one with a built-in's name replaces it."""
        cfg = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CONFIG_DIR": cfg}):
            base, csp = grovyd.load_index()
            self.assertNotIn(b"theme-css", base)                                   # the default look: no theme
            self.assertIn(b'<meta name="grovy-theme" content="{&quot;theme&quot;: null, &quot;themes&quot;: '
                          b'[&quot;nature&quot;]}">', base)                       # the built-in one ships
            self.assertEqual(appearance.set_theme("nature"), (200, {"theme": "nature"}))
            with open(os.path.join(cfg, "custom.css"), "w") as f:
                f.write(":root { --user:#123456; }")
            html, csp2 = grovyd.load_index()
            self.assertEqual(csp, csp2)                                             # styles don't touch script hashes
            with open(os.path.join(ROOT, "themes", "nature.css"), "rb") as f:
                self.assertIn(b'<style id="theme-css">\n' + f.read(), html)
            self.assertLess(html.index(b"</style>"), html.index(b"theme-css"))
            self.assertLess(html.index(b"theme-css"), html.index(b"custom-css"))    # custom.css keeps the last word
            os.makedirs(os.path.join(cfg, "themes"))
            for name, css in (("nature", "/* mine */"), ("dusk", ":root{--bg:#000}"), ("Bad Name", "x{}")):
                with open(os.path.join(cfg, "themes", name + ".css"), "w") as f:
                    f.write(css)
            self.assertEqual(appearance.themes(), ["dusk", "nature"])
            self.assertIn(b'<style id="theme-css">\n/* mine */', grovyd.load_index()[0])   # the user's replaces it
            for bad in ("nope", "../custom", "", 3, "Bad Name"):
                self.assertEqual(appearance.set_theme(bad)[0], 400, bad)
            self.assertEqual(appearance.current_theme(), "nature")
            with open(os.path.join(cfg, "themes", "dusk.css"), "w") as f:
                f.write("a{}</style><script>alert(1)</script>")
            self.assertEqual(appearance.set_theme("dusk")[0], 200)
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertNotIn(b"theme-css", grovyd.load_index()[0])           # can't close the style block
            os.unlink(os.path.join(cfg, "themes", "dusk.css"))
            self.assertNotIn(b"theme-css", grovyd.load_index()[0])                # gone: the default look
            self.assertEqual(appearance.set_theme(None), (200, {"theme": None}))
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)                    # the page follows without a restart:
            srv.index_mtime = None
            srv.refresh_index()
            self.assertNotIn(b"theme-css", srv.index)
            appearance.set_theme("nature")                                         # a new choice
            srv.refresh_index()
            self.assertIn(b'<style id="theme-css">\n/* mine */', srv.index)
            with open(os.path.join(cfg, "themes", "nature.css"), "w") as f:       # an edited theme
                f.write("/* mine, edited */")
            srv.refresh_index()
            self.assertIn(b"/* mine, edited */", srv.index)
            os.unlink(os.path.join(cfg, "themes", "nature.css"))                  # removed: the built-in is back
            srv.refresh_index()
            self.assertIn(b"--title-font", srv.index)
            appearance.set_theme(None)
            with open(appearance.theme_path(), "w") as f:                          # a hand-edited file
                json.dump({"theme": '"><script>'}, f)
            self.assertIsNone(appearance.current_theme())
            with open(appearance.theme_path(), "w") as f:
                f.write("[1]")
            self.assertIsNone(appearance.current_theme())

    def test_a_wrong_grain_value_only_loses_the_texture(self):
        """Review: `background:var(--grain) var(--bg)` is invalid at computed time when a theme sets --grain to a colour,
        and the header, composer and panels went transparent. The texture and the colour are set apart."""
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            css = re.search(r"<style>(.*?)</style>", f.read(), re.S).group(1)
        self.assertNotRegex(css, r"background:[^;]*var\(--grain\)")
        self.assertIn("background-image:var(--grain)", css)

    def test_session_names_stay_on_one_line(self):
        """Review: the badge and time are centred on the name; a long name wrapped onto two lines and they floated
        between the lines. A name is one line, cut with an ellipsis (as in the sidebar)."""
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            css = re.search(r"<style>(.*?)</style>", f.read(), re.S).group(1)
        rule = re.search(r"(?m)^\.sess \.name \{([^}]*)\}", css).group(1)
        self.assertIn("white-space:nowrap", rule)

    def test_theme_saves_from_two_requests_at_once_both_succeed(self):
        """Review: set_theme wrote without a lock; atomic_write_json's temp file is per process, so two requests at
        once (a double tap, two devices) shared it: one got FileNotFoundError, a 500."""
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP)}):
            codes = []
            def hammer():
                for _ in range(150):
                    codes.append(appearance.set_theme(random.choice(["nature", None]))[0])
            threads = [threading.Thread(target=hammer) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(set(codes), {200})
            self.assertIn(appearance.current_theme(), ("nature", None))

    def test_page_follows_a_theme_change_within_one_clock_tick(self):
        """Review: the reload check compared mtime and size only; two names of the same length saved within one
        mtime tick looked like no change, and the page kept the old theme."""
        cfg = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CONFIG_DIR": cfg}):
            os.makedirs(os.path.join(cfg, "themes"))
            for name in ("dusk", "dawn"):
                with open(os.path.join(cfg, "themes", name + ".css"), "w") as f:
                    f.write(f"/* {name} */")
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
            srv.index_mtime = None
            appearance.set_theme("dusk")
            st = os.stat(appearance.theme_path())
            srv.refresh_index()
            self.assertIn(b"/* dusk */", srv.index)
            appearance.set_theme("dawn")
            os.utime(appearance.theme_path(), ns=(st.st_atime_ns, st.st_mtime_ns))   # the same tick, the same size
            srv.refresh_index()
            self.assertIn(b"/* dawn */", srv.index)

    def test_an_empty_user_theme_blanks_the_built_in(self):
        """Second review: the fallback for a broken user theme also caught an empty file, written to blank one."""
        cfg = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_CONFIG_DIR": cfg}):
            os.makedirs(os.path.join(cfg, "themes"))
            open(os.path.join(cfg, "themes", "nature.css"), "w").close()
            self.assertEqual(appearance.theme_css("nature"), b"")

    def test_page_follows_index_html_replaced_within_one_clock_tick(self):
        """Second review: index.html itself was compared by mtime only; a checkout replacing it within one tick
        kept the old page."""
        d = tempfile.mkdtemp(dir=TMP)
        path = os.path.join(d, "index.html")
        with open(os.path.join(ROOT, "index.html"), "rb") as f:
            src = f.read()
        with open(path, "wb") as f:
            f.write(src)
        with mock.patch.object(grovyd, "INDEX_PATH", path), \
                mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP)}):
            srv = grovyd.HttpServer.__new__(grovyd.HttpServer)
            srv.index_mtime = None
            srv.refresh_index()
            st = os.stat(path)
            new = src.replace(b"<title>", b"<title>X", 1)
            with open(path + ".new", "wb") as f:
                f.write(new)
            os.replace(path + ".new", path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            srv.refresh_index()
            self.assertIn(b"<title>X", srv.index)

    def test_a_broken_user_theme_falls_back_to_the_built_in(self):
        """Review: a dangling link (or a refused file) named like a built-in theme hid the built-in: the default look."""
        cfg = tempfile.mkdtemp(dir=TMP)
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CONFIG_DIR": cfg}):
            os.makedirs(os.path.join(cfg, "themes"))
            os.symlink(os.path.join(cfg, "nowhere.css"), os.path.join(cfg, "themes", "nature.css"))
            self.assertIn(b"--title-font", appearance.theme_css("nature"))

    def test_page_sizes_boxes_with_their_padding(self):
        """The themes rework dropped `* { box-sizing:border-box }` with the colour block above it: every width:100%
        with padding then overflowed, and the phone scrolled sideways."""
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            css = re.search(r"<style>(.*?)</style>", f.read(), re.S).group(1)
        self.assertRegex(css, r"(?m)^\* \{ box-sizing:border-box;")

    def test_every_builtin_extension_says_what_it_is(self):
        for f in grovyd.builtin_extensions():
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            if "grovy.extension(" not in src:
                continue   # a vendored library inlined like the rest (e.g. prism.js), not a grovy.extension
            self.assertRegex(src, r'\}, \{about: "[^"]+"\}\);\s*$', f)

    def test_builtin_widgets_cover_the_guide(self):
        # Every type Claude is told about is drawn by extensions/widgets.js, which the page loads.
        with open(os.path.join(ROOT, "extensions", "widgets.js")) as f:
            js = f.read()
        self.assertIn(js.strip().encode(), grovyd.load_index()[0])
        told = set(re.findall(r'^- (\w+): ', claude.WIDGET_GUIDE, re.M))
        drawn = set(re.findall(r"^    (\w+)\(s(?:, live)?\) \{", js, re.M))
        self.assertGreaterEqual(told, {"chart", "stats", "progress", "checklist", "choices", "form", "image", "diagram"})
        self.assertLessEqual(told, drawn)

    def test_no_time_line_above_user_messages(self):
        # The bubble shows when it was sent: a centred "10:53" above it said the same thing twice.
        with open(os.path.join(ROOT, "index.html")) as f:
            page = f.read()
        self.assertNotIn('{class: "time"}', page)
        self.assertIn('h("span", {class: "st in"}, sent(d.sent || e.ts)', page)

    def test_log_widget_style_is_not_the_chart_legend(self):
        # Both used the class "lg": the log's box (reversed column, background) also restyled every chart legend.
        with open(os.path.join(ROOT, "extensions", "widgets.js")) as f:
            js = f.read()
        self.assertEqual(len(re.findall(r"^\.lg \{", js, re.M)), 1)
        self.assertIn('h("div", {class: "wlog"}, h("pre"', js)


if __name__ == "__main__":
    unittest.main()


class TestModel(unittest.TestCase):
    """⋯ → Model: the model grovy starts sessions with (`claude --model`), kept in the state dir."""

    def setUp(self):
        p = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": tempfile.mkdtemp(dir=TMP), "GROVY_CLAUDE": sys.executable})
        p.start()
        self.addCleanup(p.stop)

    def argv(self, extra=()):
        """The command line start_session runs claude with (tmux faked)."""
        calls = []

        def tmux(*a, check=True, **k):
            calls.append(a)
            return mock.Mock(returncode=1 if a[0] == "has-session" else 0, stdout="%1\n")
        with mock.patch.object(tmuxctl, "tmux", tmux), mock.patch.object(client, "notify_daemon", lambda *a: None):
            sessions.start_session("m1", TMP, list(extra))
        new = next(c for c in calls if c[0] == "new-session")
        return list(new[new.index("--") + 1:])

    def test_default_is_saved_and_validated(self):
        self.assertIsNone(claude.default_model())
        self.assertEqual(claude.model_info()["model"], None)
        self.assertIn("claude-opus-5-6", [c["id"] for c in claude.model_info()["choices"]])
        self.assertEqual(claude.set_default_model("claude-opus-5-5")[0], 200)
        self.assertEqual(claude.default_model(), "claude-opus-5-5")
        for bad in ("-x", "--dangerously-skip-permissions", "a b", "x;y", 5, "a" * 101):
            self.assertEqual(claude.set_default_model(bad)[0], 400, bad)
        self.assertEqual(claude.default_model(), "claude-opus-5-5")
        self.assertEqual(claude.set_default_model("claude-opus-5-5[1m]")[0], 200)   # an alias with a suffix is fine
        self.assertEqual(claude.set_default_model("")[0], 200)                       # back to Claude Code's choice
        self.assertIsNone(claude.default_model())

    def test_sessions_start_with_it_unless_they_pick_their_own(self):
        settings = claude.hook_settings("m1")
        self.assertEqual(self.argv(), [sys.executable, "--settings", settings])      # none set: claude decides
        claude.set_default_model("claude-opus-5-5")
        self.assertEqual(self.argv(["--permission-mode", "default"]),
                         [sys.executable, "--settings", settings, "--model", "claude-opus-5-5",
                          "--permission-mode", "default"])
        # Not remembered with the session's own args: a resume or Update takes whatever the default is then.
        self.assertEqual(sessions.registry()["m1"]["args"], ["--permission-mode", "default"])
        for own in (["--model", "sonnet"], ["--model=sonnet"]):
            self.assertEqual(self.argv(own), [sys.executable, "--settings", settings, *own])


class TestConfigCommand(unittest.TestCase):
    """`grovy config [MACHINE:] [KEY [VALUE]]`: parsing, printing, errors; the daemon end is the real SockHandler."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        p = mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir, "GROVY_TRUNK_ONLY": "0",
                                         "XDG_CONFIG_HOME": os.path.join(self.sdir, "cfg")})
        p.start()
        self.addCleanup(p.stop)

    def serve(self, trunk=False):
        self.sock = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.sock.store = mock.Mock()
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()
        self.addCleanup(self.sock.server_close)
        self.addCleanup(self.sock.shutdown)
        m = mock.patch.object(grovyd, "TRUNK_ONLY", trunk)
        m.start()
        self.addCleanup(m.stop)

    def run_cmd(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            try:
                code = cli.main(["config", *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_list_get_and_set(self):
        self.serve()
        code, out, _ = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertRegex(out, r"idle\.on +off +on\|off")
        self.assertRegex(out, r"idle\.minutes +30 +1-1440")
        self.assertIn("model.default", out)
        self.assertIn("read-only", out)
        self.assertIn("terminal: no", out)
        self.assertEqual(self.run_cmd("idle.minutes")[:2], (0, "30\n"))
        code, out, _ = self.run_cmd("idle.minutes", "45")
        self.assertEqual(code, 0)
        self.assertIn("idle.minutes = 45", out)
        self.assertEqual(self.run_cmd("idle.minutes")[1], "45\n")
        self.assertEqual(self.run_cmd("idle.on", "On")[0], 0)   # the type decides how it is read
        self.assertEqual(self.run_cmd("idle.on")[1], "on\n")
        self.assertEqual(self.run_cmd("idle.on", "off")[0], 0)

    def test_errors(self):
        self.serve()
        for args, text in ((("nope",), "not a setting"), (("terminal",), "read-only"), (("idle.minutes", "0"), "1 to 1440"),
                           (("idle.minutes", "x"), "whole number"), (("idle.minutes", "4_5"), "whole number"),
                           (("idle.on", "maybe"), "on or off"),
                           (("a", "b", "c"), "usage")):
            code, out, err = self.run_cmd(*args)
            self.assertEqual((code, out), (1, ""), args)
            self.assertIn(text, err, args)
        self.assertEqual(self.run_cmd("idle.minutes")[1], "30\n")   # nothing was changed

    def test_a_gateway_answers_too_with_nothing_of_its_own(self):
        self.serve(trunk=True)
        code, out, _ = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertIn("no settings", out)
        self.assertEqual(self.run_cmd("idle.on", "on")[0], 1)

    def test_no_daemon(self):
        code, out, err = self.run_cmd()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("daemon isn't running", err)

    def test_an_unknown_machine(self):
        for args in (("nope:",), ("nope:idle.minutes",), ("nope:idle.minutes", "45")):   # MACHINE:KEY as MACHINE:NAME
            code, _, err = self.run_cmd(*args)
            self.assertEqual(code, 1, args)
            self.assertIn("no machine named 'nope'", err, args)

    def test_it_is_in_the_completion(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.dict(os.environ, {"GROVY_WORDBREAKS": ":"}):
            cli.main(["__complete", "grovy conf"])
        self.assertEqual(out.getvalue().split(), ["config"])


class TestNewBackend(unittest.TestCase):
    """`grovy new`: an SDK session unless --tui; an SDK session in an untrusted folder only with the user's say-so."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.proj = os.path.join(self.home, "proj")
        os.makedirs(os.path.join(self.proj, ".git"))
        env = mock.patch.dict(os.environ, {"HOME": self.home, "CLAUDE_CONFIG_DIR": ""})   # Claude's default: ~/.claude.json
        env.start()
        self.addCleanup(env.stop)
        self.started = []
        for p in (mock.patch.object(sessions, "start_session", lambda *a, **k: self.started.append(("start", a[0], a[3] if len(a) > 3 else k.get("kind")))),
                  mock.patch.object(sessions, "check_started", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def trust(self, on=True):
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"other": 1, "projects": {os.path.realpath(self.proj): {"hasTrustDialogAccepted": on}}}, f)

    def run_new(self, *argv, tty=False, answer="n"):
        with mock.patch.object(cli, "_stdin_tty", lambda: tty), mock.patch.object(tui, "confirm", lambda *a, **k: answer == "y"), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            try:
                return cli.main(["new", *argv]), None
            except SystemExit as e:
                return e.code, None

    def test_default_is_sdk_and_tui_is_a_flag_before_or_after_the_folder(self):
        self.trust()
        for argv, want in ((["a", self.proj], "sdk"), (["--tui", "a", self.proj], "tui"), (["a", self.proj, "--tui"], "tui"),
                           (["--sdk", "a", self.proj], "sdk"), (["a", self.proj, "--", "--model", "haiku"], "sdk")):
            self.started.clear()
            self.assertEqual(self.run_new(*argv)[0], 0, argv)
            self.assertEqual(self.started, [("start", "a", want)], argv)
        self.assertEqual(self.run_new("--tui", "--sdk", "a", self.proj)[0], 1)

    def test_flags_are_not_handed_to_claude(self):
        self.trust()
        with mock.patch.object(sessions, "start_session") as start:
            self.run_new("a", self.proj, "--tui", "--", "--model", "haiku")
        self.assertEqual(start.call_args.args[2], ["--model", "haiku"])

    def test_an_untrusted_folder_needs_a_yes_for_an_sdk_session(self):
        """Regression-by-design: headless claude has no trust dialog, so without this an SDK session would run the
        folder's hooks and MCP servers unasked. Consent applies to that one start only."""
        self.assertEqual(self.run_new("a", self.proj)[0], 1)                   # no terminal, no --trust: refused
        self.assertEqual(self.run_new("a", self.proj, tty=True, answer="n")[0], 1)   # asked, said no
        self.assertEqual(self.started, [])
        self.assertFalse(projects.folder_trusted(self.proj))
        self.assertEqual(self.run_new("a", self.proj, tty=True, answer="y")[0], 0)
        self.assertEqual(self.started, [("start", "a", "sdk")])
        self.assertTrue(projects.folder_trusted(self.proj))                    # recorded, as accepting the dialog does

    def test_a_quoted_tilde_path_is_checked_for_trust_as_started(self):
        """`grovy new a '~/proj'` (no shell expansion): the check looked at the literal path, found no folder, and let an
        untrusted one start; start_session resolves it. One normalised path is used for the check, the trust and the start."""
        self.assertEqual(self.run_new("a", "~/proj")[0], 1)    # untrusted, no terminal, no --trust: refused
        self.assertEqual(self.started, [])
        self.assertFalse(projects.folder_trusted(self.proj))
        paths = []
        with mock.patch.object(sessions, "start_session", lambda name, path, *a, **k: paths.append(path)):
            self.assertEqual(self.run_new("--trust", "a", "~/proj")[0], 0)
        self.assertEqual(paths, [os.path.realpath(self.proj)])
        self.assertTrue(projects.folder_trusted(self.proj))

    def test_trust_is_recorded_before_the_runner_starts(self):
        """claude rewrites ~/.claude.json at start-up: the write must not race it. (A refused start leaves the trust.)"""
        seen = []
        with mock.patch.object(sessions, "start_session", lambda *a, **k: seen.append(projects.folder_trusted(self.proj))):
            self.assertEqual(self.run_new("--trust", "a", self.proj)[0], 0)
        self.assertEqual(seen, [True])

    def test_trust_flag_and_the_terminal_dialog(self):
        self.assertEqual(self.run_new("--trust", "a", self.proj)[0], 0)
        self.assertTrue(projects.folder_trusted(self.proj))
        self.trust(False)
        self.started.clear()
        self.assertEqual(self.run_new("--tui", "a", self.proj)[0], 0)           # a terminal session shows its own dialog
        self.assertEqual(self.started, [("start", "a", "tui")])
        self.assertFalse(projects.folder_trusted(self.proj))

    def test_trust_folder_keeps_the_rest_of_the_file_and_trusts_the_repo_root(self):
        self.trust(False)
        sub = os.path.join(self.proj, "src")
        os.makedirs(sub)
        projects.trust_folder(sub)
        with open(os.path.join(self.home, ".claude.json")) as f:
            data = json.load(f)
        self.assertEqual(data["other"], 1)
        self.assertEqual(list(data["projects"]), [os.path.realpath(self.proj)])   # a repo is its own boundary
        self.assertTrue(data["projects"][os.path.realpath(self.proj)]["hasTrustDialogAccepted"])
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            f.write("{broken")
        self.assertRaises(RuntimeError, projects.trust_folder, self.proj)         # never overwrites what it can't read
        with open(os.path.join(self.home, ".claude.json")) as f:
            self.assertEqual(f.read(), "{broken")
