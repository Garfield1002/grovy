"""The shell's frontends (grovylib/repl.py, grovylib/cmdcli.py, help, completion) as a person meets them: what the
hands-on review of the shell hit (broken pipes, quoting, help, handles, errors), through the socket and the CLI."""
from _base import *  # noqa: F401,F403
from _base import StoreCase, slow  # noqa: F401

from grovylib import cli, cmdcli, cmdclient, completion, helptopics, render, repl, schema, twig  # noqa: E402
from test_files import SockCase  # noqa: E402

GROVY = os.path.join(ROOT, "grovy.py")


def captured(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
        code = fn(*a, **kw)
    return code, out.getvalue(), err.getvalue()


class ShellCase(SockCase):
    def cli(self, *args, **kw):
        return subprocess.run([sys.executable, GROVY, *args], capture_output=True, text=True, timeout=30,
                              env=dict(os.environ), **kw)

    def big_stream(self, n=4 << 20):
        p = os.path.join(self.d, "huge")
        with open(p, "wb") as f:
            f.write(b"y" * n)
        return cmdclient.call("stream.new", {"path": p})["id"]


class TestPipesAndStreams(ShellCase):
    def test_a_pipe_closed_early_is_quiet(self):
        sid = self.big_stream()
        p = subprocess.Popen([sys.executable, GROVY, "stream", "get", sid], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=dict(os.environ))
        self.assertEqual(p.stdout.read(10), b"y" * 10)
        p.stdout.close()   # `| head -c 10`
        err = p.stderr.read().decode()
        p.stderr.close()
        self.assertEqual(p.wait(20), 141)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("BrokenPipe", err)

    def test_the_repl_stops_at_a_closed_pipe(self):
        class Closed(io.StringIO):
            def write(self, s):
                raise BrokenPipeError(32, "Broken pipe")
        r = repl.Repl(out=Closed(), err=io.StringIO())
        with self.assertRaises(BrokenPipeError):
            r.line("1 + 1")   # never "internal error" on every line that follows

    def test_stream_get_takes_what_its_help_lists(self):
        sid = self.big_stream(100)
        r = self.cli("stream", "get", "--stream", sid, "--from", "10", "--max", "5")
        self.assertEqual((r.returncode, r.stdout), (0, "yyyyy"), r.stderr)
        r = self.cli("stream", "get", sid, "--json")
        got = json.loads(r.stdout)
        self.assertEqual((got["size"], got["state"]), (100, "closed"))
        r = self.cli("stream", "get", sid, "--wait", "0.1", "--max", "3", "--json")
        self.assertEqual(base64.b64decode(json.loads(r.stdout)["data"]), b"yyy")
        r = self.cli("stream", "get")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("grovy: grovy", r.stderr)
        r = self.cli("stream", "get", "--json")
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "invalid")


class TestHandlesWhereIdsAreTaken(ShellCase):
    def test_a_promise_handle_from_the_repl(self):
        src = os.path.join(self.d, "a.txt")
        code, out, err = self.repl(f"transfer new {src} {self.d}/copy.txt\n"
                                   "promise get $1.result --wait 10\n"
                                   "$1.result\n", as_json=True)
        self.assertEqual((code, err), (0, ""), out)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[1]["state"], "resolved")
        pid = lines[2]["$promise"]
        self.assertIn(pid, repl.compact(lines[2]))   # the whole id is shown: it is what you type
        code, out, err = self.repl(f"promise get {pid}\n", as_json=True)
        self.assertEqual(json.loads(out)["state"], "resolved", err)

    def test_the_cli_takes_a_handle_as_json(self):
        desc = {"name": "promise.get", "args": {"type": "object", "properties": {"promise": {"$ref": "grovy:promise"},
                                                                               "path": {"$ref": "grovy:path"}}},
                "positional": ["promise"]}
        args, _ = cmdcli.parse_args(desc, ['{"$promise": "ab12"}', "--path", '{"$promise": "x"}'])
        self.assertEqual(args, {"promise": "ab12", "path": '{"$promise": "x"}'})   # a path is a path


