// twig: the page's evaluator for grovy's pure expression language (docs/commands.md §5, docs/DESIGN.md → "twig").
// It runs CORE only (JSON S-expressions ["twig", 1, expr]); the one parser is grovylib/twig.py on the daemon.
// This file mirrors grovylib/twig.py's evaluator line for line (fuel is charged at the same places), and both run
// tests/twig_conformance.json (tests/test_twig.py): change them together.
//
// A plain library, not a grovy.extension: it sets window.grovyTwig and does nothing else on load.
//   grovyTwig.run(core, {input, env, fuel}) -> JSON (the value, or {"$err": {code, message}})
//   grovyTwig.validate(core) -> the expression, or throws Error("bad core: ...")
(function () {
  "use strict";
  const VERSION = 1;
  const SAFE = Number.MAX_SAFE_INTEGER;
  const DEFAULT_FUEL = 1000000, MAX_SIZE = 1000000, MAX_EVAL_DEPTH = 200, MAX_CORE_DEPTH = 100;
  const MAX_VALUE_DEPTH = 64, MAX_PATTERN = 1000, ENV_CHUNK = 16, BIND_CHUNK = 4, STR_CHUNK = 64, MAX_CORE_SIZE = 1000000, QUOTE_MAX = 200;
  const RESERVED = ["$err", "$unknown", "$fn"];
  const ARITY = {
    map: [2, 2], filter: [2, 2], reduce: [3, 3], sort_by: [2, 2], sort: [1, 1], reverse: [1, 1],
    take: [2, 2], drop: [2, 2], zip: [2, 2], flat_map: [2, 2], any: [2, 2], all: [2, 2],
    count: [1, 2], sum: [1, 1], min: [1, 1], max: [1, 1], group_by: [2, 2], unique: [1, 1],
    range: [1, 2], len: [1, 1],
    keys: [1, 1], values: [1, 1], entries: [1, 1], merge: [2, 2], pick: [2, 2], omit: [2, 2], has: [2, 2],
    lower: [1, 1], upper: [1, 1], trim: [1, 1], split: [2, 2], join: [2, 2], contains: [2, 2],
    starts_with: [2, 2], ends_with: [2, 2], replace: [3, 3], matches: [2, 2], glob: [2, 2], str: [1, 1],
    round: [1, 1], floor: [1, 1], ceil: [1, 1], abs: [1, 1], clamp: [3, 3], duration: [1, 1],
    bytes: [1, 1], bind: [2, null],
  };
  const BINOPS = ["+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">="];
  const KINDS = ["ok", "err", "unknown", "none"];
  const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

  // ------------------------------------------------------------------------------------------------------ values
  class Err { constructor(code, message) { this.code = code; this.message = message; } }
  class Unknown { constructor(reason, since) { this.reason = reason; this.since = since === undefined ? null : since; } }
  class Fn { constructor(params, body, env, bound) { this.params = params; this.body = body; this.env = env; this.bound = bound || []; } }
  class Fatal { constructor(err) { this.err = err; } }
  class Fail { constructor(err) { this.err = err; } }
  class DecodeError { constructor(message) { this.message = message; } }

  // Records are null-prototype objects ("__proto__" is an ordinary key).
  const rec = () => Object.create(null);
  const isRec = v => v !== null && typeof v === "object" && !Array.isArray(v) && !(v instanceof Err)
    && !(v instanceof Unknown) && !(v instanceof Fn);
  const special = v => v instanceof Err || v instanceof Unknown;
  const absent = v => v === null || special(v);
  const isNum = v => typeof v === "number";
  const isInt = v => Number.isSafeInteger(v);
  const isStr = v => typeof v === "string";
  const isBool = v => typeof v === "boolean";

  function norm(x) {
    if (!Number.isFinite(x)) throw new Fail(new Err("overflow", "number overflow"));
    return x === 0 ? 0 : x;
  }

  function typename(v) {
    if (v === null) return "null";
    if (isBool(v)) return "bool";
    if (isNum(v)) return "number";
    if (isStr(v)) return "string";
    if (Array.isArray(v)) return "list";
    if (v instanceof Fn) return "function";
    if (v instanceof Err) return "err";
    if (v instanceof Unknown) return "unknown";
    if (isRec(v)) return "record";
    return "?";
  }

  // Strings are counted in code points (as Python does); lone surrogates become U+FFFD on the way in.
  const wellFormed = s => s.toWellFormed ? s.toWellFormed() : s.replace(/[\ud800-\udbff](?![\udc00-\udfff])|(?:^|[^\ud800-\udbff])[\udc00-\udfff]/g, m => m.slice(0, -1) + "�");
  function cplen(s) {
    let n = 0;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
        const d = s.charCodeAt(i + 1);
        if (d >= 0xdc00 && d <= 0xdfff) i++;
      }
      n++;
    }
    return n;
  }
  function cmpStr(a, b) {   // code point order, as Python compares strings
    const n = Math.min(a.length, b.length);
    for (let i = 0; i < n; i++) {
      const x = a.charCodeAt(i), y = b.charCodeAt(i);
      if (x !== y) return a.codePointAt(i) - b.codePointAt(i);
    }
    return a.length - b.length;
  }
  const sortedKeys = r => Object.keys(r).sort(cmpStr);

  // User text inside an error message, cut to QUOTE_MAX code points (as grovylib/twig.py's _quote).
  function quote(s) {
    let i = 0, n = 0;
    while (i < s.length && n < QUOTE_MAX) {
      const c = s.charCodeAt(i);
      i += c >= 0xd800 && c <= 0xdbff && i + 1 < s.length ? 2 : 1;
      n++;
    }
    return i >= s.length ? s : s.slice(0, i) + "…";
  }

  function numstr(x) { return String(x === 0 ? 0 : x); }

  function decode(j, depth) {
    depth = depth || 0;
    if (depth > MAX_VALUE_DEPTH) throw new DecodeError("nested too deeply");
    if (j === null || isBool(j)) return j;
    if (isNum(j)) {
      if (!Number.isFinite(j)) throw new DecodeError("number too large");
      return j === 0 ? 0 : j;
    }
    if (isStr(j)) return wellFormed(j);
    if (Array.isArray(j)) return j.map(x => decode(x, depth + 1));
    if (typeof j === "object") {
      const ks = Object.keys(j);
      if (ks.length === 1) {
        const k = ks[0], v = j[k];
        const obj = v !== null && typeof v === "object" && !Array.isArray(v);
        if (k === "$err") {
          if (!(obj && isStr(v.code) && isStr(v.message) && own(v, "code") && own(v, "message")))
            throw new DecodeError("$err needs a code and a message");
          return new Err(wellFormed(v.code), wellFormed(v.message));
        }
        if (k === "$unknown") {
          if (!(obj && own(v, "reason") && isStr(v.reason))) throw new DecodeError("$unknown needs a reason");
          return new Unknown(wellFormed(v.reason), own(v, "since") ? decode(v.since, depth + 1) : null);
        }
        if (k === "$fn") throw new DecodeError("functions can't be passed in");
      }
      const out = rec();
      for (const k of ks) out[wellFormed(k)] = decode(j[k], depth + 1);
      return out;
    }
    throw new DecodeError("not JSON: " + typeof j);
  }

  function encode(v, depth) {
    depth = depth || 0;
    if (depth > MAX_VALUE_DEPTH) throw new Fatal(new Err("limit", "nested too deeply"));
    if (Array.isArray(v)) return v.map(x => encode(x, depth + 1));
    if (v instanceof Err) return {"$err": {code: v.code, message: v.message}};
    if (v instanceof Unknown) {
      const u = {reason: v.reason};
      if (v.since !== null) u.since = encode(v.since, depth + 1);
      return {"$unknown": u};
    }
    if (v instanceof Fn) return {"$fn": v.params.length - v.bound.length};
    if (isRec(v)) {
      const out = {};
      for (const k of sortedKeys(v)) Object.defineProperty(out, k, {value: encode(v[k], depth + 1), enumerable: true, writable: true, configurable: true});
      return out;
    }
    return v;
  }

  // Canonical JSON text of an encoded value: byte for byte grovylib/twig.py's dumps() (sorted keys, no spaces).
  function dumps(j) {
    if (j === null || isBool(j)) return JSON.stringify(j);
    if (isNum(j)) return numstr(j);
    if (isStr(j)) return JSON.stringify(j);
    if (Array.isArray(j)) return "[" + j.map(dumps).join(",") + "]";
    return "{" + sortedKeys(j).map(k => JSON.stringify(k) + ":" + dumps(j[k])).join(",") + "}";
  }

  // -------------------------------------------------------------------------------------- validating the core
  const FIXED = {lit: 2, fn: 3, ".": 3, "?.": 4, index: 3, "??": 3, and: 3, or: 3, not: 2, neg: 2, if: 4, let: 4, is: 3};
  for (const op of BINOPS) FIXED[op] = 3;
  const BadCore = m => new Error("bad core: " + m);
  const DEEP = () => BadCore("nested too deeply (over " + MAX_CORE_DEPTH + " levels)");
  const pyJson = v => JSON.stringify(v).replace(/,/g, ", ").replace(/:/g, ": ");   // close enough for messages

  function validate(core) {
    if (!(Array.isArray(core) && core.length === 3 && core[0] === "twig")) throw BadCore('not ["twig", version, expr]');
    if (core[1] !== VERSION) throw BadCore("version " + pyJson(core[1]) + " (this evaluator knows " + VERSION + ")");
    coreSize(core[2]);
    val(core[2], 0);
    return core[2];
  }

  function coreSize(e) {   // refuse a core over MAX_CORE_SIZE, without recursion (as _core_size)
    let n = 0;
    const stack = [e];
    while (stack.length) {
      const x = stack.pop();
      n += 1;
      if (isStr(x)) n += cplen(x);
      else if (Array.isArray(x)) { for (const y of x) stack.push(y); }
      else if (x !== null && typeof x === "object") { for (const k of Object.keys(x)) { n += 1 + cplen(k); stack.push(x[k]); } }
      if (n > MAX_CORE_SIZE) throw BadCore("too large (over " + MAX_CORE_SIZE + ")");
    }
  }

  // names (variables, fields, record keys) are well-formed text, as _valname
  const lone = s => s.isWellFormed ? !s.isWellFormed() : /[\ud800-\udbff](?![\udc00-\udfff])|(?:^|[^\ud800-\udbff])[\udc00-\udfff]/.test(s);
  function valname(s) { if (lone(s)) throw BadCore("a name with a lone surrogate"); }

  function val(e, d) {
    if (d > MAX_CORE_DEPTH) throw DEEP();
    if (isNum(e) && !Number.isFinite(e)) throw BadCore("number too large");
    if (isStr(e)) { valname(e); return; }
    if (e === null || isBool(e) || isNum(e)) return;
    if (!Array.isArray(e) || !e.length || !isStr(e[0]))
      throw BadCore(!Array.isArray(e) ? "an object" : !e.length ? "an empty form" : "a form without a name");
    const h = e[0], n = e.length;
    if (own(FIXED, h) && n !== FIXED[h]) throw BadCore(h + " has " + (n - 1) + " parts, not " + (FIXED[h] - 1));
    if (h === "lit") {
      try { decode(e[1]); } catch (err) { if (err instanceof DecodeError) throw BadCore("lit: " + err.message); throw err; }
    } else if (h === "list") {
      for (const x of e.slice(1)) val(x, d + 1);
    } else if (h === "record") {
      for (const f of e.slice(1)) {
        if (!(Array.isArray(f) && f.length === 2 && isStr(f[0]))) throw BadCore("record fields are [name, expr]");
        valname(f[0]);
        val(f[1], d + 1);
      }
    } else if (h === "fn") {
      if (!Array.isArray(e[1])) throw BadCore("fn parameters are a list");
      const names = new Set();
      for (const p of e[1]) valpat(p, d + 1, names);
      val(e[2], d + 1);
    } else if (h === "call") {
      if (n < 2 || !isStr(e[1]) || !own(ARITY, e[1])) throw BadCore("unknown function " + (n > 1 ? pyJson(e[1]) : "(none)"));
      const [lo, hi] = ARITY[e[1]];
      if (n - 2 < lo || (hi !== null && n - 2 > hi)) throw BadCore(e[1] + " given " + (n - 2) + " arguments");
      for (const x of e.slice(2)) val(x, d + 1);
    } else if (h === "apply") {
      if (n < 2) throw BadCore("apply needs a function");
      for (const x of e.slice(1)) val(x, d + 1);
    } else if (h === ".") {
      const f = e[2];
      if (!(isStr(f) || (isInt(f) && f >= 0))) throw BadCore("a field is a name or a non-negative integer");
      if (isStr(f)) valname(f);
      val(e[1], d + 1);
    } else if (h === "?.") {
      if (!isStr(e[2])) throw BadCore("?. binds a name");
      valname(e[2]);
      val(e[1], d + 1);
      val(e[3], d + 1);
    } else if (h === "let") {
      valpat(e[1], d + 1, new Set());
      val(e[2], d + 1);
      val(e[3], d + 1);
    } else if (h === "match") {
      if (n < 3) throw BadCore("match needs arms");
      val(e[1], d + 1);
      for (let i = 2; i < n; i++) {
        const a = e[i];
        if (!(Array.isArray(a) && a.length === 3 && (KINDS.includes(a[0]) || a[0] === "_")))
          throw BadCore("a match arm is [kind, pattern, expr]");
        if (i > 2 && e[i - 1][0] === "_") throw BadCore("an arm after _ can never match");
        if (e.slice(2, i).some(b => b[0] === a[0])) throw BadCore("a second " + a[0] + " arm can never match");
        if (a[1] !== null) {
          if (a[0] === "none" || a[0] === "_") throw BadCore(a[0] + " binds nothing");
          valpat(a[1], d + 1, new Set());
        }
        val(a[2], d + 1);
      }
    } else if (h === "is") {
      if (!(Array.isArray(e[2]) && e[2].length && e[2].every(k => KINDS.includes(k))))
        throw BadCore("is takes a list of ok, err, unknown, none");
      if (new Set(e[2]).size !== e[2].length) throw BadCore("is lists a kind twice");
      val(e[1], d + 1);
    } else if (own(FIXED, h)) {
      for (const x of e.slice(1)) val(x, d + 1);
    } else {
      throw BadCore("unknown form " + pyJson(h));
    }
  }

  function valpat(p, d, names) {   // names: bound so far by this binder, none twice (as _valpat)
    if (d > MAX_CORE_DEPTH) throw DEEP();
    if (isStr(p)) {
      valname(p);
      if (names.has(p)) throw BadCore(quote(p) + " is bound twice");
      names.add(p);
      return;
    }
    if (Array.isArray(p) && p.length && p[0] === "tuple") { for (const x of p.slice(1)) valpat(x, d + 1, names); return; }
    if (Array.isArray(p) && p.length && p[0] === "fields") {
      for (const f of p.slice(1)) {
        if (!(Array.isArray(f) && f.length === 2 && isStr(f[0]))) throw BadCore("fields patterns are [name, pattern]");
        valname(f[0]);
        valpat(f[1], d + 1, names);
      }
      return;
    }
    throw BadCore('a pattern is a name, ["tuple", ...] or ["fields", ...]');
  }

  // ------------------------------------------------------------------------------------------------ the evaluator
  class Ctx {
    constructor(fuel, globals) {
      this.fuel = fuel; this.depth = 0; this.globals = globals;
      this.sizes = new WeakMap();   // list or record -> its total size (MAX_SIZE), as grovylib/twig.py's _Ctx
      this.slens = new Map();       // string -> its length in code points (V8 caches a string's hash)
      this.lits = new WeakMap();    // ["lit", ...] node -> its value, decoded once per run
    }
    slen(s) {
      let n = this.slens.get(s);
      if (n === undefined) { n = cplen(s); this.slens.set(s, n); }
      return n;
    }
    size(v) {
      if (isStr(v)) return 1 + this.slen(v);
      if (Array.isArray(v) || isRec(v)) {
        const n = this.sizes.get(v);
        return n !== undefined ? n : this.made(v, true);
      }
      if (v instanceof Unknown) return 1 + this.slen(v.reason) + (v.since !== null ? this.size(v.since) : 0);
      if (v instanceof Err) return 1 + this.slen(v.code) + this.slen(v.message);
      return 1;
    }
    made(v, measure) {
      let n = 1;
      const big = () => new Fatal(new Err("limit", "value too large"));
      if (Array.isArray(v)) {
        for (const x of v) { n += this.size(x); if (n > MAX_SIZE) throw big(); }
      } else {
        for (const k of Object.keys(v)) { n += 1 + this.slen(k) + this.size(v[k]); if (n > MAX_SIZE) throw big(); }
      }
      this.sizes.set(v, n);
      return measure ? n : v;
    }
    strworkList(strs) { let n = 0; for (const x of strs) n += this.slen(x); this.step(Math.floor(n / STR_CHUNK)); }
    strwork(...strs) {
      let n = 0;
      for (const x of strs) n += this.slen(x);
      this.step(Math.floor(n / STR_CHUNK));
    }
    step(n) {
      this.fuel -= n === undefined ? 1 : n;
      if (this.fuel < 0) throw new Fatal(new Err("fuel", "out of fuel"));
    }
    alloc(n) {
      if (n > MAX_SIZE) throw new Fatal(new Err("limit", "value too large"));
      this.step(n);
    }
  }

  const EMPTY = null;   // environments are linked {name, value, parent} nodes
  const extend = (name, value, parent) => ({name, value, parent});

  function lookup(env, name, cx) {   // 1 fuel per ENV_CHUNK names passed over, as _lookup
    let hops = 0;
    while (env !== EMPTY) {
      if (env.name === name) {
        if (hops >= ENV_CHUNK) cx.step(Math.floor(hops / ENV_CHUNK));
        return env.value;
      }
      env = env.parent;
      hops++;
    }
    if (hops >= ENV_CHUNK) cx.step(Math.floor(hops / ENV_CHUNK));
    if (own(cx.globals, name)) return cx.globals[name];
    return new Err("unbound", 'unbound variable "' + quote(name) + '"');
  }

  function ev(e, env, cx) {
    cx.step();
    cx.depth += 1;
    if (cx.depth > MAX_EVAL_DEPTH) throw new Fatal(new Err("limit", "nested too deeply"));
    try {
      return ev1(e, env, cx);
    } finally {
      cx.depth -= 1;
    }
  }

  function ev1(e, env, cx) {
    if (e === null || isBool(e)) return e;
    if (isNum(e)) return norm(e);
    if (isStr(e)) return lookup(env, e, cx);
    const h = e[0];
    if (h === "lit") {   // decoded once, charged for its size each time
      let v = cx.lits.get(e);
      if (v === undefined) { v = decode(e[1]); cx.lits.set(e, v); }
      cx.step(Math.floor(cx.size(v) / STR_CHUNK));
      return v;
    }
    if (h === "list") {
      const out = e.slice(1).map(x => ev(x, env, cx));
      cx.alloc(out.length);
      return cx.made(out);
    }
    if (h === "record") {
      const out = rec();
      for (const [k, x] of e.slice(1)) out[k] = ev(x, env, cx);
      cx.alloc(Object.keys(out).length);
      return mkrec(cx, out);
    }
    if (h === "fn") return new Fn(e[1], e[2], env, []);
    if (h === "call") {
      const args = e.slice(2).map(x => ev(x, env, cx));
      for (const a of args) if (special(a)) return a;
      try {
        return BUILTINS[e[1]](cx, ...args);
      } catch (f) {
        if (f instanceof Fail) return f.err;
        throw f;
      }
    }
    if (h === "apply") {
      const f = ev(e[1], env, cx);
      const args = e.slice(2).map(x => ev(x, env, cx));
      if (special(f)) return f;
      return apply(cx, f, args);
    }
    if (h === ".") return field(ev(e[1], env, cx), e[2]);
    if (h === "?.") {
      const v = ev(e[1], env, cx);
      if (absent(v)) return v;
      return ev(e[3], envNode(e[2], v, env), cx);
    }
    if (h === "index") {
      const v = ev(e[1], env, cx);
      const i = ev(e[2], env, cx);
      if (special(v)) return v;
      if (special(i)) return i;
      if (isStr(i)) cx.strwork(i);
      return index(v, i);
    }
    if (h === "??") {
      const v = ev(e[1], env, cx);
      return absent(v) ? ev(e[2], env, cx) : v;
    }
    if (h === "and" || h === "or") {
      const stop = h === "or";
      const sym = stop ? "||" : "&&";
      const a = ev(e[1], env, cx);
      if (a === stop) return stop;
      if (a === !stop) {
        const b = ev(e[2], env, cx);
        if (isBool(b) || special(b)) return b;
        return new Err("type", sym + ": expected bools, got " + typename(b));
      }
      if (special(a)) {
        const b = ev(e[2], env, cx);
        return b === stop ? stop : a;
      }
      return new Err("type", sym + ": expected bools, got " + typename(a));
    }
    if (h === "not") {
      const v = ev(e[1], env, cx);
      if (special(v) || isBool(v)) return special(v) ? v : !v;
      return new Err("type", "!: expected a bool, got " + typename(v));
    }
    if (h === "neg") {
      const v = ev(e[1], env, cx);
      if (special(v)) return v;
      if (!isNum(v)) return new Err("type", "-: expected a number, got " + typename(v));
      return v ? -v : 0;
    }
    if (BINOPS.includes(h)) {
      const a = ev(e[1], env, cx);
      const b = ev(e[2], env, cx);
      if (special(a)) return a;
      if (special(b)) return b;
      if (h === "+" && ((isStr(a) && isStr(b)) || (Array.isArray(a) && Array.isArray(b)))) {
        cx.alloc((isStr(a) ? cx.slen(a) + cx.slen(b) : a.length + b.length));
        return isStr(a) ? a + b : cx.made(a.concat(b));
      }
      try {
        if (h === "==" || h === "!=") {
          let sp = scan(cx, a, 0);
          if (sp === null) sp = scan(cx, b, 0);
          if (sp !== null) return sp;
          return eq(cx, a, b, 0) === (h === "==");
        }
        if (h === "<" || h === "<=" || h === ">" || h === ">=") return compare(cx, h, a, b);
        return arith(h, a, b);
      } catch (f) {
        if (f instanceof Fail) return f.err;
        throw f;
      }
    }
    if (h === "if") {
      const c = ev(e[1], env, cx);
      if (special(c)) return c;
      if (!isBool(c)) return new Err("type", "if: expected a bool, got " + typename(c));
      return ev(c ? e[2] : e[3], env, cx);
    }
    if (h === "let") {
      const v = ev(e[2], env, cx);
      const env2 = bind(cx, e[1], v, env);
      if (!isEnvResult(env2)) return env2;
      return ev(e[3], env2.env, cx);
    }
    if (h === "match") {
      const v = ev(e[1], env, cx);
      const k = kind(v);
      for (const [akind, pat, body] of e.slice(2)) {
        if (akind !== "_" && akind !== k) continue;
        let env2 = env;
        if (pat !== null) {
          const r = bind(cx, pat, armValue(v), env);
          if (!isEnvResult(r)) return r;
          env2 = r.env;
        }
        return ev(body, env2, cx);
      }
      if (k !== "ok") return v;
      return new Err("no_match", "match: no arm for this value");
    }
    if (h === "is") return e[2].includes(kind(ev(e[1], env, cx)));
    throw new Fatal(new Err("bad_core", "bad core: unknown form " + pyJson(h)));
  }

  // bind() returns {env} (an environment) or an Err/Unknown to return instead
  class EnvResult { constructor(env) { this.env = env; } }
  const isEnvResult = r => r instanceof EnvResult;
  const envNode = (name, value, parent) => extend(name, value, parent);

  function kind(v) {
    return v === null ? "none" : v instanceof Err ? "err" : v instanceof Unknown ? "unknown" : "ok";
  }

  function armValue(v) {
    if (v instanceof Err) { const r = rec(); r.code = v.code; r.message = v.message; return r; }
    if (v instanceof Unknown) { const r = rec(); r.reason = v.reason; if (v.since !== null) r.since = v.since; return r; }
    return v;
  }

  function bind(cx, p, v, env) {   // charged 1 fuel per BIND_CHUNK pattern nodes, as _bind
    const n = [0];
    const r = bind1(p, v, env, n);
    if (n[0] >= BIND_CHUNK) cx.step(Math.floor(n[0] / BIND_CHUNK));
    return r;
  }

  function bind1(p, v, env, n) {
    n[0]++;
    if (isStr(p)) return new EnvResult(extend(p, v, env));
    if (special(v)) return v;
    if (p[0] === "tuple") {
      const k = p.length - 1;
      if (!Array.isArray(v)) return new Err("type", "expected a list of " + k + ", got " + typename(v));
      if (v.length !== k) return new Err("type", "expected a list of " + k + ", got a list of " + v.length);
      for (let i = 0; i < k; i++) {
        const r = bind1(p[i + 1], v[i], env, n);
        if (!isEnvResult(r)) return r;
        env = r.env;
      }
      return new EnvResult(env);
    }
    if (!isRec(v)) return new Err("type", "expected a record, got " + typename(v));
    for (const [k, sub] of p.slice(1)) {
      if (!own(v, k)) return new Err("no_field", 'no field "' + quote(k) + '"');
      const r = bind1(sub, v[k], env, n);
      if (!isEnvResult(r)) return r;
      env = r.env;
    }
    return new EnvResult(env);
  }

  function apply(cx, f, args) {
    if (!(f instanceof Fn)) return new Err("type", "not a function: " + typename(f));
    if (f.bound.length + args.length !== f.params.length) {
      const n = f.params.length - f.bound.length;
      return new Err("arity", "the function takes " + n + " argument" + (n === 1 ? "" : "s") + ", got " + args.length);
    }
    const all = f.bound.concat(args), n = [0];
    let env = f.env, r = null;
    for (let i = 0; i < all.length; i++) {
      r = bind1(f.params[i], all[i], env, n);
      if (!isEnvResult(r)) break;
      env = r.env;
    }
    if (n[0] >= BIND_CHUNK) cx.step(Math.floor(n[0] / BIND_CHUNK));
    if (r !== null && !isEnvResult(r)) return r;
    return ev(f.body, env, cx);
  }

  function mkrec(cx, d) {
    const ks = Object.keys(d);
    if (ks.length === 1 && RESERVED.includes(ks[0])) return new Err("arg", 'a record can\'t have only the key "' + ks[0] + '"');
    return cx.made(d);
  }

  function field(v, f) {
    if (special(v)) return v;
    if (isRec(v)) {
      const k = String(f);
      if (own(v, k)) return v[k];
      return new Err("no_field", 'no field "' + quote(k) + '"');
    }
    if (Array.isArray(v) && isInt(f)) {
      if (f >= v.length) return new Err("index", "index " + f + " out of range (" + v.length + " items)");
      return v[f];
    }
    return new Err("type", "no field ." + f + " on a " + typename(v));
  }

  function index(v, i) {
    if (Array.isArray(v) && isInt(i)) {
      if (i < 0 || i >= v.length) return new Err("index", "index " + i + " out of range (" + v.length + " items)");
      return v[i];
    }
    if (isRec(v) && isStr(i)) {
      if (own(v, i)) return v[i];
      return new Err("no_field", 'no field "' + quote(i) + '"');
    }
    return new Err("type", "[]: can't index a " + typename(v) + " with a " + typename(i));
  }

  function scan(cx, v, d) {   // the first Err or Unknown inside v, or null (as grovylib/twig.py's _scan)
    cx.step();
    if (d > MAX_VALUE_DEPTH) throw new Fatal(new Err("limit", "nested too deeply"));
    if (special(v)) return v;
    if (Array.isArray(v)) {
      for (const x of v) { const sp = scan(cx, x, d + 1); if (sp !== null) return sp; }
    } else if (isRec(v)) {
      for (const k of sortedKeys(v)) { const sp = scan(cx, v[k], d + 1); if (sp !== null) return sp; }
    }
    return null;
  }

  function eq(cx, a, b, d) {
    cx.step();
    if (d > MAX_VALUE_DEPTH) throw new Fatal(new Err("limit", "nested too deeply"));
    if (a instanceof Fn || b instanceof Fn) throw new Fail(new Err("type", "==: can't compare functions"));
    if (isStr(a) && isStr(b)) { cx.strwork(a, b); return a === b; }
    if (a === null || isBool(a) || isStr(a)) return a === b;
    if (isNum(a)) return isNum(b) && a === b;
    if (Array.isArray(a)) {
      if (!Array.isArray(b) || a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (!eq(cx, a[i], b[i], d + 1)) return false;
      return true;
    }
    if (a instanceof Err) return b instanceof Err && a.code === b.code && a.message === b.message;
    if (a instanceof Unknown) {
      return b instanceof Unknown && a.reason === b.reason && ((a.since === null && b.since === null)
        || (a.since !== null && b.since !== null && eq(cx, a.since, b.since, d + 1)));
    }
    if (isRec(a)) {
      if (!isRec(b)) return false;
      const ka = sortedKeys(a);
      if (ka.length !== Object.keys(b).length) return false;
      cx.strworkList(ka);   // matching keys costs their length
      for (const k of ka) if (!own(b, k) || !eq(cx, a[k], b[k], d + 1)) return false;
      return true;
    }
    return false;
  }

  function compare(cx, op, a, b) {
    let c;
    if (isNum(a) && isNum(b)) c = a < b ? -1 : a > b ? 1 : 0;
    else if (isStr(a) && isStr(b)) { cx.strwork(a, b); c = cmpStr(a, b); }
    else return new Err("type", op + ": expected two numbers or two strings, got " + typename(a) + " and " + typename(b));
    return op === "<" ? c < 0 : op === "<=" ? c <= 0 : op === ">" ? c > 0 : c >= 0;
  }

  function arith(op, a, b) {
    if (!(isNum(a) && isNum(b))) {
      if (op === "+") return new Err("type", "+: expected two numbers, strings or lists, got " + typename(a) + " and " + typename(b));
      return new Err("type", op + ": expected two numbers, got " + typename(a) + " and " + typename(b));
    }
    if ((op === "/" || op === "%") && b === 0) return new Err("div_zero", "division by zero");
    const r = op === "+" ? a + b : op === "-" ? a - b : op === "*" ? a * b : op === "/" ? a / b : a % b;
    // every result stays where integers are exact (no silent rounding, no Infinity)
    if (!Number.isFinite(r) || Math.abs(r) > SAFE) return new Err("overflow", "number overflow");
    return norm(r);
  }

  const need = (name, ok, want, v) => { if (!ok) throw new Fail(new Err("type", name + ": expected " + want + ", got " + typename(v))); };
  const list = (name, v) => need(name, Array.isArray(v), "a list", v);
  const fn = (name, v) => need(name, v instanceof Fn, "a function", v);
  const str = (name, v) => need(name, isStr(v), "a string", v);
  const record = (name, v) => need(name, isRec(v), "a record", v);
  const number = (name, v) => need(name, isNum(v), "a number", v);
  const countArg = (name, v) => need(name, isInt(v) && v >= 0, "a non-negative integer", v);

  function boolResult(name, r) {
    if (special(r)) throw new Fail(r);
    if (!isBool(r)) throw new Fail(new Err("type", name + ": expected the function to return a bool, got " + typename(r)));
    return r;
  }

  function log2ceil(n) { let k = 0, p = 1; while (p < n) { p *= 2; k++; } return k; }

  function sortKeys(name, keys) {
    if (keys.every(isNum) || keys.every(isStr)) return;
    throw new Fail(new Err("type", name + ": expected all numbers or all strings to sort by"));
  }
  const cmpKey = (a, b) => isStr(a) ? cmpStr(a, b) : (a < b ? -1 : a > b ? 1 : 0);

  function canon(cx, v, d) {
    cx.step();
    if (d > MAX_VALUE_DEPTH) throw new Fatal(new Err("limit", "nested too deeply"));
    if (v instanceof Fn) throw new Fail(new Err("type", "unique: can't compare functions"));
    if (special(v)) throw new Fail(v);
    if (Array.isArray(v)) return "[" + v.map(x => canon(cx, x, d + 1)).join(",") + "]";
    if (isRec(v)) { cx.strworkList(Object.keys(v)); return "{" + sortedKeys(v).map(k => JSON.stringify(k) + ":" + canon(cx, v[k], d + 1)).join(",") + "}"; }
    if (isNum(v)) return "n" + String(v);
    if (isStr(v)) cx.strwork(v);
    return JSON.stringify(v);
  }

  function sortWork(cx, keys, times) {   // string keys cost their length each time they're compared
    if (keys.length && isStr(keys[0])) {
      let n = 0;
      for (const k of keys) n += Math.floor(cx.slen(k) / STR_CHUNK);
      cx.step(n * Math.max(1, times));
    }
  }

  const B = Object.create(null);
  const NO = {};   // an argument not given (null is a value)

  B.map = (cx, xs, f) => { list("map", xs); fn("map", f); cx.alloc(xs.length); return cx.made(xs.map(x => apply(cx, f, [x]))); };
  B.filter = (cx, xs, f) => {
    list("filter", xs); fn("filter", f);
    const out = xs.filter(x => boolResult("filter", apply(cx, f, [x])));
    cx.alloc(out.length);
    return cx.made(out);
  };
  B.reduce = (cx, xs, init, f) => {
    list("reduce", xs); fn("reduce", f);
    let acc = init;
    for (const x of xs) acc = apply(cx, f, [acc, x]);
    return acc;
  };
  function sortBy(cx, xs, f, name) {
    list(name, xs);
    if (f !== NO) fn(name, f);
    const keys = [];
    for (const x of xs) {
      const k = f !== NO ? apply(cx, f, [x]) : x;
      if (special(k)) return k;
      keys.push(k);
    }
    sortKeys(name, keys);
    const n = xs.length;
    cx.alloc(n);
    cx.step(n * log2ceil(n));
    sortWork(cx, keys, log2ceil(n));
    const order = xs.map((_, i) => i).sort((i, j) => cmpKey(keys[i], keys[j]) || i - j);
    return cx.made(order.map(i => xs[i]));
  }
  B.sort_by = (cx, xs, f) => sortBy(cx, xs, f, "sort_by");
  B.sort = (cx, xs) => sortBy(cx, xs, NO, "sort");
  B.reverse = (cx, xs) => { list("reverse", xs); cx.alloc(xs.length); return cx.made(xs.slice().reverse()); };
  B.take = (cx, xs, n) => { list("take", xs); countArg("take", n); const out = xs.slice(0, n); cx.alloc(out.length); return cx.made(out); };
  B.drop = (cx, xs, n) => { list("drop", xs); countArg("drop", n); const out = xs.slice(n); cx.alloc(out.length); return cx.made(out); };
  B.zip = (cx, a, b) => {
    list("zip", a); list("zip", b);
    const n = Math.min(a.length, b.length);
    cx.alloc(3 * n);
    const out = [];
    for (let i = 0; i < n; i++) out.push(cx.made([a[i], b[i]]));
    return cx.made(out);
  };
  B.flat_map = (cx, xs, f) => {
    list("flat_map", xs); fn("flat_map", f);
    const out = [];
    for (const x of xs) {
      const r = apply(cx, f, [x]);
      if (special(r)) return r;
      need("flat_map", Array.isArray(r), "the function to return a list", r);
      cx.alloc(r.length);
      for (const y of r) out.push(y);
      if (out.length > MAX_SIZE) throw new Fatal(new Err("limit", "value too large"));
    }
    return cx.made(out);
  };
  function decide(name, cx, xs, f, wins) {   // any/all as CEL's exists/all (grovylib/twig.py's _decide)
    list(name, xs); fn(name, f);
    let first = null;
    for (const x of xs) {
      const r = apply(cx, f, [x]);
      if (r === wins) return wins;
      if (r === !wins) continue;
      if (first === null) first = special(r) ? r : new Err("type", name + ": expected the function to return a bool, got " + typename(r));
    }
    return first !== null ? first : !wins;
  }
  B.any = (cx, xs, f) => decide("any", cx, xs, f, true);
  B.all = (cx, xs, f) => decide("all", cx, xs, f, false);
  B.count = (cx, xs, f = NO) => {
    list("count", xs);
    if (f === NO) return xs.length;
    fn("count", f);
    let n = 0;
    for (const x of xs) if (boolResult("count", apply(cx, f, [x]))) n++;
    return n;
  };
  B.sum = (cx, xs) => {
    list("sum", xs);
    let acc = 0;
    for (const x of xs) {
      if (special(x)) return x;
      if (!isNum(x)) throw new Fail(new Err("type", "sum: expected a list of numbers, got a " + typename(x) + " in it"));
      acc = arith("+", acc, x);
      if (special(acc)) return acc;
    }
    return acc;
  };
  function minmax(cx, name, xs) {
    list(name, xs);
    for (const x of xs) if (special(x)) return x;
    if (!xs.length) return null;
    sortKeys(name, xs);
    sortWork(cx, xs, 1);
    let best = xs[0];
    for (const x of xs.slice(1)) if (name === "min" ? cmpKey(x, best) < 0 : cmpKey(x, best) > 0) best = x;
    return best;
  }
  B.min = (cx, xs) => minmax(cx, "min", xs);
  B.max = (cx, xs) => minmax(cx, "max", xs);
  B.group_by = (cx, xs, f) => {
    list("group_by", xs); fn("group_by", f);
    const out = rec();
    for (const x of xs) {
      const k = apply(cx, f, [x]);
      if (special(k)) return k;
      need("group_by", isStr(k), "the function to return a string", k);
      cx.strwork(k);
      if (!own(out, k)) out[k] = [];
      out[k].push(x);
    }
    cx.alloc(xs.length + Object.keys(out).length);
    for (const k of Object.keys(out)) cx.made(out[k]);
    return mkrec(cx, out);
  };
  B.unique = (cx, xs) => {
    list("unique", xs);
    const seen = new Set(), out = [];
    for (const x of xs) {
      const k = canon(cx, x, 0);
      if (!seen.has(k)) { seen.add(k); out.push(x); }
    }
    cx.alloc(out.length);
    return cx.made(out);
  };
  B.range = (cx, a, b = NO) => {
    if (b === NO) { b = a; a = 0; }
    need("range", isInt(a), "an integer", a);
    need("range", isInt(b), "an integer", b);
    const n = Math.max(0, b - a);
    cx.alloc(n);
    const out = [];
    for (let i = a; i < b; i++) out.push(i);
    return cx.made(out);
  };
  B.len = (cx, v) => {
    if (isStr(v)) return cx.slen(v);
    if (Array.isArray(v)) return v.length;
    if (isRec(v)) return Object.keys(v).length;
    throw new Fail(new Err("type", "len: expected a string, list or record, got " + typename(v)));
  };
  B.keys = (cx, r) => { record("keys", r); const ks = sortedKeys(r); cx.alloc(ks.length); return cx.made(ks); };
  B.values = (cx, r) => { record("values", r); const ks = sortedKeys(r); cx.alloc(ks.length); return cx.made(ks.map(k => r[k])); };
  B.entries = (cx, r) => { record("entries", r); const ks = sortedKeys(r); cx.alloc(3 * ks.length); return cx.made(ks.map(k => cx.made([k, r[k]]))); };
  B.merge = (cx, a, b) => {
    record("merge", a); record("merge", b);
    const out = rec();
    for (const k of Object.keys(a)) out[k] = a[k];
    for (const k of Object.keys(b)) out[k] = b[k];
    cx.alloc(Object.keys(out).length);
    return mkrec(cx, out);
  };
  function names(name, ks) {
    list(name, ks);
    for (const k of ks) if (!isStr(k)) throw new Fail(new Err("type", name + ": expected a list of strings, got a " + typename(k) + " in it"));
  }
  B.pick = (cx, r, ks) => {
    record("pick", r); names("pick", ks); cx.strworkList(ks);
    const out = rec();
    for (const k of ks) if (own(r, k)) out[k] = r[k];
    cx.alloc(Object.keys(out).length);
    return mkrec(cx, out);
  };
  B.omit = (cx, r, ks) => {
    record("omit", r); names("omit", ks); cx.strworkList(ks);
    const drop = new Set(ks), out = rec();
    for (const k of Object.keys(r)) if (!drop.has(k)) out[k] = r[k];
    cx.alloc(Object.keys(out).length);
    return mkrec(cx, out);
  };
  B.has = (cx, r, k) => { record("has", r); str("has", k); cx.strwork(k); return own(r, k); };
  B.lower = (cx, s) => { str("lower", s); cx.strwork(s); const out = s.toLowerCase(); cx.alloc(cplen(out)); return out; };
  B.upper = (cx, s) => { str("upper", s); cx.strwork(s); const out = s.toUpperCase(); cx.alloc(cplen(out)); return out; };
  const WS = " \t\n\r\x0b\x0c";
  B.trim = (cx, s) => {
    str("trim", s);
    cx.strwork(s);
    let i = 0, j = s.length;
    while (i < j && WS.includes(s[i])) i++;
    while (j > i && WS.includes(s[j - 1])) j--;
    const out = s.slice(i, j);
    cx.alloc(cplen(out));
    return out;
  };
  B.split = (cx, s, sep) => {
    str("split", s); str("split", sep);
    if (sep === "") return new Err("arg", "split: the separator is empty");
    cx.strwork(s);
    const out = s.split(sep);
    cx.alloc(out.length + cx.slen(s));
    return cx.made(out);
  };
  const grow = (total, n) => {   // a result's length, computed before it's built
    total += n;
    if (total > MAX_SIZE) throw new Fatal(new Err("limit", "value too large"));
    return total;
  };
  B.join = (cx, xs, sep) => {
    names("join", xs); str("join", sep);
    let total = 0;
    for (let i = 0; i < xs.length; i++) total = grow(total, cx.slen(xs[i]) + (i ? cx.slen(sep) : 0));
    cx.alloc(total);
    return xs.join(sep);
  };
  B.contains = (cx, a, b) => {
    if (isStr(a)) { need("contains", isStr(b), "a string to look for", b); cx.strwork(a, b); return a.includes(b); }
    if (Array.isArray(a)) {
      let sp = scan(cx, b, 0);
      if (sp !== null) throw new Fail(sp);
      for (const x of a) {
        sp = scan(cx, x, 0);
        if (sp !== null) throw new Fail(sp);
        if (eq(cx, x, b, 0)) return true;
      }
      return false;
    }
    throw new Fail(new Err("type", "contains: expected a string or a list, got " + typename(a)));
  };
  B.starts_with = (cx, s, p) => { str("starts_with", s); str("starts_with", p); cx.strwork(p); return s.startsWith(p); };
  B.ends_with = (cx, s, p) => { str("ends_with", s); str("ends_with", p); cx.strwork(p); return s.endsWith(p); };
  B.replace = (cx, s, old, nw) => {
    str("replace", s); str("replace", old); str("replace", nw);
    if (old === "") return new Err("arg", "replace: the text to replace is empty");
    cx.strwork(s);
    let count = 0;
    for (let i = s.indexOf(old); i !== -1; i = s.indexOf(old, i + old.length)) count++;
    const total = grow(0, Math.max(0, cx.slen(s) + count * (cx.slen(nw) - cx.slen(old))));
    cx.alloc(total);
    return s.split(old).join(nw);
  };
  B.matches = (cx, s, p) => {
    str("matches", s); str("matches", p);
    let prog;
    try { prog = reCompile(p); } catch (e) { if (e instanceof PatternError) return new Err("arg", "matches: " + e.message); throw e; }
    cx.step((cplen(s) + 1) * (cplen(p) + 1));
    return reSearch(prog, s);
  };
  // glob tokens beside a code point (a number) and a set {neg, items: [[lo, hi]...]}: STAR, ANY
  const G_STAR = {star: true}, G_ANY = {any: true}, SLASH = 47;
  function globCompile(p) {
    const out = [], n = p.length;
    let i = 0;
    while (i < n) {
      const c = p[i];
      if (c === 42) { if (!out.length || out[out.length - 1] !== G_STAR) out.push(G_STAR); i++; }
      else if (c === 63) { out.push(G_ANY); i++; }
      else if (c === 92 && i + 1 < n) { out.push(p[i + 1]); i += 2; }
      else if (c === 91) {
        let j = i + 1, neg = false;
        if (j < n && (p[j] === 33 || p[j] === 94)) { neg = true; j++; }
        const items = [];
        let first = true;
        while (j < n && (p[j] !== 93 || first)) {
          first = false;
          if (p[j] === 92 && j + 1 < n) j++;
          let lo = p[j], hi = lo;
          j++;
          if (j + 1 < n && p[j] === 45 && p[j + 1] !== 93) {
            j++;
            if (p[j] === 92 && j + 1 < n) j++;
            hi = p[j];
            j++;
          }
          items.push([lo, hi]);
        }
        if (j >= n) { out.push(91); i++; }
        else { out.push({neg, items}); i = j + 1; }
      } else { out.push(c); i++; }
    }
    return out;
  }
  const codePoints = s => Array.from(s, ch => ch.codePointAt(0));
  B.glob = (cx, s0, p0) => {
    str("glob", s0); str("glob", p0);
    if (cplen(p0) > MAX_PATTERN) return new Err("arg", "glob: the pattern is over " + MAX_PATTERN + " characters");
    const s = codePoints(s0), toks = globCompile(codePoints(p0));
    const n = s.length, m = toks.length;
    let i = 0, j = 0, steps = 0, star = -1, mark = 0;
    while (i < n) {
      steps++;
      if (steps >= STR_CHUNK) { cx.step(steps); steps = 0; }
      const t = j < m ? toks[j] : null;
      if (t === G_STAR) { star = j; mark = i; j++; continue; }
      if (t !== null) {
        const c = s[i];
        let hit;
        if (typeof t === "number") hit = c === t;
        else if (t === G_ANY) hit = c !== SLASH;
        else {
          steps += t.items.length;
          hit = c !== SLASH && t.items.some(([lo, hi]) => lo <= c && c <= hi) !== t.neg;
        }
        if (hit) { i++; j++; continue; }
      }
      if (star >= 0 && s[mark] !== SLASH) { mark++; i = mark; j = star + 1; continue; }
      cx.step(steps);
      return false;
    }
    while (j < m && toks[j] === G_STAR) j++;
    cx.step(steps);
    return j === m;
  };
  B.str = (cx, v) => {
    if (isStr(v)) return v;
    let out;
    if (v === null) out = "null";
    else if (isBool(v)) out = v ? "true" : "false";
    else if (isNum(v)) out = numstr(v);
    else throw new Fail(new Err("type", "str: expected a number, string, bool or null, got " + typename(v)));
    cx.alloc(out.length);
    return out;
  };
  B.round = (cx, x) => { number("round", x); if (isInt(x)) return x; const s = x < 0 ? -1 : 1; return norm(Math.floor(Math.abs(x) + 0.5) * s); };
  B.floor = (cx, x) => { number("floor", x); return isInt(x) ? x : norm(Math.floor(x)); };
  B.ceil = (cx, x) => { number("ceil", x); return isInt(x) ? x : norm(Math.ceil(x)); };
  B.abs = (cx, x) => { number("abs", x); return norm(Math.abs(x)); };
  B.clamp = (cx, x, lo, hi) => {
    number("clamp", x); number("clamp", lo); number("clamp", hi);
    if (lo > hi) return new Err("arg", "clamp: lo is greater than hi");
    return x < lo ? lo : x > hi ? hi : x;
  };
  const UNITS = [["ms", 0], ["s", 1], ["m", 60], ["h", 3600], ["d", 86400]];
  B.duration = (cx, s) => {
    str("duration", s);
    cx.strwork(s);
    const bad = () => new Err("arg", 'duration: can\'t read "' + quote(s) + '"');
    const digit = c => c >= "0" && c <= "9";
    let i = 0, total = 0, ok = false;
    const n = s.length;
    while (i < n) {
      let j = i;
      while (j < n && digit(s[j])) j++;
      if (j < n && s[j] === "." && j + 1 < n && digit(s[j + 1])) { j++; while (j < n && digit(s[j])) j++; }
      if (j === i) return bad();
      const num = Number(s.slice(i, j));
      let found = false;
      for (const [u, f] of UNITS) {
        if (s.startsWith(u, j)) {
          total += u === "ms" ? num / 1000 : num * f;
          i = j + u.length;
          ok = found = true;
          break;
        }
      }
      if (!found) return bad();
    }
    if (!ok) return bad();
    return norm(total);
  };
  const BYTE_UNITS = "KMGTP";
  B.bytes = (cx, s) => {
    str("bytes", s);
    cx.strwork(s);
    const bad = new Err("arg", 'bytes: can\'t read "' + quote(s) + '" (e.g. "512", "1.5M", "10G")');
    const digit = c => c >= "0" && c <= "9";
    const n = s.length;
    let i = 0;
    while (i < n && digit(s[i])) i++;
    if (i === 0) return bad;
    if (i < n && s[i] === "." && i + 1 < n && digit(s[i + 1])) { i++; while (i < n && digit(s[i])) i++; }
    let num = Number(s.slice(0, i));
    const unit = s.slice(i);
    if (unit !== "" && unit !== "B" && unit !== "b") {
      const k = BYTE_UNITS.indexOf(unit[0].toUpperCase());
      if (k < 0 || !["", "B", "b", "iB", "ib"].includes(unit.slice(1))) return bad;
      num = num * Math.pow(1024, k + 1);
    }
    if (!(num <= SAFE)) return new Err("overflow", 'bytes: "' + quote(s) + '" is too large');
    return norm(Math.floor(num + 0.5));
  };
  B.bind = (cx, f, ...args) => {
    fn("bind", f);
    if (f.bound.length + args.length > f.params.length) {
      const n = f.params.length - f.bound.length;
      return new Err("arity", "bind: the function takes " + n + " argument" + (n === 1 ? "" : "s") + ", got " + args.length);
    }
    if (f.bound.length + args.length >= BIND_CHUNK) cx.step(Math.floor((f.bound.length + args.length) / BIND_CHUNK));
    return new Fn(f.params, f.body, f.env, f.bound.concat(args));
  };
  const BUILTINS = B;

  // ------------------------------------------------------------------------- matches: a linear-time regex subset
  // The same syntax and NFA as grovylib/twig.py (_re_compile, _re_search): O(text × pattern), no backtracking.
  class PatternError { constructor(message) { this.message = message; } }
  const CLS = {d: [[48, 57]], w: [[48, 57], [65, 90], [95, 95], [97, 122]], s: [[9, 13], [32, 32]]};
  const PUNCT = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~";
  const C = ch => ch.codePointAt(0);

  function reCompile(p) {
    const cps = Array.from(p, C);
    if (cps.length > MAX_PATTERN) throw new PatternError("the pattern is over " + MAX_PATTERN + " characters");
    let i = 0, depth = 0;
    const peek = () => i < cps.length ? cps[i] : null;
    const QUANT = {[C("*")]: "star", [C("+")]: "plus", [C("?")]: "quest"};
    function alt() {
      let node = concat();
      while (peek() === C("|")) { i++; node = ["alt", node, concat()]; }
      return node;
    }
    function concat() {
      const items = [];
      while (peek() !== null && peek() !== C("|") && peek() !== C(")")) items.push(repeat());
      return ["cat", items];
    }
    function repeat() {
      let a = atom();
      const c = peek();
      if (c !== null && own(QUANT, c)) {
        i++;
        if (peek() !== null && own(QUANT, peek())) throw new PatternError("nothing to repeat");
        a = [QUANT[c], a];
      }
      return a;
    }
    function escape(inClass) {
      i++;
      const c = peek();
      if (c === null) throw new PatternError("a pattern can't end with \\");
      i++;
      const ch = String.fromCodePoint(c);
      if (own(CLS, ch)) return ["set", CLS[ch], false];
      if (own(CLS, ch.toLowerCase()) && ch !== ch.toLowerCase() && !inClass) return ["set", CLS[ch.toLowerCase()], true];
      if (ch === "n" || ch === "t" || ch === "r") { const v = {n: 10, t: 9, r: 13}[ch]; return ["set", [[v, v]], false]; }
      if (PUNCT.includes(ch)) return ["set", [[c, c]], false];
      throw new PatternError("unknown escape \\" + ch);
    }
    function atom() {
      const c = peek();
      if (c !== null && own(QUANT, c)) throw new PatternError("nothing to repeat");
      if (c === C("{") || c === C("}")) throw new PatternError("{...} repetition isn't supported");
      if (c === C("(")) {
        i++;
        depth++;
        if (depth > 50) throw new PatternError("groups nested too deeply");
        const a = alt();
        depth--;
        if (peek() !== C(")")) throw new PatternError("unbalanced parenthesis");
        i++;
        return a;
      }
      if (c === C(")")) throw new PatternError("unbalanced parenthesis");
      if (c === C("[")) return klass();
      if (c === C(".")) { i++; return ["set", [[0, 0x10ffff]], false]; }
      if (c === C("^")) { i++; return ["bol"]; }
      if (c === C("$")) { i++; return ["eol"]; }
      if (c === C("\\")) return escape(false);
      i++;
      return ["set", [[c, c]], false];
    }
    function klass() {
      i++;
      const neg = peek() === C("^");
      if (neg) i++;
      const ranges = [];
      let first = true;
      for (;;) {
        let c = peek();
        if (c === null) throw new PatternError("unterminated [");
        if (c === C("]") && !first) { i++; break; }
        first = false;
        let lo;
        if (c === C("\\")) {
          const s = escape(true);
          if (s[1].length !== 1 || s[1][0][0] !== s[1][0][1]) { ranges.push(...s[1]); continue; }
          lo = s[1][0][0];
        } else {
          i++;
          lo = c;
        }
        if (peek() === C("-") && i + 1 < cps.length && cps[i + 1] !== C("]")) {
          i++;
          c = peek();
          let hi;
          if (c === C("\\")) {
            const s = escape(true);
            if (s[1].length !== 1 || s[1][0][0] !== s[1][0][1]) throw new PatternError("bad range");
            hi = s[1][0][0];
          } else {
            i++;
            hi = c;
          }
          if (hi < lo) throw new PatternError("bad range");
          ranges.push([lo, hi]);
        } else {
          ranges.push([lo, lo]);
        }
      }
      return ["set", ranges, neg];
    }
    const tree = alt();
    if (i !== cps.length) throw new PatternError("unbalanced parenthesis");
    const prog = [];
    function emit(n) {
      const k = n[0];
      if (k === "cat") for (const x of n[1]) emit(x);
      else if (k === "set") prog.push(["set", n[1], n[2]]);
      else if (k === "bol" || k === "eol") prog.push([k]);
      else if (k === "alt") {
        const split = ["split", prog.length + 1, 0];
        prog.push(split);
        emit(n[1]);
        const jmp = ["jmp", 0];
        prog.push(jmp);
        split[2] = prog.length;
        emit(n[2]);
        jmp[1] = prog.length;
      } else if (k === "star") {
        const start = prog.length;
        const split = ["split", start + 1, 0];
        prog.push(split);
        emit(n[1]);
        prog.push(["jmp", start]);
        split[2] = prog.length;
      } else if (k === "plus") {
        const start = prog.length;
        emit(n[1]);
        prog.push(["split", start, prog.length + 1]);
      } else if (k === "quest") {
        const split = ["split", prog.length + 1, 0];
        prog.push(split);
        emit(n[1]);
        split[2] = prog.length;
      }
    }
    emit(tree);
    prog.push(["match"]);
    return prog;
  }

  function reSearch(prog, s) {
    const cps = Array.from(s, C);
    const n = cps.length;
    function closure(states, pcs, pos) {
      const stack = pcs.slice();
      while (stack.length) {
        const pc = stack.pop();
        if (states.has(pc)) continue;
        states.add(pc);
        const ins = prog[pc];
        if (ins[0] === "jmp") stack.push(ins[1]);
        else if (ins[0] === "split") { stack.push(ins[2]); stack.push(ins[1]); }
        else if (ins[0] === "bol") { if (pos === 0) stack.push(pc + 1); }
        else if (ins[0] === "eol") { if (pos === n) stack.push(pc + 1); }
      }
    }
    let cur = new Set();
    closure(cur, [0], 0);
    for (let i = 0; i <= n; i++) {
      for (const pc of cur) if (prog[pc][0] === "match") return true;
      if (i === n) break;
      const c = cps[i];
      const next = [];
      for (const pc of cur) {
        const ins = prog[pc];
        if (ins[0] === "set" && ins[1].some(([lo, hi]) => lo <= c && c <= hi) !== ins[2]) next.push(pc + 1);
      }
      cur = new Set();
      next.push(0);
      closure(cur, next, i + 1);
    }
    return false;
  }

  // ------------------------------------------------------------------------------------------------- running
  function run(core, opts) {   // never throws
    try {
      return run1(core, opts || {});
    } catch (err) {
      if (err instanceof RangeError) return encode(new Err("limit", /call stack/i.test(err.message) ? "nested too deeply" : "value too large"));
      return {"$err": {code: "internal", message: "internal error"}};
    }
  }

  function run1(core, opts) {
    let e;
    try { e = validate(core); } catch (err) {
      if (err instanceof Error && err.message.startsWith("bad core: ")) return encode(new Err("bad_core", err.message));
      throw err;
    }
    let g, arg = NO;
    try {
      g = opts.env !== undefined && opts.env !== null ? decode(opts.env) : rec();
      if (!isRec(g)) throw new DecodeError("env must be a record");
      if (own(opts, "input")) arg = decode(opts.input);
    } catch (err) {
      if (err instanceof DecodeError) return encode(new Err("bad_input", "bad input: " + err.message));
      throw err;
    }
    const cx = new Ctx(opts.fuel === undefined ? DEFAULT_FUEL : opts.fuel, g);
    try {
      let v = ev(e, EMPTY, cx);
      if (arg !== NO && !special(v)) v = apply(cx, v, [arg]);
      cx.size(v);   // every value built was measured; this bounds what encoding writes whatever it is
      return encode(v);
    } catch (err) {
      if (err instanceof Fatal || err instanceof Fail) return encode(err.err);
      throw err;
    }
  }

  const api = {VERSION, DEFAULT_FUEL, ARITY, run, validate, decode, encode, dumps, numstr};
  (typeof window !== "undefined" ? window : globalThis).grovyTwig = Object.freeze(api);
})();
