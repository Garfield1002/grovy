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


class _Gen:
    """Random well-formed cores over a small world (for the differential test): every form, most built-ins, the
    special values, awkward numbers and strings."""
    NUMS = [0, 1, -1, 2, 3, 7, 10, 0.5, -2.5, 3.14, 1e-7, 1e21, 1e300, 9007199254740991, -9007199254740991, 100]
    STRS = ["", "a", "abc", "é", "😀", "a,b", "ß", "Ab C", "  x ", ",", "$err", "｡", "1"]
    FIELDS = ["a", "b", "c", "0", 0, 1, "__proto__"]
    ENV = {"u": {"$unknown": {"reason": "r", "since": 1}}, "e": {"$err": {"code": "x", "message": "m"}}, "n": None,
           "xs": [3, 1, 2, 1], "ws": ["b", "a", "😀", "｡"], "r": {"a": 1, "b": [1, 2], "c": {"a": "x"}},
           "s": "héllo, wörld", "t": [[1, "a"], [2, "b"]], "m": [1, "a", None, [1], {"a": 1}]}
    ONE = ["map", "filter", "sort_by", "flat_map", "any", "all", "count", "group_by"]

    def __init__(self, seed):
        self.r = random.Random(seed)
        self.n = 0

    def var(self, scope):
        return self.r.choice(list(scope) + list(self.ENV))

    def fn(self, nparams, d, scope):
        names = []
        for _ in range(nparams):
            self.n += 1
            names.append(f"v{self.n}")
        params = list(names)
        if nparams == 1 and self.r.random() < 0.15:
            self.n += 1
            params = [["tuple", names[0], f"v{self.n}"]]
            names.append(f"v{self.n}")
        elif nparams == 1 and self.r.random() < 0.1:
            params = [["fields", ["a", names[0]]]]
        return ["fn", params, self.e(d - 1, scope + names)]

    def e(self, d, scope=()):
        r = self.r
        scope = list(scope)
        if d <= 0 or r.random() < 0.2:
            k = r.random()
            if k < 0.3:
                return r.choice(self.NUMS)
            if k < 0.5:
                return ["lit", r.choice(self.STRS)]
            if k < 0.6:
                return r.choice([True, False, None])
            return self.var(scope)
        k = r.randrange(16)
        if k == 0:
            return ["list", *[self.e(d - 1, scope) for _ in range(r.randrange(4))]]
        if k == 1:
            return ["record", *[[r.choice(["a", "b", "c", "$err", "__proto__"]), self.e(d - 1, scope)]
                                for _ in range(r.randrange(3))]]
        if k == 2:
            return [r.choice(twig.BINOPS), self.e(d - 1, scope), self.e(d - 1, scope)]
        if k == 3:
            return [r.choice(["and", "or", "??"]), self.e(d - 1, scope), self.e(d - 1, scope)]
        if k == 4:
            return [r.choice(["not", "neg"]), self.e(d - 1, scope)]
        if k == 5:
            return ["if", self.e(d - 1, scope), self.e(d - 1, scope), self.e(d - 1, scope)]
        if k == 6:
            return [".", self.e(d - 1, scope), r.choice(self.FIELDS)]
        if k == 7:
            self.n += 1
            tmp = f"${self.n}"
            return ["?.", self.e(d - 1, scope), tmp, [".", tmp, r.choice(self.FIELDS)]]
        if k == 8:
            return ["index", self.e(d - 1, scope), self.e(d - 1, scope)]
        if k == 9:
            return ["is", self.e(d - 1, scope), r.sample(twig.KINDS, r.randrange(1, 3))]
        if k == 10:
            self.n += 1
            v = f"v{self.n}"
            return ["let", v, self.e(d - 1, scope), self.e(d - 1, scope + [v])]
        if k == 11:
            arms = []
            for kind in r.sample(["ok", "err", "unknown", "none", "_"], r.randrange(1, 4)):
                self.n += 1
                v = f"v{self.n}"
                pat = v if kind in ("ok", "err", "unknown") and r.random() < 0.7 else None
                arms.append([kind, pat, self.e(d - 1, scope + ([v] if pat else []))])
            return ["match", self.e(d - 1, scope), *arms]
        if k == 12:
            f = self.fn(r.randrange(3), d, scope)
            return ["apply", f, *[self.e(d - 1, scope) for _ in range(len(f[1]) if r.random() < 0.9 else 1)]]
        name = r.choice(sorted(twig.ARITY))
        if name in self.ONE:
            return ["call", name, self.e(d - 1, scope), self.fn(1, d, scope)]
        if name == "reduce":
            return ["call", name, self.e(d - 1, scope), self.e(d - 1, scope), self.fn(2, d, scope)]
        if name == "bind":
            return ["apply", ["call", "bind", self.fn(2, d, scope), self.e(d - 1, scope)], self.e(d - 1, scope)]
        if name == "matches":
            pat = r.choice(["a", "^a", "b$", "[a-c]+", "(a|b)*c", "\\w+", ".", "x?y*", "[^a]", "(", "\\d", "é|😀"])
            return ["call", name, self.e(d - 1, scope), ["lit", pat]]
        if name == "duration":
            return ["call", name, ["lit", r.choice(["1h30m", "5s", "250ms", "x", "1.5d", ""])]]
        lo, hi = twig.ARITY[name]
        return ["call", name, *[self.e(d - 1, scope) for _ in range(r.randint(lo, hi))]]


class TwigUnit(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_js_agrees_on_random_programs(self):
        """Differential: thousands of random cores (with a random, often tight, fuel) give exactly the same JSON
        from both evaluators, out-of-fuel at the same point included."""
        g = _Gen(20261208)
        batch = []
        for i in range(4000):
            core = ["twig", 1, g.e(g.r.randrange(2, 7))]
            twig.validate(core)
            batch.append({"core": core, "env": _Gen.ENV, "fuel": g.r.choice([30, 100, 300, 1000, 100000])})
        out = subprocess.run(["node", os.path.join(ROOT, "tests", "twig_check.js")], input=json.dumps(batch),
                             capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stderr)
        results = json.loads(out.stdout)
        bad = []
        for c, r in zip(batch, results):
            py = twig.run(c["core"], env=c["env"], fuel=c["fuel"])
            if "threw" in r or _canon(py) != _canon(r["ok"]):
                bad.append((c, py, r))
        self.assertFalse(bad, "\n\n".join(f"{json.dumps(c['core'])} fuel={c['fuel']}\n  py: {_canon(py)}\n  js: "
                                          f"{_canon(r.get('ok')) if 'ok' in r else r['threw']}"
                                          for c, py, r in bad[:10]))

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
        section = section[:section.index("\n## ", 5)]
        builtins = section[section.index("**Built-ins**"):section.index("**Fuel and limits.**")]
        for name in twig.ARITY:
            self.assertRegex(builtins, rf"\b{name}\b", name)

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