class TestHelpAndErrors(ShellCase):
    def test_enum_values_are_shown_as_typed(self):
        d = {"name": "x.new", "args": {"type": "object", "properties": {"on_conflict": {"enum": ["fail", "skip"]}}}}
        self.assertIn("--on_conflict fail|skip", cmdcli._usage(d))
        self.assertNotIn("FAIL", cmdcli._usage(d))

    def test_a_verb_that_isnt_says_so(self):
        code, out, err = captured(cmdcli.dispatch, ["files", "lst", "."], {"ls", "help"})
        self.assertEqual(code, 3)
        self.assertIn("no command 'files.lst': did you mean files.list", err)
        self.assertNotIn("invalid choice", err)

    def test_help_twig_watch_and_older_subcommands(self):
        a = lambda *w: type("A", (), {"what": list(w), "json": False, "machine": None})()  # noqa: E731
        code, out, err = captured(cmdcli.cmd_help, a("twig"))
        self.assertEqual(code, 0)
        self.assertNotIn("no commands", out)
        for name in twig.ARITY:
            self.assertIn(name + "(", out.replace("x |> f", ""), name)   # every built-in is listed
        code, out, err = captured(cmdcli.cmd_help, a("watch"))
        self.assertIn("--count", out)
        code, out, err = captured(cmdcli.cmd_help, a("ls"))
        self.assertEqual(code, 0)
        self.assertIn("usage: grovy ls", out)

    def test_repl_help_bare_noun_and_bang_runs_a_program(self):
        # (round 2: `!PROG` runs a program, exec.new, where it used to say there is no shell escape)
        code, out, err = self.repl("help files.list\nhelp files list\nfiles\n!echo hi there\n!true\n")
        self.assertEqual(out.count("grovy files list PATH"), 2, out)
        self.assertIn("rename", out)   # `files`: its verbs
        self.assertIn("hi there", out)
        self.assertEqual(out.splitlines()[-1], "false")   # `!x` is still twig's not
        self.assertNotIn("unbound", err)
        self.assertEqual(err, "")

    def test_time_columns(self):
        lines = repl.render([{"name": "a", "ended": 1.8e9, "last_seen": 1.8e9}])
        self.assertNotIn("1800000000", lines[1])


class TestCompletion(ShellCase):
    def test_names_with_spaces_are_escaped(self):
        os.mkdir(os.path.join(self.d, "with space"))
        with open(os.path.join(self.d, "with space", "it's"), "w"):
            pass
        cands = lambda buf, text: repl._paths(text)  # noqa: E731
        d = self.d
        self.assertEqual(repl.completions(cands, f"files list {d}/wi", len(f"files list ")),
                         [f"{d}/with\\ space/"])
        buf = f"files list {d}/with\\ space/i"
        self.assertEqual(repl.completions(cands, buf, buf.rindex(" ") + 1), ["space/it\\'s"])
        buf = f"files list '{d}/with space/"
        self.assertEqual(repl.completions(cands, buf, buf.rindex(" ") + 1), ["space/it'\\''s"])
        for typed in (f"{d}/with\\ space/it\\'s", f"'{d}/with space/it'\\''s'"):   # and they read back as the name
            self.assertEqual(repl.shell_words(typed) and __import__("shlex").split(typed), [f"{d}/with space/it's"])


