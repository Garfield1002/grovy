"""twig (grovylib/twig.py, extensions/twig.js): the shared conformance suite (tests/twig_conformance.json) run through
the parser and both evaluators, which must agree exactly; plus the printer, the checker and the CLI."""
from _base import *  # noqa: F401,F403
from grovylib import twig

CONFORMANCE = os.path.join(ROOT, "tests", "twig_conformance.json")
with open(CONFORMANCE, encoding="utf-8") as _f:
    CASES = json.load(_f)["cases"]
RUNS = [c for c in CASES if "expect" in c]


def _canon(v):
    """Exact JSON comparison: 1 and 1.0 differ, key order doesn't."""
    return json.dumps(v, sort_keys=True)


def _core(case):
    return twig.compile(case["src"]) if "src" in case else case["core"]


def _label(case):
    return case.get("src") or json.dumps(case.get("core"))[:120]


def _python(case):
    kw = {k: case[k] for k in ("env", "fuel") if k in case}
    if "input" in case:
        kw["input"] = case["input"]
    return twig.run(_core(case), **kw)


class TwigConformance(unittest.TestCase):
    def test_cases_are_well_formed(self):
        self.assertGreater(len(CASES), 300)
        for c in CASES:
            with self.subTest(case=_label(c)):
                self.assertEqual(sum(k in c for k in ("expect", "error", "check")), 1)
                self.assertTrue("src" in c or "core" in c)

    def test_python(self):
        for c in RUNS:
            with self.subTest(case=_label(c)):
                if "src" in c and "core" in c:
                    self.assertEqual(twig.compile(c["src"]), c["core"])
                self.assertEqual(_canon(_python(c)), _canon(c["expect"]))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_js_agrees(self):
        batch = []
        for c in RUNS:
            j = {"core": _core(c)}
            j.update({k: c[k] for k in ("input", "env", "fuel") if k in c})
            batch.append(j)
        out = subprocess.run(["node", os.path.join(ROOT, "tests", "twig_check.js")], input=json.dumps(batch),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        results = json.loads(out.stdout)
        self.assertEqual(len(results), len(RUNS))
        for c, r in zip(RUNS, results):
            with self.subTest(case=_label(c)):
                self.assertNotIn("threw", r, r.get("threw"))
                self.assertEqual(_canon(r["ok"]), _canon(c["expect"]))

    def test_parse_errors(self):
        for c in (c for c in CASES if "error" in c):
            with self.subTest(case=c["src"][:80]):
                with self.assertRaises(twig.TwigError) as cm:
                    twig.compile(c["src"])
                want = c["error"]
                self.assertIn(want["message"], cm.exception.message)
                self.assertEqual((cm.exception.line, cm.exception.col), (want["line"], want["col"]),
                                 cm.exception.message)

    def test_check(self):
        for c in (c for c in CASES if "check" in c):
            with self.subTest(case=c["src"]):
                core, pos = twig.parse(c["src"])
                got = twig.check(core, input=c.get("schema"), env=c.get("env_schema"), positions=pos)
                self.assertEqual(got, c["check"])

    def test_printer_round_trips(self):
        """to_text gives source that compiles back to the very same core."""
        for c in CASES:
            if "src" not in c or "error" in c:
                continue
            with self.subTest(case=c["src"]):
                core = twig.compile(c["src"])
                text = twig.to_text(core)
                self.assertEqual(twig.compile(text), core, text)


class TwigUnit(unittest.TestCase):
    def test_runaway_flat_map_fails_fast(self):
        t = time.monotonic()
        out = twig.evaluate("range(10000) |> xs => xs.flat_map(x => xs.map(y => [x, y]))")
        self.assertEqual(out["$err"]["code"], "fuel")
        self.assertLess(time.monotonic() - t, 15)

    def test_runtime_never_raises_on_bad_core(self):
        for core in (None, 5, "x", [], ["twig"], ["twig", 1], {"a": 1}, ["twig", True, 1], ["twig", 1, ["call", []]],
                     ["twig", 1, ["record", "x"]], ["twig", 1, ["match", 1, 5]], ["twig", 1, ["is", 1, "err"]]):
            with self.subTest(core=core):
                self.assertEqual(twig.run(core)["$err"]["code"], "bad_core")

    def test_deep_core_from_json_is_refused_not_a_crash(self):
        e = 1
        for _ in range(5000):
            e = ["neg", e]
        self.assertEqual(twig.run(["twig", 1, e])["$err"]["code"], "bad_core")

    def test_check_without_positions(self):
        core = twig.compile("_.nmae")
        self.assertEqual(twig.check(core, input={"type": "object", "properties": {"name": {"type": "string"}}}),
                         [{"message": 'unknown field "nmae" (did you mean "name"?)', "line": None, "col": None}])

    def test_numstr_matches_js_rules(self):
        for x, s in ((1e21, "1e+21"), (1e-7, "1e-7"), (123.456, "123.456"), (-0.5, "-0.5"), (5e-324, "5e-324"),
                     (1.7976931348623157e308, "1.7976931348623157e+308"), (0.000001234, "0.000001234")):
            self.assertEqual(twig.numstr(x), s)

    def test_every_builtin_is_documented(self):
        with open(os.path.join(ROOT, "docs", "DESIGN.md"), encoding="utf-8") as f:
            design = f.read()
        section = design[design.index("## twig"):]
        for name in twig.ARITY:
            self.assertIn(f"`{name}", section, name)

    def test_js_evaluator_is_inlined_in_the_page(self):
        """The page loader drops a file holding `</script` or `<!--`: twig.js must reach the page."""
        page = grovyd.load_index()[0]
        self.assertIn(b"grovyTwig", page)
        with open(os.path.join(ROOT, "extensions", "twig.js"), encoding="utf-8") as f:
            js = f.read()
        for name in twig.ARITY:   # the same built-ins on both sides
            self.assertRegex(js, rf"\bB\.{name} = ", name)

    def test_cli(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["twig", "_.cpu > 50", "--input", '{"cpu": 60}'])
        self.assertIn(code, (0, None))
        self.assertEqual(json.loads(buf.getvalue()), True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["twig", "x => x.a + 1", "--core"])
        self.assertEqual(json.loads(buf.getvalue()), ["twig", 1, ["fn", ["x"], ["+", [".", "x", "a"], 1]]])
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit) as cm:
            cli.main(["twig", "_.nmae", "--schema", '{"type": "object", "properties": {"name": {}}}'])
        self.assertNotEqual(cm.exception.code, 0)
        self.assertIn('unknown field "nmae"', err.getvalue())
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit):
            cli.main(["twig", "1 +"])
        self.assertIn("1:4", err.getvalue())


if __name__ == "__main__":
    unittest.main()
