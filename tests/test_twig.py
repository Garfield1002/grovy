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
                self.assertEqual(r["text"], twig.dumps(_python(c)), "dumps() must be byte-identical")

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
                text = twig.to_text(core, exact=True)   # raises unless it compiles back to this very core
                self.assertEqual(twig.compile(text), core, text)

    def test_parser_output_always_round_trips(self):
        """Random cores printed and parsed give parser-produced cores; every one of those prints back exactly."""
        g = _Gen(7)
        n = 0
        for _ in range(3000):
            try:
                core = twig.compile(twig.to_text(["twig", 1, g.e(g.r.randrange(2, 6))]))
            except (ValueError, twig.TwigError):
                continue
            n += 1
            self.assertTrue(twig.round_trips(core), json.dumps(core)[:300] + "\n" + twig.to_text(core))
        self.assertGreater(n, 2000)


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
            kinds = r.sample(["ok", "err", "unknown", "none", "_"], r.randrange(1, 4))
            for kind in sorted(kinds, key=lambda k: k == "_"):   # each kind once, `_` last (else bad core)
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


def _node_run(batch):
    out = subprocess.run(["node", os.path.join(ROOT, "tests", "twig_check.js")], input=json.dumps(batch),
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


class TwigUnit(unittest.TestCase):
    def test_large_generated_cases(self):
        """Cases too big for the conformance file, through both evaluators: text inside an Err or Unknown counts
        towards a value's size; a core's size is bounded; a literal is decoded once, not on every evaluation."""
        big = "x" * 120_000
        lit60k = "a" * 60_000
        cases = [
            ({"core": ["twig", 1, ["call", "map", ["call", "range", 10], ["fn", ["i"], "u"]]],
              "env": {"u": {"$unknown": {"reason": big}}}}, {"$err": {"code": "limit", "message": "value too large"}}),
            ({"core": ["twig", 1, ["call", "map", ["call", "range", 10], ["fn", ["i"], "e"]]],
              "env": {"e": {"$err": {"code": "x", "message": big}}}},
             {"$err": {"code": "limit", "message": "value too large"}}),
            ({"core": ["twig", 1, ["call", "map", ["call", "range", 8], ["fn", ["i"], "e"]]],
              "env": {"e": {"$err": {"code": "x", "message": big}}}}, None),
            ({"core": ["twig", 1, ["lit", "a" * 1_000_001]]},
             {"$err": {"code": "bad_core", "message": "bad core: too large (over 1000000)"}}),
            ({"core": twig.compile(f"count(range(3000), i => len('{lit60k}') > 0)")},
             {"$err": {"code": "fuel", "message": "out of fuel"}}),
        ]
        t = time.monotonic()
        py = [twig.run(c["core"], **{k: c[k] for k in ("env",) if k in c}) for c, _ in cases]
        self.assertLess(time.monotonic() - t, 10)
        for (c, want), got in zip(cases, py):
            if want is not None:
                self.assertEqual(got, want)
        self.assertEqual(len(py[2]), 8)
        if shutil.which("node"):
            for got, js in zip(py, _node_run([c for c, _ in cases])):
                self.assertEqual(twig.dumps(got), js["text"])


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
            if "threw" in r or _canon(py) != _canon(r["ok"]) or twig.dumps(py) != r["text"]:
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

    def test_hand_written_underscore_cores_print_to_something_that_parses(self):
        """A `_` parameter the parser would never produce (one of several, or whose body's `_` would be read
        otherwise) prints as a named one: the text compiles and means the same, but isn't the same core, which
        round_trips() and to_text(exact=True) say. A lone `_` parameter prints as `_ => …`, which reads back."""
        for core, text in ((["twig", 1, ["fn", ["_"], ["fn", ["_"], "_"]]], "_ => _ => _"),   # `_ => …` reads back
                           (["twig", 1, ["fn", ["_"], 5]], "_ => 5"),
                           (["twig", 1, ["fn", ["x"], ["fn", ["_"], ["+", "x", "_"]]]], "x => _ => x + _"),
                           (["twig", 1, ["call", "map", "xs", ["fn", ["_"], ["call", "str", ["fn", ["_"], "_"]]]]],
                            "xs.map(_ => str(_ => _))")):
            self.assertEqual(twig.to_text(core, exact=True), text)
        for core, inp in ((["twig", 1, ["fn", ["_"], ["call", "map", "_", ["fn", ["x"], ["+", "x", "_"]]]]], [1, 2]),
                          (["twig", 1, ["fn", ["_", "y"], "_"]], None)):
            with self.subTest(core=core):
                text = twig.to_text(core)
                back = twig.compile(text)
                self.assertFalse(twig.round_trips(core), text)
                with self.assertRaises(ValueError):
                    twig.to_text(core, exact=True)
                if inp is not None:
                    self.assertEqual(twig.run(back, input=inp, env={"xs": [1]}), twig.run(core, input=inp, env={"xs": [1]}))
        for src in ("_.tasks.filter(_.cpu > 50)", "xs.map(round(_.cpu))", "x |> take(_.n)", "5 |> (_ * 2)"):
            self.assertTrue(twig.round_trips(twig.compile(src)), src)
            self.assertEqual(twig.compile(twig.to_text(twig.compile(src), exact=True)), twig.compile(src))

    def test_hostile_input_never_raises(self):
        big = 10 ** 400
        for call in (lambda: twig.run(["twig", 1, big]), lambda: twig.run(["twig", 1, ["lit", big]]),
                     lambda: twig.run(["twig", 1, ["fn", ["x"], "x"]], input=big),
                     lambda: twig.run(["twig", 1, "x"], env={"x": big}), lambda: twig.run(["twig", 1, ["lit", float("inf")]]),
                     lambda: twig.run(["twig", 1, ["lit", float("nan")]]),
                     lambda: twig.run(["twig", 1, [".", ["list", 1], big]])):
            self.assertEqual(call()["$err"]["code"].split("_")[0], "bad")
        for src in ("1" * 5000, "1" * 401, "1e999", "x." + "9" * 30):
            with self.assertRaises(twig.TwigError):
                twig.compile(src)
        for bad in ({"properties": [1]}, {"enum": 5}, {"type": ["object", {}]}, [1], {"type": 5}):
            self.assertEqual(twig.check(twig.compile("x => x.a"), input=bad)[0]["line"], None)
        deep = {"type": "string"}
        for _ in range(3000):
            deep = {"type": "object", "properties": {"a": deep}}
        self.assertIn("bad input schema", twig.check(twig.compile("x => x.a.a"), input=deep)[0]["message"])
        self.assertTrue(twig.check(["twig", 1, big])[0]["message"].startswith("bad core"))
        with mock.patch.object(twig, "_ev", side_effect=KeyError("boom")):
            self.assertEqual(twig.run(["twig", 1, 1]), {"$err": {"code": "internal", "message": "internal error"}})

    def test_join_and_replace_refuse_before_building(self):
        """A join or replace whose result would be too large fails before allocating it (the old code built a
        16-256 MB string first and only then said "value too large")."""
        import tracemalloc
        grow = "let s0 = 'aaaaaaaaaaaaaaaa'; " + "".join(f"let s{i} = s{i-1} + s{i-1}; " for i in range(1, 15))
        for src in (grow + "len(join(range(1000).map(i => s14), ''))", grow + "len(replace(s10, 'a', s6))"):
            core = twig.compile(src)
            tracemalloc.start()
            try:
                out = twig.run(core)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(out["$err"]["code"], "limit")
            self.assertLess(peak, 8 * 1024 * 1024, src[-40:])

    def test_check_is_bounded_when_types_grow(self):
        """Types built by applications grow exponentially (f(x) = [x, x], applied 2^n times): the checker caps a
        built type's size and charges comparisons by size, so check stays fast (it took 15 s at n = 12)."""
        from grovylib import fns
        for f0 in ("[x, x]", "{a: x, b: x}", "zip(x, x)", "[x].map(y => {a: y, b: [y]})"):
            src = f"let f0 = x => {f0}; " + "".join(f"let f{i} = x => f{i - 1}(f{i - 1}(x)); "
                                                    for i in range(1, 13)) + "f12([1])"
            t = time.monotonic()
            core, pos = twig.parse(src)
            twig.check(core, positions=pos)
            fns.compile_fn("x0 => " + src)   # where, sort_by, watches, rules, grants' `when` all check this way
            self.assertLess(time.monotonic() - t, 3, f0)
        # precision is kept below the cap
        core, pos = twig.parse('let f = x => {a: x, b: [x]}; f(f("s")).b.0.a - 1')
        self.assertEqual([e["message"] for e in twig.check(core, positions=pos)], ["-: expected a number, got string"])

    def test_bindings_and_lookups_are_charged(self):
        """N parameters made every lookup walk N names for 1 fuel, and binding them was free: a 63 KB source ran
        6.5 s on FUEL_WHERE. Now binding costs 1 per BIND_CHUNK pattern nodes, a lookup 1 per ENV_CHUNK names
        passed (exact accounting: the conformance cases)."""
        from grovylib import fns
        n = 8000
        src = ("s => ((" + ",".join(f"a{i}" for i in range(n)) + ") => range(30000).map(i => s))("
               + ",".join(["0"] * n) + ")")
        core = fns.compile_fn(src)
        t = time.monotonic()
        self.assertEqual(twig.run(core, input=1, fuel=fns.FUEL_WHERE), {"$err": {"code": "fuel", "message": "out of fuel"}})
        self.assertLess(time.monotonic() - t, 2)
        # a function holding thousands of bound arguments, applied over and over
        core = ["twig", 1, ["let", "g", ["call", "bind", ["fn", [f"a{i}" for i in range(n)], "a0"], *([0] * (n - 1))],
                            ["call", "map", ["call", "range", 30000], ["fn", ["i"], ["apply", "g", "i"]]]]]
        t = time.monotonic()
        self.assertEqual(twig.run(core, fuel=fns.FUEL_WHERE), {"$err": {"code": "fuel", "message": "out of fuel"}})
        self.assertLess(time.monotonic() - t, 2)
        # names bound twice by one binder are refused, as the parser does
        dup = ["twig", 1, ["fn", ["it"], ["apply", ["fn", ["a"] * 3, "it"], 0, 0, 0]]]
        with self.assertRaises(twig.CoreError):
            twig.validate(dup)
        with self.assertRaises(fns.FnError):
            fns.compile_fn(dup)

    def test_dead_match_arms_and_repeated_kinds_are_refused(self):
        """A match scans its arms and an `is` its kinds for 1 fuel: 6500 dead `err` arms ran 4.1 s on FUEL_RULE (a
        28000-arm core 17 s), 12900 repeated kinds 1.07 s. A second arm of a kind, an arm after `_` and a kind listed
        twice are refused (parser and core), so a match has at most five arms and an `is` four kinds."""
        from grovylib import fns
        n = 6500
        srcs = ("range(100000).map(i => match i { " + "err => 1, " * n + "ok => 2 })",
                "range(100000).map(i => match i { _ => 1, " + "ok => 1, " * n + "err => 2 })",
                "range(100000).map(i => i is " + "none|" * n + "ok)")
        for src in srcs:
            with self.subTest(src=src[:40]), self.assertRaises(twig.TwigError):
                twig.compile(src)
        body = lambda inner: ["twig", 1, ["call", "map", ["call", "range", 100000], ["fn", ["i"], inner]]]
        cores = [body(["match", "i", *[["err", None, 1]] * 28000, ["ok", None, 2]]),
                 body(["match", "i", ["_", None, 1], *[["ok", None, 2]] * 28000]),
                 body(["is", "i", ["none"] * 12900 + ["ok"]])]
        t = time.monotonic()
        py = [twig.run(c, fuel=fns.FUEL_RULE) for c in cores]
        self.assertLess(time.monotonic() - t, 1)
        for got in py:
            self.assertEqual(got["$err"]["code"], "bad_core", got)
        if shutil.which("node"):
            t = time.monotonic()
            js = _node_run([{"core": c, "fuel": fns.FUEL_RULE} for c in cores])
            self.assertLess(time.monotonic() - t, 5)
            for got, j in zip(py, js):
                self.assertEqual(twig.dumps(got), j["text"])

    def test_deep_source_is_a_parse_error(self):
        """Nesting the parser didn't count (?. chains, patterns) raised a bare RecursionError."""
        from grovylib import fns
        for src in ("a" + "?.b" * 2000, "(" + "[" * 5000 + "a" + "]" * 5000 + ") => a",
                    "({" + "a: {" * 3000 + "b" + "}" * 3000 + "}) => b", "(" * 5000 + "1" + ")" * 5000):
            with self.subTest(src=src[:20]):
                with self.assertRaises(twig.TwigError) as cm:
                    twig.compile(src)
                self.assertIn("nested too deeply", cm.exception.message)
                with self.assertRaises(fns.FnError):
                    fns.compile_fn(src)

    def test_largest_integers(self):
        """Integers in [2**1024 - 2**970, 2**1024) passed as numbers, but have no float (OverflowError)."""
        edge = 2 ** 1024 - 2 ** 970
        for n in (edge, 2 ** 1024 - 1):
            with self.subTest(n=n):
                with self.assertRaises(twig.TwigError) as cm:
                    twig.compile(f"1 + {n}")
                self.assertIn("number too large", cm.exception.message)
                self.assertEqual(twig.run(["twig", 1, n]), {"$err": {"code": "bad_core",
                                                                     "message": "bad core: number too large"}})
                self.assertEqual(twig.check(["twig", 1, ["+", 1, n]]),
                                 [{"message": "bad core: number too large", "line": None, "col": None}])
                with self.assertRaises(twig.DecodeError):
                    twig.decode(n)
        self.assertEqual(twig.compile(str(edge - 1)), ["twig", 1, float(edge - 1)])
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf), self.assertRaises(SystemExit):
            cli.main(["twig", f"1 + {edge}"])
        self.assertIn("number too large", buf.getvalue())

    def test_dumps_is_canonical(self):
        self.assertEqual(twig.dumps({"b": [1, 2.5, 9007199254740992.0, 1e-7, 1e21], "a": "é\n\u2028", "10": None}),
                         '{"10":null,"a":"é\\n\u2028","b":[1,2.5,9007199254740992,1e-7,1e+21]}')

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