class TestOneRenderer(ShellCase):
    def test_format_hints_are_in_the_schema_subset(self):
        schema.check_schema({"type": "object", "properties": {"n": {"type": "integer", "format": "bytes"},
                                                              "t": {"type": ["number", "null"], "format": "time"}}})
        with self.assertRaisesRegex(ValueError, "format"):
            schema.check_schema({"type": "integer", "format": "byte"})   # a typo is a bug at start-up
        schema.validate({"type": "integer", "format": "bytes"}, 5)   # display only: never validated against

    def test_numbers_by_hint_then_by_name(self):
        ret = {"type": "object", "properties": {"n": {"type": "integer", "format": "bytes"},
                                                "d": {"type": "number", "format": "duration"},
                                                "size": {"type": "integer"}}}
        got = render.lines({"n": 1536, "d": 3725, "size": 3 << 20, "count": 7, "mtime": 1.8e9},
                           {"returns": ret})
        text = "\n".join(got)
        for want in ("n      1.5K", "d      1h02m", "size   3.0M", "count  7", "mtime  2027-01-"):
            self.assertIn(want, text)
        self.assertEqual(render.lines([1, 2], {"returns": {"type": "array", "items": {"format": "bytes"}}}),
                         ["1", "2"])
        self.assertEqual(render.human_duration(0.25), "250ms")

    def test_field_order_from_twig(self):
        for src, want in (("$1.map(e => {size: e.size, name: e.name})", ["size", "name"]),
                          ('_.map(pick(_, ["path", "mtime"]))', ["path", "mtime"]),
                          ("let x = 1; [{b: 1, a: x}]", ["b", "a"]), ('[{z: 1, "a b": 2}]', ["z", "a b"]),
                          ("[1, 2]", None)):
            self.assertEqual(render.key_order(twig.parse(src.replace("$1", "v"))[0]), want, src)
        code, out, err = self.repl(f"files list {self.d}\n$1.map(e => {{size: e.size, name: e.name}})\n")
        self.assertEqual(out.splitlines()[-5].split(), ["SIZE", "NAME"], out)

    def test_the_cli_prints_records_and_never_cuts_a_pipe(self):
        deep = os.path.join(self.d, "x" * 150)
        os.mkdir(deep)
        r = self.cli("files", "list", self.d)
        self.assertIn("x" * 150 + " ", r.stdout)   # piped: a long name whole, not "…"
        self.assertIn("4.0K", r.stdout)
        r = self.cli("files", "get", os.path.join(self.d, "big.bin"))
        self.assertRegex(r.stdout, r"(?m)^size +4\.9K$")   # a record: key  value lines, not JSON
        self.assertNotIn("{", r.stdout.split("content")[0])

    def test_watch_prints_what_the_command_prints(self):
        r = self.cli("watch", "files", "list", self.d, "--count", "1")
        self.assertRegex(r.stdout, r"^── \d\d:\d\d:\d\d\nNAME +TYPE +SIZE")
        self.assertNotIn('"version"', r.stdout)
        r = self.cli("watch", "files", "list", self.d, "--count", "1", "--json")
        self.assertEqual(json.loads(r.stdout)["result"][0]["name"], "a.txt")


class TestShellBasics(ShellCase):
    def test_cd_pwd_and_a_folder_by_default(self):
        out, err = io.StringIO(), io.StringIO()
        r = repl.Repl(out=out, err=err)
        here = os.getcwd()
        for line in (f"cd {self.d}", "pwd", "files list | len", "cd sub", "files list . | len", "cd -",
                     "files get a.txt | _.size", "cd nowhere", "cd big.bin", "cd"):
            r.line(line)
        self.assertEqual(os.getcwd(), here)   # the REPL's own folder, never the process's
        self.assertEqual(r.cwd, os.path.expanduser("~"))
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[:5], [self.d, "4", "0", self.d, "5"], out.getvalue())
        self.assertIn("no such folder", err.getvalue())
        self.assertIn("not a folder", err.getvalue())
        self.assertIsNone(cmdclient.CWD)   # set only while a line runs
        args, _ = cmdcli.parse_args({"name": "files.list", "read": True, "args": {
            "type": "object", "required": ["path"], "properties": {"path": {"$ref": "grovy:path"}}}}, [])
        self.assertEqual(args, {"path": "."})

    def test_values_inside_words(self):
        code, out, err = self.repl(f'let d = "{self.d}"\nlet n = "a"\nlet opt = "--recursive"\n'
                                   'files get ${d}/${n}.txt | _.size\n'
                                   'files get "${d}/big.bin" | _.size\n'
                                   "files get '${d}/a.txt'\n"
                                   'files get ${opt}x\n'
                                   'files get $d/a.txt\n'
                                   'files get ${len($d)}\n', as_json=False)
        self.assertEqual(out.splitlines()[-2:], ["5", "5000"], out)
        self.assertIn("${d}/a.txt: No such file", err)   # single quotes: as typed
        self.assertIn("would read as an option", err)
        self.assertIn("a value inside a word: ${name}", err)
        self.assertIn("${N}, ${name} or ${N.field}", err)

    def test_glob_now_and_the_identity(self):
        code, out, err = self.repl(f"files list {self.d} --where 'glob(_.name, \"*.bin\")' | _.map(_.name)\n"
                                   f"files list {self.d} --where '_.mtime > now - 3600' | len\n"
                                   "[3, 1].map(_ => _)\n"
                                   'bytes("1.5K")\n', as_json=True)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([json.loads(x) for x in out.splitlines()], [["big.bin"], 4, [3, 1], 1536])
        r = self.cli("files", "list", self.d, "--where", "_.mtime > now - 3600", "--json")
        self.assertEqual(len(json.loads(r.stdout)), 4, r.stderr)
        r = self.cli("twig", "now > 1700000000")
        self.assertEqual(r.stdout.strip(), "true")

    def test_hints_for_a_field_written_bare(self):
        r = self.cli("files", "list", self.d, "--where", "size > 10")
        self.assertIn("did you mean _.size?", r.stderr)
        code, out, err = self.repl(f"files list {self.d}\n$1.filter(size > 10)\n")
        self.assertIn("(a field: _.size", err)


class TestBashCompletion(ShellCase):
    def complete(self, line):
        out = io.StringIO()
        names = sorted(self.store.registry.names())
        with mock.patch("sys.stdout", out), mock.patch.object(completion, "command_names", lambda: names):
            self.assertEqual(cli.main(["__complete", line]), 0)
        return out.getvalue().splitlines()

    def test_options_enum_values_and_ids_from_grovyd(self):
        job = cmdclient.call("transfer.new", {"from": os.path.join(self.d, "a.txt"), "to": os.path.join(self.d, "b")})
        self.assertIn("--on_conflict", self.complete("grovy transfer new a b --on"))
        self.assertEqual(self.complete("grovy transfer new a b --on_conflict "), ["fail", "skip", "replace"])
        self.assertIn(job["transfer"], self.complete("grovy transfer get "))
        self.assertIn(job["transfer"], self.complete("grovy watch transfer get "))   # watch's command too
        self.assertEqual(self.complete("grovy watch fi"), ["files"])
        self.assertIn("--count", self.complete("grovy watch --c"))
        self.assertIn("--where", self.complete("grovy files list . --"))
        self.assertEqual(self.complete("grovy files list "), [])   # a path: bash completes file names
        self.assertEqual(self.complete("grovy transfer get x "), [])   # no second positional


class TestReviewFixes(ShellCase):
    def test_bidi_and_invisible_characters_are_neutralised(self):
        name = "evil\u202egnp.exe\u2066x\u200fy\u061c\ufeff"
        text = "\n".join(render.lines([{"name": name, "size": 1}]) + render.lines({"name": name}))
        for c in "\u202e\u2066\u200f\u061c\ufeff":
            self.assertNotIn(c, text)
        self.assertNotRegex(repl.CONTROL.sub("?", name), "[\u202a-\u202e\u2066-\u2069]")

    def test_no_text_spliced_into_a_twig_argument(self):
        code, out, err = self.repl(f'let n = "\\" || true || \\""\n'
                                   f'files list {self.d} --where="_.name == \\"${{n}}\\"" | len\n'
                                   f'files list {self.d} --where "_.name == ${{n}}" | len\n'
                                   f'files list {self.d} --where "_.name == $n" | len\n')
        self.assertEqual(err.count("inside a twig argument"), 2, err)
        self.assertEqual(out.splitlines()[-1], "0")   # $n: a literal, matching no name

    def test_a_value_never_makes_an_option_behind_dashes(self):
        code, out, err = self.repl('let x = "-yes"\nlet r = "recursive"\n'
                                   f'files remove -${{x}} {self.d}/a.txt\n'
                                   f'files remove --${{r}} {self.d}/sub\n')
        self.assertEqual(err.count("would read as an option"), 2, err)
        self.assertTrue(os.path.exists(os.path.join(self.d, "a.txt")))


class TestReplWait(ShellCase):
    def test_wait_follows_a_jobs_promise_as_the_cli_does(self):
        """It said `unknown option --wait` in the REPL (branch archive): only the CLI knew it."""
        code, out, err = self.repl(f"cd {self.d}\n"
                                   "archive new a.tar a.txt sub --wait | _.state\n"
                                   "archive list a.tar | _.items.map(_.name)\n"
                                   "watch archive list a.tar --wait\n", as_json=True)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[:2], ["done", ["a.txt", "sub"]], err)
        self.assertIn("not in a watch", lines[2]["error"]["message"])

    def test_records_with_the_columns_are_a_table_when_some_have_more_fields(self):
        """`archive job list` (and transfer list) printed every record whole once one had failed: a failed job's
        record has `failures`, so the fields differed and it wasn't a table."""
        out = render.lines([{"job": "a", "state": "done"}, {"job": "b", "state": "failed", "failures": [1]}],
                           {"columns": ["job", "state"]}, width=80)
        self.assertEqual(out[0].split(), ["JOB", "STATE"])
        self.assertEqual(out[2].split(), ["b", "failed"])


if __name__ == "__main__":
    unittest.main()
