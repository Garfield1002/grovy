"""twig: grovy's small pure expression language (docs/commands.md §5; what's built: docs/DESIGN.md → "twig").

One parser (here), two evaluators (here and extensions/twig.js) that must agree exactly: tests/twig_conformance.json
is run against both by tests/test_twig.py. The semantics are defined on the core (JSON S-expressions); the text
syntax only desugars to it.

    compile(src)            text -> core ["twig", 1, expr] (raises TwigError with line/col)
    parse(src)              (core, positions): positions maps id(core node) -> (line, col), for check()
    run(core, ...)          evaluate, apply to an input, return JSON (runtime failures are {"$err": ...} values)
    check(core, input=, env=, positions=)   type-check against grovy schemas (schema.py): a list of errors
    to_text(core)           core -> text

The evaluator below is mirrored line for line by extensions/twig.js: fuel is charged at the same places in both, so
any change here is a change there too (and a conformance case).
"""
import json
import math
import re

from . import schema

VERSION = 1
SAFE = 2 ** 53 - 1            # numbers are IEEE doubles (as in JS); an integer is one that's integral and within this
DEFAULT_FUEL = 1_000_000
MAX_SIZE = 1_000_000          # a value's total size: 1 per value, list or record node, plus characters of strings and
                              # keys, nested, a part shared n times counted n times (what encoding it would write)
MAX_FLOAT_INT = 2 ** 1024 - 2 ** 970   # an integer this large has no float (it rounds to 2**1024): "number too large"
MAX_CORE_SIZE = 1_000_000     # a core's size: its nodes plus the characters of its strings and literals
QUOTE_MAX = 200               # user text quoted in an error message is cut to this many characters
STR_CHUNK = 64                # string work (compare, search, hash) costs 1 fuel per this many characters
MAX_EVAL_DEPTH = 200          # nested evaluation (function calls included): (x => x(x))(x => x(x)) stops here
MAX_CORE_DEPTH = 100          # nesting of the core itself
MAX_VALUE_DEPTH = 64          # nesting of values compared, passed in or returned
MAX_SOURCE = 65536
MAX_PATTERN = 1000
ENV_CHUNK = 16                # looking a name up: 1 fuel per this many names passed over on the way
BIND_CHUNK = 4                # binding: 1 fuel per this many pattern nodes (names, [..], {..}) bound
RESERVED = ("$err", "$unknown", "$fn")   # a record whose only key is one of these would read back as something else

# Built-in functions: name -> (fewest, most arguments; None = any number). Only ever added to (Compatibility).
ARITY = {
    "map": (2, 2), "filter": (2, 2), "reduce": (3, 3), "sort_by": (2, 2), "sort": (1, 1), "reverse": (1, 1),
    "take": (2, 2), "drop": (2, 2), "zip": (2, 2), "flat_map": (2, 2), "any": (2, 2), "all": (2, 2),
    "count": (1, 2), "sum": (1, 1), "min": (1, 1), "max": (1, 1), "group_by": (2, 2), "unique": (1, 1),
    "range": (1, 2), "len": (1, 1),
    "keys": (1, 1), "values": (1, 1), "entries": (1, 1), "merge": (2, 2), "pick": (2, 2), "omit": (2, 2),
    "has": (2, 2),
    "lower": (1, 1), "upper": (1, 1), "trim": (1, 1), "split": (2, 2), "join": (2, 2), "contains": (2, 2),
    "starts_with": (2, 2), "ends_with": (2, 2), "replace": (3, 3), "matches": (2, 2), "glob": (2, 2), "str": (1, 1),
    "round": (1, 1), "floor": (1, 1), "ceil": (1, 1), "abs": (1, 1), "clamp": (3, 3), "duration": (1, 1),
    "bytes": (1, 1), "bind": (2, None),
}
# The parameters of built-ins that take a function: `_` boundaries (by position, the receiver or piped value is 0).
FN_PARAMS = {"map": (1,), "filter": (1,), "sort_by": (1,), "flat_map": (1,), "any": (1,), "all": (1,),
             "count": (1,), "group_by": (1,), "reduce": (2,), "bind": (0,)}
BINOPS = ("+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=")
KINDS = ("ok", "err", "unknown", "none")


# ---------------------------------------------------------------------------------------------------------- values

class Err:
    """A runtime failure as a value: {"$err": {"code", "message"}}."""
    __slots__ = ("code", "message")

    def __init__(self, code, message):
        self.code, self.message = code, message

    def __repr__(self):
        return f"Err({self.code!r}, {self.message!r})"


class Unknown:
    """We don't know right now: {"$unknown": {"reason", "since"?}}. twig can't make one, only pass one on."""
    __slots__ = ("reason", "since")

    def __init__(self, reason, since=None):
        self.reason, self.since = reason, since


class Fn:
    """A function value: a lambda's parameters, body and environment, plus the arguments bind() gave it."""
    __slots__ = ("params", "body", "env", "bound")

    def __init__(self, params, body, env, bound=()):
        self.params, self.body, self.env, self.bound = params, body, env, tuple(bound)


class _Fatal(Exception):
    """Out of fuel, too large, too deep: ends the whole evaluation (nothing may catch it, ?? included)."""

    def __init__(self, err):
        super().__init__(err.message)
        self.err = err


class _Fail(Exception):
    """A failure deep in a helper (comparing functions), turned into an Err value by the builtin call."""

    def __init__(self, err):
        super().__init__("twig failure")
        self.err = err


_NO = object()   # an argument not given (null is a value)


class CoreError(ValueError):
    pass


class DecodeError(ValueError):
    pass


def _quote(s):
    """User text inside an error message, cut short: an error can't carry a copy of a huge string."""
    return s if len(s) <= QUOTE_MAX else s[:QUOTE_MAX] + "…"


def _special(v):
    return isinstance(v, (Err, Unknown))


def _absent(v):
    return v is None or isinstance(v, (Err, Unknown))


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _norm(x):
    """One representation per number, the one JS has: integral and safe -> int, else float; no -0, inf or NaN."""
    if isinstance(x, int):
        if -SAFE <= x <= SAFE:
            return x
        if -MAX_FLOAT_INT < x < MAX_FLOAT_INT:
            return float(x)
        raise _Fail(Err("overflow", "number overflow"))
    if not math.isfinite(x):
        raise _Fail(Err("overflow", "number overflow"))
    if x.is_integer() and -SAFE <= x <= SAFE:
        return int(x)
    return x


def typename(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if _num(v):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "record"
    if isinstance(v, Fn):
        return "function"
    if isinstance(v, Err):
        return "err"
    if isinstance(v, Unknown):
        return "unknown"
    return "?"


def _well_formed(s):
    """Lone surrogates (possible in JSON) become U+FFFD, as JS's toWellFormed() does: then both sides count alike."""
    if any(0xD800 <= ord(c) <= 0xDFFF for c in s):
        return "".join("�" if 0xD800 <= ord(c) <= 0xDFFF else c for c in s)
    return s


def numstr(x):
    """A number as JS's String(x) writes it (so both evaluators' str() agree)."""
    if isinstance(x, int):
        return str(x)
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    r = repr(abs(x))
    mant, _, exp = r.partition("e")
    ip, _, fp = mant.partition(".")
    raw = ip + fp
    stripped = raw.lstrip("0")
    n = len(ip) + (int(exp) if exp else 0) - (len(raw) - len(stripped))
    digits = stripped.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        out = digits + "0" * (n - k)
    elif 0 < n <= 21:
        out = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        out = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + out


def decode(j, _depth=0):
    """JSON -> twig value. {"$err": {code, message}} and {"$unknown": {reason, since?}} are the special values."""
    if _depth > MAX_VALUE_DEPTH:
        raise DecodeError("nested too deeply")
    if j is None or isinstance(j, bool):
        return j
    if isinstance(j, (int, float)):
        if isinstance(j, float) and math.isnan(j):
            raise DecodeError("not a finite number")
        if (isinstance(j, float) and not math.isfinite(j)) or (isinstance(j, int) and not -MAX_FLOAT_INT < j < MAX_FLOAT_INT):
            raise DecodeError("number too large")
        return _norm(j)
    if isinstance(j, str):
        return _well_formed(j)
    if isinstance(j, list):
        return [decode(x, _depth + 1) for x in j]
    if isinstance(j, dict):
        if len(j) == 1:
            (k, v), = j.items()
            if k == "$err":
                if not (isinstance(v, dict) and isinstance(v.get("code"), str) and isinstance(v.get("message"), str)):
                    raise DecodeError("$err needs a code and a message")
                return Err(_well_formed(v["code"]), _well_formed(v["message"]))
            if k == "$unknown":
                if not (isinstance(v, dict) and isinstance(v.get("reason"), str)):
                    raise DecodeError("$unknown needs a reason")
                return Unknown(_well_formed(v["reason"]), decode(v["since"], _depth + 1) if "since" in v else None)
            if k == "$fn":
                raise DecodeError("functions can't be passed in")
        return {_well_formed(k): decode(v, _depth + 1) for k, v in j.items()}
    raise DecodeError(f"not JSON: {type(j).__name__}")


def encode(v, _depth=0):
    """twig value -> JSON (a function is {"$fn": arguments it still takes})."""
    if _depth > MAX_VALUE_DEPTH:
        raise _Fatal(Err("limit", "nested too deeply"))
    if isinstance(v, list):
        return [encode(x, _depth + 1) for x in v]
    if isinstance(v, dict):
        return {k: encode(v[k], _depth + 1) for k in sorted(v)}
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e21:
        return int(v)   # 9007199254740992, not 9007199254740992.0: the digits JS writes (from 1e21 on, both use e+)
    if isinstance(v, Err):
        return {"$err": {"code": v.code, "message": v.message}}
    if isinstance(v, Unknown):
        u = {"reason": v.reason}
        if v.since is not None:
            u["since"] = encode(v.since, _depth + 1)
        return {"$unknown": u}
    if isinstance(v, Fn):
        return {"$fn": len(v.params) - len(v.bound)}
    return v


def dumps(j):
    """Canonical JSON text of an encoded value, byte for byte what extensions/twig.js's dumps() writes: keys sorted in
    code point order, no spaces, numbers as JS writes them, strings as JSON.stringify escapes them (results can be
    hashed or compared as text)."""
    if j is None or isinstance(j, bool):
        return json.dumps(j)
    if isinstance(j, (int, float)):
        return numstr(_norm(j))
    if isinstance(j, str):
        return json.dumps(j, ensure_ascii=False)
    if isinstance(j, list):
        return "[" + ",".join(dumps(x) for x in j) + "]"
    return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + dumps(j[k]) for k in sorted(j)) + "}"


# ------------------------------------------------------------------------------------------------------- the lexer

class TwigError(ValueError):
    """A parse or type error, with where (1-based line and column, in characters)."""

    def __init__(self, message, line=None, col=None):
        super().__init__(f"{line}:{col}: {message}" if line else message)
        self.message, self.line, self.col = message, line, col

    def to_json(self):
        return {"message": self.message, "line": self.line, "col": self.col}


KEYWORDS = {"let", "match", "is", "true", "false", "null"}
PUNCT2 = ("=>", "|>", "?.", "??", "==", "!=", "<=", ">=", "&&", "||")
PUNCT1 = set("+-*/%<>!?:.,()[]{};|=")
_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "/": "/", "\\": "\\", '"': '"', "'": "'", "0": "\0"}


class _Tok:
    __slots__ = ("kind", "value", "line", "col")

    def __init__(self, kind, value, line, col):
        self.kind, self.value, self.line, self.col = kind, value, line, col

    def __repr__(self):
        return f"{self.kind}:{self.value!r}@{self.line}:{self.col}"


def _ident_start(c):
    return c == "_" or ("a" <= c <= "z") or ("A" <= c <= "Z")


def _ident_char(c):
    return _ident_start(c) or c.isdigit() and c.isascii()


def lex(src):
    toks = []
    i, line, ls = 0, 1, 0
    n = len(src)

    def err(msg, at=None):
        at = i if at is None else at
        raise TwigError(msg, line, at - ls + 1)

    while True:
        while i < n:
            c = src[i]
            if c == "\n":
                i += 1
                line, ls = line + 1, i
            elif c in " \t\r":
                i += 1
            elif src.startswith("//", i):
                while i < n and src[i] != "\n":
                    i += 1
            else:
                break
        if i >= n:
            toks.append(_Tok("eof", None, line, i - ls + 1))
            return toks
        c, start, col = src[i], i, i - ls + 1
        member = toks and toks[-1].kind == "op" and toks[-1].value in (".", "?.")
        if c.isascii() and c.isdigit():
            while i < n and src[i].isascii() and src[i].isdigit():
                i += 1
            if i - start > 400:
                err("number too large", start)
            if member:   # after a member '.', only an integer: t.0.1 is two fields
                if int(src[start:i]) > SAFE:
                    err("number too large", start)
                toks.append(_Tok("num", int(src[start:i]), line, col))
                continue
            isfloat = False
            if i + 1 < n and src[i] == "." and src[i + 1].isascii() and src[i + 1].isdigit():
                isfloat = True
                i += 1
                while i < n and src[i].isascii() and src[i].isdigit():
                    i += 1
            if i < n and src[i] in "eE":
                j = i + 1
                if j < n and src[j] in "+-":
                    j += 1
                if j < n and src[j].isascii() and src[j].isdigit():
                    isfloat = True
                    i = j
                    while i < n and src[i].isascii() and src[i].isdigit():
                        i += 1
            text = src[start:i]
            if len(text) > 400:
                err("number too large", start)
            if isfloat:
                v = float(text)
                if not math.isfinite(v):
                    err("number too large", start)
                toks.append(_Tok("num", _norm(v), line, col))
            else:
                if int(text) >= MAX_FLOAT_INT:
                    err("number too large", start)
                toks.append(_Tok("num", _norm(int(text)), line, col))
            continue
        if _ident_start(c):
            while i < n and _ident_char(src[i]):
                i += 1
            text = src[start:i]
            toks.append(_Tok("under" if text == "_" else "name", text, line, col))
            continue
        if c in "\"'":
            q = c
            i += 1
            out = []
            while True:
                if i >= n or src[i] == "\n":
                    err("unterminated string", start)
                c = src[i]
                if c == q:
                    i += 1
                    break
                if c != "\\":
                    out.append(c)
                    i += 1
                    continue
                if i + 1 >= n:
                    err("unterminated string", start)
                e = src[i + 1]
                if e in _ESC:
                    out.append(_ESC[e])
                    i += 2
                elif e == "u":
                    at = i
                    cp, i = _lex_u(src, i, err)
                    if 0xD800 <= cp <= 0xDBFF and src.startswith("\\u", i):
                        lo, j = _lex_u(src, i, err)
                        if 0xDC00 <= lo <= 0xDFFF:
                            cp, i = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00), j
                    if 0xD800 <= cp <= 0xDFFF:
                        err("a lone surrogate in a string", at)
                    out.append(chr(cp))
                else:
                    err(f"unknown escape \\{e}", i)
            toks.append(_Tok("str", "".join(out), line, col))
            continue
        two = src[i:i + 2]
        if two in PUNCT2:
            toks.append(_Tok("op", two, line, col))
            i += 2
            continue
        if c in PUNCT1:
            toks.append(_Tok("op", c, line, col))
            i += 1
            continue
        err(f"unexpected character {c!r}")


def _lex_u(src, i, err):
    """\\uXXXX or \\u{X...} at src[i]; returns (code point, index after)."""
    if src.startswith("{", i + 2):
        j = src.find("}", i + 3)
        h = src[i + 3:j] if j > 0 else ""
        if not (1 <= len(h) <= 6 and all(c in "0123456789abcdefABCDEF" for c in h)) or int(h, 16) > 0x10FFFF:
            err("bad \\u{...} escape", i)
        return int(h, 16), j + 1
    h = src[i + 2:i + 6]
    if len(h) != 4 or not all(c in "0123456789abcdefABCDEF" for c in h):
        err("bad \\u escape", i)
    return int(h, 16), i + 6


# ------------------------------------------------------------------------------------------------------ the parser

# binary operators: token -> (precedence, core head); higher binds tighter. ?? sits below + and above comparisons
# (as in Swift and Kotlin), so `s.used ?? 0 > 90` is `(s.used ?? 0) > 90`.
_BIN = {"||": (3, "or"), "&&": (4, "and"), "==": (5, "=="), "!=": (5, "!="), "<": (6, "<"), "<=": (6, "<="),
        ">": (6, ">"), ">=": (6, ">="), "??": (7, "??"), "+": (8, "+"), "-": (8, "-"), "*": (9, "*"),
        "/": (9, "/"), "%": (9, "%")}
_P_IS = 5


class _Parser:
    def __init__(self, src):
        if len(src) > MAX_SOURCE:
            raise TwigError(f"the source is over {MAX_SOURCE} characters", 1, 1)
        self.t = lex(src)
        self.i = 0
        self.scopes = []          # names bound around here (lambda params, let, match arms, ?. temporaries)
        self.frames = []          # `_` placeholder frames, one per boundary: [used]
        self.pos = {}             # id(node) -> (line, col)
        self.keep = []            # every positioned node stays alive, so no id is reused
        self.gensym = 0
        self.depth = 0

    # tokens
    def peek(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)]

    def next(self):
        t = self.t[self.i]
        if t.kind != "eof":
            self.i += 1
        return t

    def at(self, v, k=0):
        t = self.peek(k)
        return t.kind == "op" and t.value == v

    def at_name(self, v):
        t = self.peek()
        return t.kind == "name" and t.value == v

    def expect(self, v):
        if not self.at(v):
            self.fail(f"expected {v!r}" + self.got())
        return self.next()

    def got(self):
        t = self.peek()
        return ", got the end" if t.kind == "eof" else f", got {t.value!r}" if t.kind != "str" else ", got a string"

    def fail(self, msg, tok=None):
        tok = tok or self.peek()
        raise TwigError(msg, tok.line, tok.col)

    def node(self, tok, *items):
        n = list(items)
        self.pos[id(n)] = (tok.line, tok.col)
        self.keep.append(n)
        return n

    def local(self, name):
        return any(name in s for s in self.scopes)

    def enter(self):
        self.depth += 1
        if self.depth > MAX_CORE_DEPTH:
            self.fail(f"nested too deeply (over {MAX_CORE_DEPTH} levels)")

    def leave(self):
        self.depth -= 1

    # The `_` rule (DESIGN.md → "twig"): `_` expands at the innermost enclosing boundary, a place that takes a
    # function: a built-in's function parameter (FN_PARAMS), an argument of an applied function, the right side of
    # `|>` when it's applied; or over the whole expression. A built-in's value arguments and a method's receiver are
    # transparent. `_` inside an explicit lambda's body or a let's value (outside any inner boundary) is an error:
    # it would silently mean something else than it reads.
    def boundary(self, parse, bare):
        """bare: what a bare `_` as the whole thing means: "error" (a function was expected: `xs.all(_)`) or
        "propagate" (it belongs to the boundary outside: `f(_)` is `x => f(x)`)."""
        self.frames.append(["boundary", None])
        e = parse()
        used = self.frames.pop()[1]
        if not used:
            return e
        if e == "_":
            if bare == "error":
                self.fail("_ alone isn't a function here: write x => x (or name what you mean)", used)
            if self.frames:
                self.underscore(used)
                return e
        n = ["fn", ["_"], e]
        n = ["fn", ["_"], e]
        if isinstance(e, list) and id(e) in self.pos:
            self.pos[id(n)] = self.pos[id(e)]
            self.keep.append(n)
        return n

    def underscore(self, tok):
        """A `_` at tok belongs to the innermost frame."""
        fr = self.frames[-1]
        if fr[0] == "lambda":
            self.fail("inside `x => …`, name the outer value instead of `_` (or write `_` where a function is "
                      "expected)", tok)
        if fr[0] == "let":
            self.fail("`_` in a let's value: name the value (x => let …) or write the function out", tok)
        if fr[1] is None:
            fr[1] = tok

    def forbid(self, kind, parse):
        self.frames.append([kind, None])
        try:
            return parse()
        finally:
            self.frames.pop()

    def top(self):
        e = self.boundary(self.expr, "propagate")
        if self.peek().kind != "eof":
            self.fail("unexpected " + repr(self.peek().value) if self.peek().kind != "str" else "unexpected string")
        return e

    def expr(self):
        self.enter()
        if self.at_name("let"):
            e = self.let()
        elif self.lambda_ahead():
            e = self.lambda_()
        else:
            e = self.pipe()
        self.leave()
        return e

    def lambda_ahead(self):
        t = self.peek()
        if (t.kind == "name" and t.value not in KEYWORDS) or t.kind == "under":
            return self.at("=>", 1)
        if not self.at("("):
            return False
        depth, k = 0, 0
        while True:
            t = self.peek(k)
            if t.kind == "eof":
                return False
            if t.kind == "op" and t.value in "([{":
                depth += 1
            elif t.kind == "op" and t.value in ")]}":
                depth -= 1
                if depth == 0:
                    return self.at("=>", k + 1)
            k += 1

    def lambda_(self):
        start = self.peek()
        names = []
        if start.kind == "under":   # `_ => e`: the placeholder's function written out (`_ => _` is the identity);
            self.next()             # its body is a boundary of its own, as `e` alone would be
            self.expect("=>")
            self.frames.append(["boundary", None])
            try:
                body = self.expr()
            finally:
                self.frames.pop()
            return self.node(start, "fn", ["_"], body)
        if start.kind == "name":
            params = [self.pattern(names)]
        else:
            self.expect("(")
            params = []
            while not self.at(")"):
                params.append(self.pattern(names))
                if not self.at(")"):
                    self.expect(",")
            self.next()
        self.expect("=>")
        self.scopes.append(set(names))
        body = self.forbid("lambda", self.expr)
        self.scopes.pop()
        return self.node(start, "fn", params, body)

    def pattern(self, names):
        self.enter()
        p = self.pattern1(names)
        self.leave()
        return p

    def pattern1(self, names):
        t = self.next()
        if t.kind == "name" and t.value not in KEYWORDS:
            if t.value in names:
                self.fail(f"{t.value} is bound twice", t)
            names.append(t.value)
            return t.value
        if t.kind == "op" and t.value == "[":
            items = []
            while not self.at("]"):
                items.append(self.pattern(names))
                if not self.at("]"):
                    self.expect(",")
            self.next()
            return ["tuple", *items]
        if t.kind == "op" and t.value == "{":
            fields = []
            while not self.at("}"):
                k = self.next()
                if k.kind not in ("name", "str"):
                    self.fail("expected a field name", k)
                if self.at(":"):
                    self.next()
                    p = self.pattern(names)
                else:
                    if k.kind != "name" or k.value in KEYWORDS:
                        self.fail("expected ':' and a name to bind", self.peek())
                    if k.value in names:
                        self.fail(f"{k.value} is bound twice", k)
                    names.append(k.value)
                    p = k.value
                fields.append([k.value, p])
                if not self.at("}"):
                    self.expect(",")
            self.next()
            return ["fields", *fields]
        if t.kind == "under":
            self.fail("_ can't be a parameter here: name it (or write `_ => …` for a one-parameter function)", t)
        self.fail("expected a name, [a, b] or {a, b}", t)

    def let(self):
        start = self.next()
        names = []
        p = self.pattern(names)
        self.expect("=")
        v = self.forbid("let", self.expr)
        self.expect(";")
        self.scopes.append(set(names))
        body = self.expr()
        self.scopes.pop()
        return self.node(start, "let", p, v, body)

    def pipe(self):
        e = self.ternary()
        while self.at("|>"):
            tok = self.next()
            t = self.peek()
            if t.kind == "name" and t.value in ARITY and not self.local(t.value):
                self.next()   # `x |> take(5)` is take(x, 5); `x |> len` is len(x)
                args = self.args(t.value, 1) if self.at("(") else []
                self.arity(t, len(args) + 1)
                e = self.node(tok, "call", t.value, e, *args)
            else:
                f = self.boundary(lambda: self.lambda_() if self.lambda_ahead() else self.postfix(self.primary()),
                                  "error")
                e = self.node(tok, "apply", f, e)
        return e

    def ternary(self):
        c = self.binary(3)
        if not self.at("?"):
            return c
        tok = self.next()
        a = self.branch()
        self.expect(":")
        b = self.branch()
        return self.node(tok, "if", c, a, b)

    def branch(self):
        self.enter()
        e = self.lambda_() if self.lambda_ahead() else self.ternary()
        self.leave()
        return e

    def binary(self, minp):
        left = self.unary()
        while True:
            t = self.peek()
            if t.kind == "name" and t.value == "is" and _P_IS >= minp:
                self.next()
                kinds = [self.is_kind([])]
                while self.at("|"):
                    self.next()
                    kinds.append(self.is_kind(kinds))
                left = self.node(t, "is", left, kinds)
                continue
            if t.kind == "op" and t.value in _BIN:
                p, op = _BIN[t.value]
                if p < minp:
                    break
                self.next()
                self.enter()
                right = self.binary(p if op == "??" else p + 1)
                self.leave()
                left = self.node(t, op, left, right)
                continue
            break
        return left

    def is_kind(self, seen):
        t = self.next()
        if t.kind != "name" or t.value not in KINDS:
            self.fail("expected ok, err, unknown or none", t)
        if t.value in seen:   # so an `is` lists at most the four kinds (its cost is charged as a constant)
            self.fail(f"{t.value} is listed twice", t)
        return t.value

    def unary(self):
        t = self.peek()
        if t.kind == "op" and t.value in ("!", "-"):
            self.next()
            self.enter()
            e = self.unary()
            self.leave()
            if t.value == "-" and _num(e):
                return _norm(-e) if e else 0
            return self.node(t, "not" if t.value == "!" else "neg", e)
        return self.postfix(self.primary())

    def postfix(self, e):
        while True:
            t = self.peek()
            if t.kind != "op":
                return e
            if t.value == ".":
                self.next()
                e = self.member(e, t)
            elif t.value == "?.":
                self.next()
                self.gensym += 1
                tmp = f"${self.gensym}"
                self.scopes.append({tmp})
                self.enter()
                chain = self.postfix(self.member(tmp, t))
                self.leave()
                self.scopes.pop()
                return self.node(t, "?.", e, tmp, chain)
            elif t.value == "[":
                self.next()
                i = self.expr()
                self.expect("]")
                e = self.node(t, "index", e, i)
            elif t.value == "(":
                args = self.args()
                e = self.node(t, "apply", e, *args)
            else:
                return e

    def member(self, e, dot):
        n = self.next()
        if n.kind == "num":
            return self.node(n, ".", e, n.value)
        if n.kind != "name":
            self.fail("expected a field name after " + dot.value, n)
        if self.at("("):
            if n.value not in ARITY:
                self.fail(f'no function "{n.value}"' + _near_msg(n.value, ARITY)
                          + f": to call a function in a field, write (x.{n.value})(...)", n)
            args = self.args(n.value, 1)
            self.arity(n, len(args) + 1)
            return self.node(n, "call", n.value, e, *args)
        return self.node(n, ".", e, n.value)

    def args(self, builtin=None, offset=0):
        """Arguments: of a built-in (its function parameters are boundaries, the rest transparent; offset is the
        position of the first, after a receiver or a piped value), or of an applied function (all boundaries)."""
        self.expect("(")
        args = []
        fns = FN_PARAMS.get(builtin, ())
        while not self.at(")"):
            if builtin is None:
                args.append(self.boundary(self.expr, "propagate"))
            elif offset + len(args) in fns:
                args.append(self.boundary(self.expr, "error"))
            else:
                args.append(self.expr())
            if not self.at(")"):
                self.expect(",")
        self.next()
        return args

    def arity(self, tok, n):
        lo, hi = ARITY[tok.value]
        if n < lo or (hi is not None and n > hi):
            want = f"{lo}" if lo == hi else f"{lo} to {hi}" if hi is not None else f"at least {lo}"
            self.fail(f"{tok.value} takes {want} argument{'s' if want != '1' else ''}, got {n}", tok)

    def primary(self):
        t = self.next()
        if t.kind == "num":
            return t.value
        if t.kind == "str":
            return self.node(t, "lit", t.value)
        if t.kind == "under":
            if not self.frames:
                self.fail("_ isn't allowed here", t)
            self.underscore(t)
            return "_"
        if t.kind == "op":
            if t.value == "(":
                e = self.expr()
                self.expect(")")
                return e
            if t.value == "[":
                items = []
                self.enter()
                while not self.at("]"):
                    items.append(self.expr())
                    if not self.at("]"):
                        self.expect(",")
                self.next()
                self.leave()
                return self.node(t, "list", *items)
            if t.value == "{":
                return self.record(t)
            self.fail(f"unexpected {t.value!r}", t)
        if t.kind == "name":
            v = t.value
            if v in ("true", "false"):
                return v == "true"
            if v == "null":
                return None
            if v == "match":
                return self.match(t)
            if v in ("let", "is"):
                self.fail(f"unexpected {v!r}" + (": a let goes at the start of an expression (or in parentheses)"
                                                  if v == "let" else ""), t)
            if self.at("("):
                if self.local(v):
                    args = self.args()
                    return self.node(t, "apply", v, *args)
                if v in ARITY:
                    args = self.args(v, 0)
                    self.arity(t, len(args))
                    return self.node(t, "call", v, *args)
                self.fail(f'unknown function "{v}"' + _near_msg(v, ARITY), t)
            if not self.local(v) and v in ARITY:
                self.fail(f"{v} is a function: call it, as in {v}(x) or {v}(_)", t)
            return v
        self.fail("unexpected end" if t.kind == "eof" else "unexpected token", t)

    def record(self, start):
        fields, seen = [], set()
        self.enter()
        while not self.at("}"):
            k = self.next()
            if k.kind not in ("name", "str"):
                self.fail("expected a field name", k)
            if k.value in seen:
                self.fail(f'field "{k.value}" given twice', k)
            seen.add(k.value)
            if self.at(":"):
                self.next()
                v = self.expr()
            elif k.kind == "name" and k.value not in KEYWORDS and k.value not in ARITY:
                v = k.value   # {name} is {name: name}
            else:
                self.fail("expected ':'", self.peek())
            fields.append([k.value, v])
            if not self.at("}"):
                self.expect(",")
        self.next()
        self.leave()
        return self.node(start, "record", *fields)

    def match(self, start):
        subj = self.binary(3)
        self.expect("{")
        arms = []
        while not self.at("}"):
            k = self.next()
            if k.kind == "under":
                kind = "_"
            elif k.kind == "name" and k.value in KINDS:
                kind = k.value
            else:
                self.fail("expected ok(...), err, unknown, none or _", k)
            # no arm that can never be taken: so a match has at most five arms (its scan is charged as a constant)
            if arms and arms[-1][0] == "_":
                self.fail("an arm after _ can never match", k)
            if any(a[0] == kind for a in arms):
                self.fail(f"a second {kind} arm can never match", k)
            names, pat = [], None
            if self.at("("):
                if kind in ("none", "_"):
                    self.fail(f"{kind} binds nothing", self.peek())
                self.next()
                pat = self.pattern(names)
                self.expect(")")
            self.expect("=>")
            self.scopes.append(set(names))
            body = self.expr()
            self.scopes.pop()
            arms.append([kind, pat, body])
            if not self.at("}"):
                self.expect(",")
        self.next()
        if not arms:
            self.fail("a match needs at least one arm", start)
        return self.node(start, "match", subj, *arms)


def _near(word, options):
    """The likely intended name: a transposition (mpa -> map) first, else difflib's closest."""
    same = [o for o in options if len(o) == len(word) and sorted(o) == sorted(word)]
    return same[0] if same else schema._near(word, options)


def _near_msg(word, options):
    near = _near(word, options)
    return f' (did you mean "{near}"?)' if near else ""


def parse(src):
    """Source text -> (core, positions). Raises TwigError."""
    p = _Parser(src)
    try:
        e = p.top()
    except RecursionError:   # depth is counted (enter): this is only a backstop
        raise TwigError(f"nested too deeply (over {MAX_CORE_DEPTH} levels)", 1, 1) from None
    core = ["twig", VERSION, e]
    try:
        validate(core)
    except CoreError as err:
        raise TwigError(str(err).replace("bad core: ", ""), 1, 1) from None
    return core, p.pos


def compile(src):   # noqa: A001 (twig.compile reads well at call sites)
    """Source text -> core ["twig", 1, expr]. Raises TwigError."""
    return parse(src)[0]


# ------------------------------------------------------------------------------------------- validating the core

_FIXED = {"lit": 2, "fn": 3, ".": 3, "?.": 4, "index": 3, "??": 3, "and": 3, "or": 3, "not": 2, "neg": 2, "if": 4,
          "let": 4, "is": 3, **{op: 3 for op in BINOPS}}


def validate(core):
    """Check a core's shape (version, forms, built-in names and arities, depth); returns the expression inside.
    Raises CoreError. Mirrored by extensions/twig.js validate()."""
    if not (isinstance(core, list) and len(core) == 3 and core[0] == "twig"):
        raise CoreError('bad core: not ["twig", version, expr]')
    if core[1] != VERSION or isinstance(core[1], bool):
        raise CoreError(f"bad core: version {json.dumps(core[1])} (this evaluator knows {VERSION})")
    _core_size(core[2])
    _val(core[2], 0)
    return core[2]


def _core_size(e):
    """Refuse a core over MAX_CORE_SIZE (nodes plus characters, literals included), without recursion."""
    n, stack = 0, [e]
    while stack:
        x = stack.pop()
        n += 1
        if isinstance(x, str):
            n += len(x)
        elif isinstance(x, list):
            stack.extend(x)
        elif isinstance(x, dict):
            for k, v in x.items():
                n += 1 + (len(k) if isinstance(k, str) else 0)
                stack.append(v)
        if n > MAX_CORE_SIZE:
            raise CoreError(f"bad core: too large (over {MAX_CORE_SIZE})")


def _val(e, d):
    if d > MAX_CORE_DEPTH:
        raise CoreError(f"bad core: nested too deeply (over {MAX_CORE_DEPTH} levels)")
    if e is None or isinstance(e, (bool, int, float)):
        if isinstance(e, float) and math.isnan(e):
            raise CoreError("bad core: not a finite number")
        if (isinstance(e, float) and not math.isfinite(e)) or (_int(e) and not -MAX_FLOAT_INT < e < MAX_FLOAT_INT):
            raise CoreError("bad core: number too large")
        return
    if isinstance(e, str):
        _valname(e)
        return
    if not isinstance(e, list) or not e or not isinstance(e[0], str):
        raise CoreError("bad core: " + ("an object" if isinstance(e, dict) else "an empty form" if e == []
                                        else "a form without a name"))
    h, n = e[0], len(e)
    if h in _FIXED and n != _FIXED[h]:
        raise CoreError(f"bad core: {h} has {n - 1} parts, not {_FIXED[h] - 1}")
    if h == "lit":
        try:
            decode(e[1])
        except DecodeError as err:
            raise CoreError(f"bad core: lit: {err}") from None
    elif h == "list":
        for x in e[1:]:
            _val(x, d + 1)
    elif h == "record":
        for f in e[1:]:
            if not (isinstance(f, list) and len(f) == 2 and isinstance(f[0], str)):
                raise CoreError("bad core: record fields are [name, expr]")
            _valname(f[0])
            _val(f[1], d + 1)
    elif h == "fn":
        if not isinstance(e[1], list):
            raise CoreError("bad core: fn parameters are a list")
        names = set()
        for p in e[1]:
            _valpat(p, d + 1, names)
        _val(e[2], d + 1)
    elif h == "call":
        if n < 2 or not isinstance(e[1], str) or e[1] not in ARITY:
            raise CoreError("bad core: unknown function " + (json.dumps(e[1]) if n > 1 else "(none)"))
        lo, hi = ARITY[e[1]]
        if n - 2 < lo or (hi is not None and n - 2 > hi):
            raise CoreError(f"bad core: {e[1]} given {n - 2} arguments")
        for x in e[2:]:
            _val(x, d + 1)
    elif h == "apply":
        if n < 2:
            raise CoreError("bad core: apply needs a function")
        for x in e[1:]:
            _val(x, d + 1)
    elif h == ".":
        f = e[2]
        if not (isinstance(f, str) or (_integral(f) and 0 <= f <= SAFE)):
            raise CoreError("bad core: a field is a name or a non-negative integer")
        if isinstance(f, str):
            _valname(f)
        _val(e[1], d + 1)
    elif h == "?.":
        if not isinstance(e[2], str):
            raise CoreError("bad core: ?. binds a name")
        _valname(e[2])
        _val(e[1], d + 1)
        _val(e[3], d + 1)
    elif h == "let":
        _valpat(e[1], d + 1, set())
        _val(e[2], d + 1)
        _val(e[3], d + 1)
    elif h == "match":
        if n < 3:
            raise CoreError("bad core: match needs arms")
        _val(e[1], d + 1)
        for i, a in enumerate(e[2:], 2):
            if not (isinstance(a, list) and len(a) == 3 and a[0] in (*KINDS, "_")):
                raise CoreError("bad core: a match arm is [kind, pattern, expr]")
            if i > 2 and e[i - 1][0] == "_":
                raise CoreError("bad core: an arm after _ can never match")
            if any(b[0] == a[0] for b in e[2:i]):
                raise CoreError(f"bad core: a second {a[0]} arm can never match")
            if a[1] is not None:
                if a[0] in ("none", "_"):
                    raise CoreError(f"bad core: {a[0]} binds nothing")
                _valpat(a[1], d + 1, set())
            _val(a[2], d + 1)
    elif h == "is":
        if not (isinstance(e[2], list) and e[2] and all(k in KINDS for k in e[2])):
            raise CoreError("bad core: is takes a list of ok, err, unknown, none")
        if len(set(e[2])) != len(e[2]):
            raise CoreError("bad core: is lists a kind twice")
        _val(e[1], d + 1)
    elif h in _FIXED:
        for x in e[1:]:
            _val(x, d + 1)
    else:
        raise CoreError(f"bad core: unknown form {json.dumps(h)}")


_SURROGATE = re.compile("[\ud800-\udfff]")


def _valname(s):
    """Names (variables, fields, record keys) must be well-formed text: a lone surrogate (possible in JSON) would
    read differently in JS and can't be encoded."""
    if _SURROGATE.search(s):
        raise CoreError("bad core: a name with a lone surrogate")


def _integral(f):
    """A field index: an integer, or a float with an integral value (JS can't tell 1.0 from 1)."""
    return _int(f) or (isinstance(f, float) and f.is_integer())


def _valpat(p, d, names):
    """names: the names bound so far by this binder (a function's parameters, a let, a match arm): none twice."""
    if d > MAX_CORE_DEPTH:
        raise CoreError(f"bad core: nested too deeply (over {MAX_CORE_DEPTH} levels)")
    if isinstance(p, str):
        _valname(p)
        if p in names:
            raise CoreError(f"bad core: {_quote(p)} is bound twice")
        names.add(p)
        return
    if isinstance(p, list) and p and p[0] == "tuple":
        for x in p[1:]:
            _valpat(x, d + 1, names)
        return
    if isinstance(p, list) and p and p[0] == "fields":
        for f in p[1:]:
            if not (isinstance(f, list) and len(f) == 2 and isinstance(f[0], str)):
                raise CoreError("bad core: fields patterns are [name, pattern]")
            _valname(f[0])
            _valpat(f[1], d + 1, names)
        return
    raise CoreError("bad core: a pattern is a name, [\"tuple\", ...] or [\"fields\", ...]")


# ------------------------------------------------------------------------------------------------- the evaluator

class _Ctx:
    __slots__ = ("fuel", "depth", "globals", "sizes", "keep", "lits")

    def __init__(self, fuel, globals_):
        self.fuel, self.depth, self.globals = fuel, 0, globals_
        self.sizes = {}   # id(list or dict) -> its total size (see MAX_SIZE); keep holds them so no id is reused
        self.keep = []
        self.lits = {}    # id(["lit", ...] node) -> its value, decoded once per run (the core outlives the run)

    def size(self, v):
        """A value's total size: what encoding it would write, shared parts counted each time (memoised, so a
        shared part is measured once). Over MAX_SIZE is fatal."""
        if isinstance(v, str):
            return 1 + len(v)
        if isinstance(v, (list, dict)):
            n = self.sizes.get(id(v))
            return n if n is not None else self.made(v, True)
        if isinstance(v, Unknown):
            return 1 + len(v.reason) + (self.size(v.since) if v.since is not None else 0)
        if isinstance(v, Err):
            return 1 + len(v.code) + len(v.message)
        return 1

    def made(self, v, measure=False):
        """Measure a list or record just built (its parts already are): fatal if too large. Returns v."""
        n = 1
        if isinstance(v, list):
            for x in v:
                n += self.size(x)
                if n > MAX_SIZE:
                    raise _Fatal(Err("limit", "value too large"))
        else:
            for k, x in v.items():
                n += 1 + len(k) + self.size(x)
                if n > MAX_SIZE:
                    raise _Fatal(Err("limit", "value too large"))
        self.sizes[id(v)] = n
        self.keep.append(v)
        return n if measure else v

    def strwork(self, *strs):
        """Charge for work linear in strings' length (comparing, searching, hashing)."""
        self.step(sum(len(x) for x in strs) // STR_CHUNK)

    def step(self, n=1):
        self.fuel -= n
        if self.fuel < 0:
            raise _Fatal(Err("fuel", "out of fuel"))

    def alloc(self, n):
        """Charge for producing a value of n elements, fields or characters."""
        if n > MAX_SIZE:
            raise _Fatal(Err("limit", "value too large"))
        self.step(n)


_EMPTY = ()   # environments are linked (name, value, parent) tuples; () is the empty one


def _lookup(env, name, cx):
    hops = 0
    while env:
        if env[0] == name:
            if hops >= ENV_CHUNK:
                cx.step(hops // ENV_CHUNK)
            return env[1]
        env = env[2]
        hops += 1
    if hops >= ENV_CHUNK:
        cx.step(hops // ENV_CHUNK)
    if name in cx.globals:
        return cx.globals[name]
    return Err("unbound", f'unbound variable "{_quote(name)}"')


def _ev(e, env, cx):
    cx.step()
    cx.depth += 1
    if cx.depth > MAX_EVAL_DEPTH:
        raise _Fatal(Err("limit", "nested too deeply"))
    try:
        return _ev1(e, env, cx)
    finally:
        cx.depth -= 1


def _ev1(e, env, cx):
    if e is None or isinstance(e, bool):
        return e
    if isinstance(e, (int, float)):
        return _norm(e)
    if isinstance(e, str):
        return _lookup(env, e, cx)
    h = e[0]
    if h == "lit":   # decoded once, charged for its size each time
        v = cx.lits.get(id(e), _NO)
        if v is _NO:
            v = cx.lits[id(e)] = decode(e[1])
        cx.step(cx.size(v) // STR_CHUNK)
        return v
    if h == "list":
        out = [_ev(x, env, cx) for x in e[1:]]
        cx.alloc(len(out))
        return cx.made(out)
    if h == "record":
        out = {}
        for k, x in e[1:]:
            out[k] = _ev(x, env, cx)
        cx.alloc(len(out))
        return _mkrec(cx, out)
    if h == "fn":
        return Fn(e[1], e[2], env)
    if h == "call":
        args = [_ev(x, env, cx) for x in e[2:]]
        for a in args:
            if _special(a):
                return a
        try:
            return _BUILTINS[e[1]](cx, *args)
        except _Fail as f:
            return f.err
    if h == "apply":
        f = _ev(e[1], env, cx)
        args = [_ev(x, env, cx) for x in e[2:]]
        if _special(f):
            return f
        return _apply(cx, f, args)
    if h == ".":
        f = e[2]
        return _field(_ev(e[1], env, cx), int(f) if isinstance(f, float) else f)   # 1.0 is 1 (as in JS)
    if h == "?.":
        v = _ev(e[1], env, cx)
        if _absent(v):
            return v
        return _ev(e[3], (e[2], v, env), cx)
    if h == "index":
        v = _ev(e[1], env, cx)
        i = _ev(e[2], env, cx)
        if _special(v):
            return v
        if _special(i):
            return i
        if isinstance(i, str):
            cx.strwork(i)
        return _index(v, i)
    if h == "??":
        v = _ev(e[1], env, cx)
        return _ev(e[2], env, cx) if _absent(v) else v
    if h in ("and", "or"):
        stop = h == "or"   # the value that decides: false for &&, true for ||
        sym = "||" if stop else "&&"
        a = _ev(e[1], env, cx)
        if a is stop:
            return stop
        if a is (not stop):
            b = _ev(e[2], env, cx)
            if isinstance(b, bool) or _special(b):
                return b
            return Err("type", f"{sym}: expected bools, got {typename(b)}")
        if _special(a):   # as in CEL: an error or unknown on one side loses to a deciding value on the other
            b = _ev(e[2], env, cx)
            return stop if b is stop else a
        return Err("type", f"{sym}: expected bools, got {typename(a)}")
    if h == "not":
        v = _ev(e[1], env, cx)
        if _special(v) or isinstance(v, bool):
            return v if _special(v) else not v
        return Err("type", f"!: expected a bool, got {typename(v)}")
    if h == "neg":
        v = _ev(e[1], env, cx)
        if _special(v):
            return v
        if not _num(v):
            return Err("type", f"-: expected a number, got {typename(v)}")
        return _norm(-v) if v else 0
    if h in BINOPS:
        a = _ev(e[1], env, cx)
        b = _ev(e[2], env, cx)
        if _special(a):
            return a
        if _special(b):
            return b
        if h == "+" and ((isinstance(a, str) and isinstance(b, str)) or (isinstance(a, list) and isinstance(b, list))):
            cx.alloc(len(a) + len(b))
            return a + b if isinstance(a, str) else cx.made(a + b)
        try:
            if h in ("==", "!="):   # an Err or Unknown anywhere inside is the result: errors aren't data
                sp = _scan(cx, a, 0) or _scan(cx, b, 0)
                if sp is not None:
                    return sp
                return _eq(cx, a, b, 0) == (h == "==")
            if h in ("<", "<=", ">", ">="):
                return _compare(cx, h, a, b)
            return _arith(h, a, b)
        except _Fail as f:
            return f.err
    if h == "if":
        c = _ev(e[1], env, cx)
        if _special(c):
            return c
        if not isinstance(c, bool):
            return Err("type", f"if: expected a bool, got {typename(c)}")
        return _ev(e[2] if c else e[3], env, cx)
    if h == "let":
        v = _ev(e[2], env, cx)
        env2 = _bind(cx, e[1], v, env)
        if not isinstance(env2, tuple):
            return env2
        return _ev(e[3], env2, cx)
    if h == "match":
        v = _ev(e[1], env, cx)
        kind = _kind(v)
        for akind, pat, body in e[2:]:
            if akind != "_" and akind != kind:
                continue
            env2 = env
            if pat is not None:
                env2 = _bind(cx, pat, _arm_value(v), env)
                if not isinstance(env2, tuple):
                    return env2
            return _ev(body, env2, cx)
        if kind != "ok":
            return v
        return Err("no_match", "match: no arm for this value")
    if h == "is":
        return _kind(_ev(e[1], env, cx)) in e[2]
    raise _Fatal(Err("bad_core", f"bad core: unknown form {json.dumps(h)}"))


def _kind(v):
    return "none" if v is None else "err" if isinstance(v, Err) else "unknown" if isinstance(v, Unknown) else "ok"


def _arm_value(v):
    if isinstance(v, Err):
        return {"code": v.code, "message": v.message}
    if isinstance(v, Unknown):
        return {"reason": v.reason} if v.since is None else {"reason": v.reason, "since": v.since}
    return v


def _bind(cx, p, v, env):
    """Bind pattern p to v: the new environment (a tuple), or an Err/Unknown to return instead."""
    n = [0]
    env = _bind1(p, v, env, n)
    if n[0] >= BIND_CHUNK:
        cx.step(n[0] // BIND_CHUNK)
    return env


def _bind1(p, v, env, n):
    """_bind's work; n[0] counts the pattern nodes visited (charged by the caller)."""
    n[0] += 1
    if isinstance(p, str):
        return (p, v, env)
    if _special(v):
        return v
    if p[0] == "tuple":
        k = len(p) - 1
        if not isinstance(v, list):
            return Err("type", f"expected a list of {k}, got {typename(v)}")
        if len(v) != k:
            return Err("type", f"expected a list of {k}, got a list of {len(v)}")
        for sub, x in zip(p[1:], v):
            env = _bind1(sub, x, env, n)
            if not isinstance(env, tuple):
                return env
        return env
    if not isinstance(v, dict):
        return Err("type", f"expected a record, got {typename(v)}")
    for k, sub in p[1:]:
        if k not in v:
            return Err("no_field", f'no field "{_quote(k)}"')
        env = _bind1(sub, v[k], env, n)
        if not isinstance(env, tuple):
            return env
    return env


def _apply(cx, f, args):
    if not isinstance(f, Fn):
        return Err("type", f"not a function: {typename(f)}")
    if len(f.bound) + len(args) != len(f.params):
        n = len(f.params) - len(f.bound)
        return Err("arity", f"the function takes {n} argument{'' if n == 1 else 's'}, got {len(args)}")
    env, n = f.env, [0]
    for p, a in zip(f.params, (*f.bound, *args)):
        env = _bind1(p, a, env, n)
        if not isinstance(env, tuple):
            break
    if n[0] >= BIND_CHUNK:
        cx.step(n[0] // BIND_CHUNK)
    if not isinstance(env, tuple):
        return env
    return _ev(f.body, env, cx)


def _mkrec(cx, d):
    if len(d) == 1:
        k = next(iter(d))
        if k in RESERVED:
            return Err("arg", f'a record can\'t have only the key "{k}"')
    return cx.made(d)


def _field(v, f):
    if _special(v):
        return v
    if isinstance(v, dict):
        k = str(f)
        if k in v:
            return v[k]
        return Err("no_field", f'no field "{_quote(k)}"')
    if isinstance(v, list) and _int(f):
        if f >= len(v):
            return Err("index", f"index {f} out of range ({len(v)} items)")
        return v[f]
    return Err("type", f"no field .{f} on a {typename(v)}")


def _index(v, i):
    if isinstance(v, list) and _int(i):
        if i < 0 or i >= len(v):
            return Err("index", f"index {i} out of range ({len(v)} items)")
        return v[i]
    if isinstance(v, dict) and isinstance(i, str):
        if i in v:
            return v[i]
        return Err("no_field", f'no field "{_quote(i)}"')
    return Err("type", f"[]: can't index a {typename(v)} with a {typename(i)}")


def _keys(d):
    """A record's keys in code point order (iteration order never depends on how a record was built)."""
    return sorted(d)


def _scan(cx, v, d):
    """The first Err or Unknown inside v (lists in order, records by key), or None. One step per node."""
    cx.step()
    if d > MAX_VALUE_DEPTH:
        raise _Fatal(Err("limit", "nested too deeply"))
    if _special(v):
        return v
    if isinstance(v, list):
        for x in v:
            sp = _scan(cx, x, d + 1)
            if sp is not None:
                return sp
    elif isinstance(v, dict):
        for k in _keys(v):
            sp = _scan(cx, v[k], d + 1)
            if sp is not None:
                return sp
    return None


def _eq(cx, a, b, d):
    cx.step()
    if d > MAX_VALUE_DEPTH:
        raise _Fatal(Err("limit", "nested too deeply"))
    if isinstance(a, Fn) or isinstance(b, Fn):
        raise _Fail(Err("type", "==: can't compare functions"))
    if isinstance(a, str) and isinstance(b, str):
        cx.strwork(a, b)
        return a == b
    if a is None or isinstance(a, bool) or isinstance(a, str):
        return type(a) is type(b) and a == b
    if _num(a):
        return _num(b) and a == b
    if isinstance(a, list):
        if not isinstance(b, list) or len(a) != len(b):
            return False
        return all(_eq(cx, x, y, d + 1) for x, y in zip(a, b))
    if isinstance(a, dict):
        if not isinstance(b, dict) or len(a) != len(b):
            return False
        cx.strwork(*a)   # matching keys costs their length
        for k in _keys(a):
            if k not in b or not _eq(cx, a[k], b[k], d + 1):
                return False
        return True
    if isinstance(a, Err):
        return isinstance(b, Err) and a.code == b.code and a.message == b.message
    if isinstance(a, Unknown):
        return isinstance(b, Unknown) and a.reason == b.reason and (
            (a.since is None and b.since is None) or (a.since is not None and b.since is not None
                                                      and _eq(cx, a.since, b.since, d + 1)))
    return False


def _compare(cx, op, a, b):
    if not ((_num(a) and _num(b)) or (isinstance(a, str) and isinstance(b, str))):
        return Err("type", f"{op}: expected two numbers or two strings, got {typename(a)} and {typename(b)}")
    if isinstance(a, str):
        cx.strwork(a, b)
    return a < b if op == "<" else a <= b if op == "<=" else a > b if op == ">" else a >= b


def _arith(op, a, b):
    if not (_num(a) and _num(b)):
        if op == "+":
            return Err("type", f"+: expected two numbers, strings or lists, got {typename(a)} and {typename(b)}")
        return Err("type", f"{op}: expected two numbers, got {typename(a)} and {typename(b)}")
    if op in ("/", "%") and b == 0:
        return Err("div_zero", "division by zero")
    both = _int(a) and _int(b)
    r = 0
    try:
        if op == "+":
            r = a + b
        elif op == "-":
            r = a - b
        elif op == "*":
            r = a * b
        elif op == "/":
            r = a / b
        elif both:   # % truncates toward zero, as in JS and CEL
            r = abs(a) % abs(b)
            r = -r if a < 0 else r
        else:
            r = math.fmod(a, b)
    except OverflowError:
        return Err("overflow", "number overflow")
    if not -SAFE <= r <= SAFE:   # every result stays where integers are exact (no silent rounding, no Infinity)
        return Err("overflow", "number overflow")
    return _norm(r)


def _need(name, ok, want, v):
    if not ok:
        raise _Fail(Err("type", f"{name}: expected {want}, got {typename(v)}"))


def _cplen(s):
    return len(s)


def _list(name, v):
    _need(name, isinstance(v, list), "a list", v)


def _fn(name, v):
    _need(name, isinstance(v, Fn), "a function", v)


def _str(name, v):
    _need(name, isinstance(v, str), "a string", v)


def _rec(name, v):
    _need(name, isinstance(v, dict), "a record", v)


def _number(name, v):
    _need(name, _num(v), "a number", v)


def _count_arg(name, v):
    _need(name, _int(v) and v >= 0, "a non-negative integer", v)


def _bool_result(name, r):
    """A predicate's result: a bool, or an Err/Unknown that the whole call returns."""
    if _special(r):
        raise _Fail(r)
    if not isinstance(r, bool):
        raise _Fail(Err("type", f"{name}: expected the function to return a bool, got {typename(r)}"))
    return r


def _log2ceil(n):
    k, p = 0, 1
    while p < n:
        p *= 2
        k += 1
    return k


def _sort_keys(name, keys):
    if all(_num(k) for k in keys) or all(isinstance(k, str) for k in keys):
        return
    raise _Fail(Err("type", f"{name}: expected all numbers or all strings to sort by"))


def _canon(cx, v, d):
    """A string equal for equal values (for unique): one step per node and string work, like _eq. An Err or Unknown
    inside is the result (raised as _Fail), as for ==."""
    cx.step()
    if d > MAX_VALUE_DEPTH:
        raise _Fatal(Err("limit", "nested too deeply"))
    if isinstance(v, Fn):
        raise _Fail(Err("type", "unique: can't compare functions"))
    if _special(v):
        raise _Fail(v)
    if isinstance(v, list):
        return "[" + ",".join(_canon(cx, x, d + 1) for x in v) + "]"
    if isinstance(v, dict):
        cx.strwork(*v)
        return "{" + ",".join(json.dumps(k) + ":" + _canon(cx, v[k], d + 1) for k in _keys(v)) + "}"
    if _num(v):
        return "n" + repr(v)
    if isinstance(v, str):
        cx.strwork(v)
    return json.dumps(v)


def _sort_work(cx, keys, times):
    """String keys cost their length each time they're compared (about `times` times each)."""
    if keys and isinstance(keys[0], str):
        cx.step(sum(len(k) // STR_CHUNK for k in keys) * max(1, times))


# the built-ins, each (cx, *args) with no Err/Unknown among the args (the call returns those first)

def b_map(cx, xs, f):
    _list("map", xs)
    _fn("map", f)
    cx.alloc(len(xs))
    return cx.made([_apply(cx, f, [x]) for x in xs])


def b_filter(cx, xs, f):
    _list("filter", xs)
    _fn("filter", f)
    out = [x for x in xs if _bool_result("filter", _apply(cx, f, [x]))]
    cx.alloc(len(out))
    return cx.made(out)


def b_reduce(cx, xs, init, f):
    _list("reduce", xs)
    _fn("reduce", f)
    acc = init
    for x in xs:
        acc = _apply(cx, f, [acc, x])
    return acc


def b_sort_by(cx, xs, f):
    return _sort(cx, xs, f, "sort_by")


def _sort(cx, xs, f, name):
    _list(name, xs)
    if f is not _NO:
        _fn(name, f)
    keys = []
    for x in xs:
        k = _apply(cx, f, [x]) if f is not _NO else x
        if _special(k):
            return k
        keys.append(k)
    _sort_keys(name, keys)
    n = len(xs)
    cx.alloc(n)
    cx.step(n * _log2ceil(n))
    _sort_work(cx, keys, _log2ceil(n))
    order = sorted(range(n), key=lambda i: keys[i])
    return cx.made([xs[i] for i in order])


def b_sort(cx, xs):
    return _sort(cx, xs, _NO, "sort")


def b_reverse(cx, xs):
    _list("reverse", xs)
    cx.alloc(len(xs))
    return cx.made(xs[::-1])


def b_take(cx, xs, n):
    _list("take", xs)
    _count_arg("take", n)
    out = xs[:n]
    cx.alloc(len(out))
    return cx.made(out)


def b_drop(cx, xs, n):
    _list("drop", xs)
    _count_arg("drop", n)
    out = xs[n:]
    cx.alloc(len(out))
    return cx.made(out)


def b_zip(cx, a, b):
    _list("zip", a)
    _list("zip", b)
    n = min(len(a), len(b))
    cx.alloc(3 * n)
    return cx.made([cx.made([a[i], b[i]]) for i in range(n)])


def b_flat_map(cx, xs, f):
    _list("flat_map", xs)
    _fn("flat_map", f)
    out = []
    for x in xs:
        r = _apply(cx, f, [x])
        if _special(r):
            return r
        _need("flat_map", isinstance(r, list), "the function to return a list", r)
        cx.alloc(len(r))
        out.extend(r)
        if len(out) > MAX_SIZE:
            raise _Fatal(Err("limit", "value too large"))
    return cx.made(out)


def _decide(name, cx, xs, f, wins):
    """any (wins=True) / all (wins=False), as CEL's exists/all: a deciding value wins wherever it is, even after an
    Err or Unknown; otherwise the first Err or Unknown (a non-bool result counts as an Err); otherwise not wins."""
    _list(name, xs)
    _fn(name, f)
    first = None
    for x in xs:
        r = _apply(cx, f, [x])
        if r is wins:
            return wins
        if r is (not wins):
            continue
        if first is None:
            first = r if _special(r) else Err("type", f"{name}: expected the function to return a bool, "
                                                      f"got {typename(r)}")
    return first if first is not None else (not wins)


def b_any(cx, xs, f):
    return _decide("any", cx, xs, f, True)


def b_all(cx, xs, f):
    return _decide("all", cx, xs, f, False)


def b_count(cx, xs, f=_NO):
    _list("count", xs)
    if f is _NO:
        return len(xs)
    _fn("count", f)
    return sum(1 for x in xs if _bool_result("count", _apply(cx, f, [x])))


def b_sum(cx, xs):
    _list("sum", xs)
    acc = 0
    for x in xs:
        if _special(x):
            return x
        if not _num(x):
            raise _Fail(Err("type", f"sum: expected a list of numbers, got a {typename(x)} in it"))
        acc = _arith("+", acc, x)
        if _special(acc):
            return acc
    return acc


def _minmax(cx, name, xs):
    _list(name, xs)
    for x in xs:
        if _special(x):
            return x
    if not xs:
        return None
    _sort_keys(name, xs)
    _sort_work(cx, xs, 1)
    best = xs[0]
    for x in xs[1:]:
        if (x < best) if name == "min" else (x > best):
            best = x
    return best


def b_min(cx, xs):
    return _minmax(cx, "min", xs)


def b_max(cx, xs):
    return _minmax(cx, "max", xs)


def b_group_by(cx, xs, f):
    _list("group_by", xs)
    _fn("group_by", f)
    out = {}
    for x in xs:
        k = _apply(cx, f, [x])
        if _special(k):
            return k
        _need("group_by", isinstance(k, str), "the function to return a string", k)
        cx.strwork(k)
        out.setdefault(k, []).append(x)
    cx.alloc(len(xs) + len(out))
    for v in out.values():
        cx.made(v)
    return _mkrec(cx, out)


def b_unique(cx, xs):
    _list("unique", xs)
    seen, out = set(), []
    for x in xs:
        k = _canon(cx, x, 0)
        if k not in seen:
            seen.add(k)
            out.append(x)
    cx.alloc(len(out))
    return cx.made(out)


def b_range(cx, a, b=_NO):
    if b is _NO:
        a, b = 0, a
    _need("range", _int(a), "an integer", a)
    _need("range", _int(b), "an integer", b)
    n = max(0, b - a)
    cx.alloc(n)
    return cx.made(list(range(a, b)))


def b_len(cx, v):
    if isinstance(v, str):
        return _cplen(v)
    if isinstance(v, (list, dict)):
        return len(v)
    raise _Fail(Err("type", f"len: expected a string, list or record, got {typename(v)}"))


def b_keys(cx, r):
    _rec("keys", r)
    cx.alloc(len(r))
    return cx.made(_keys(r))


def b_values(cx, r):
    _rec("values", r)
    cx.alloc(len(r))
    return cx.made([r[k] for k in _keys(r)])


def b_entries(cx, r):
    _rec("entries", r)
    cx.alloc(3 * len(r))
    return cx.made([cx.made([k, r[k]]) for k in _keys(r)])


def b_merge(cx, a, b):
    _rec("merge", a)
    _rec("merge", b)
    out = dict(a)
    out.update(b)
    cx.alloc(len(out))
    return _mkrec(cx, out)


def _names(name, ks):
    _list(name, ks)
    for k in ks:
        if not isinstance(k, str):
            raise _Fail(Err("type", f"{name}: expected a list of strings, got a {typename(k)} in it"))


def b_pick(cx, r, ks):
    _rec("pick", r)
    _names("pick", ks)
    cx.strwork(*ks)
    out = {k: r[k] for k in ks if k in r}
    cx.alloc(len(out))
    return _mkrec(cx, out)


def b_omit(cx, r, ks):
    _rec("omit", r)
    _names("omit", ks)
    cx.strwork(*ks)
    drop = set(ks)
    out = {k: v for k, v in r.items() if k not in drop}
    cx.alloc(len(out))
    return _mkrec(cx, out)


def b_has(cx, r, k):
    _rec("has", r)
    _str("has", k)
    cx.strwork(k)
    return k in r


def b_lower(cx, s):
    _str("lower", s)
    cx.strwork(s)
    out = s.lower()
    cx.alloc(_cplen(out))
    return out


def b_upper(cx, s):
    _str("upper", s)
    cx.strwork(s)
    out = s.upper()
    cx.alloc(_cplen(out))
    return out


_WS = " \t\n\r\x0b\x0c"


def b_trim(cx, s):
    _str("trim", s)
    cx.strwork(s)
    out = s.strip(_WS)
    cx.alloc(_cplen(out))
    return out


def b_split(cx, s, sep):
    _str("split", s)
    _str("split", sep)
    if sep == "":
        return Err("arg", "split: the separator is empty")
    cx.strwork(s)
    out = s.split(sep)
    cx.alloc(len(out) + _cplen(s))
    return cx.made(out)


def _grow(cx, total, n):
    """Add n to a result's length being computed before it's built: fatal over MAX_SIZE."""
    total += n
    if total > MAX_SIZE:
        raise _Fatal(Err("limit", "value too large"))
    return total


def b_join(cx, xs, sep):
    _names("join", xs)
    _str("join", sep)
    total = 0
    for i, x in enumerate(xs):   # the length first: nothing is built that would be too large
        total = _grow(cx, total, _cplen(x) + (_cplen(sep) if i else 0))
    cx.alloc(total)
    return sep.join(xs)


def b_contains(cx, a, b):
    if isinstance(a, str):
        _need("contains", isinstance(b, str), "a string to look for", b)
        cx.strwork(a, b)
        return b in a
    if isinstance(a, list):
        sp = _scan(cx, b, 0)
        if sp is not None:
            raise _Fail(sp)
        for x in a:
            sp = _scan(cx, x, 0)
            if sp is not None:
                raise _Fail(sp)
            if _eq(cx, x, b, 0):
                return True
        return False
    raise _Fail(Err("type", f"contains: expected a string or a list, got {typename(a)}"))


def b_starts_with(cx, s, p):
    _str("starts_with", s)
    _str("starts_with", p)
    cx.strwork(p)
    return s.startswith(p)


def b_ends_with(cx, s, p):
    _str("ends_with", s)
    _str("ends_with", p)
    cx.strwork(p)
    return s.endswith(p)


def b_replace(cx, s, old, new):
    _str("replace", s)
    _str("replace", old)
    _str("replace", new)
    if old == "":
        return Err("arg", "replace: the text to replace is empty")
    cx.strwork(s)
    count = s.count(old)   # the length first: nothing is built that would be too large
    total = _grow(cx, 0, max(0, _cplen(s) + count * (_cplen(new) - _cplen(old))))
    cx.alloc(total)
    return new.join(s.split(old))


def b_matches(cx, s, p):
    _str("matches", s)
    _str("matches", p)
    try:
        prog = _re_compile(p)
    except ValueError as e:
        return Err("arg", f"matches: {e}")
    cx.step((len(s) + 1) * (len(p) + 1))
    return _re_search(prog, s)


_STAR, _ANY = 0, 1   # glob tokens beside a code point (a str) and a set ("[", negated, [(lo, hi)...])


def _glob_compile(p):
    """A shell glob as tokens. A `[` with no `]` is itself; `\\x` is x (a lone `\\` at the end, itself);
    consecutive `*` are one; `]` first in a set is in it; `a-z` a range (`-` first or last, itself)."""
    out, i, n = [], 0, len(p)
    while i < n:
        c = p[i]
        if c == "*":
            if not out or out[-1] != _STAR:
                out.append(_STAR)
            i += 1
        elif c == "?":
            out.append(_ANY)
            i += 1
        elif c == "\\" and i + 1 < n:
            out.append(p[i + 1])
            i += 2
        elif c == "[":
            j, neg = i + 1, False
            if j < n and p[j] in "!^":
                neg, j = True, j + 1
            items, first = [], True
            while j < n and (p[j] != "]" or first):
                first = False
                if p[j] == "\\" and j + 1 < n:
                    j += 1
                lo = hi = p[j]
                j += 1
                if j + 1 < n and p[j] == "-" and p[j + 1] != "]":
                    j += 1
                    if p[j] == "\\" and j + 1 < n:
                        j += 1
                    hi = p[j]
                    j += 1
                items.append((lo, hi))
            if j >= n:   # no closing ]: the [ is itself
                out.append("[")
                i += 1
            else:
                out.append(("[", neg, items))
                i = j + 1
        else:
            out.append(c)
            i += 1
    return out


def b_glob(cx, s, p):
    """A shell glob matched against the whole of s: * any run of characters, ? one, [abc] [a-z] [!a] (or [^a]) one
    of a set, \\x x itself. None of them matches a / (a path's parts are matched apart). Fuel: one per step (and
    one per range of a set tried)."""
    _str("glob", s)
    _str("glob", p)
    if len(p) > MAX_PATTERN:
        return Err("arg", f"glob: the pattern is over {MAX_PATTERN} characters")
    toks = _glob_compile(p)
    n, m = len(s), len(toks)
    i = j = steps = 0
    star, mark = -1, 0
    while i < n:
        steps += 1
        if steps >= STR_CHUNK:   # charged as it goes: a long text and many stars stop at the budget, not after
            cx.step(steps)
            steps = 0
        t = toks[j] if j < m else None
        if t == _STAR and not isinstance(t, str):
            star, mark, j = j, i, j + 1
            continue
        if t is not None:
            c = s[i]
            if isinstance(t, tuple):
                steps += len(t[2])
                hit = c != "/" and any(lo <= c <= hi for lo, hi in t[2]) != t[1]
            elif isinstance(t, str):
                hit = c == t
            else:
                hit = c != "/"
            if hit:
                i, j = i + 1, j + 1
                continue
        if star >= 0 and s[mark] != "/":
            mark += 1
            i, j = mark, star + 1
            continue
        cx.step(steps)
        return False
    while j < m and toks[j] == _STAR and not isinstance(toks[j], str):
        j += 1
    cx.step(steps)
    return j == m


def b_str(cx, v):
    if isinstance(v, str):
        return v
    if v is None:
        out = "null"
    elif isinstance(v, bool):
        out = "true" if v else "false"
    elif _num(v):
        out = numstr(v)
    else:
        raise _Fail(Err("type", f"str: expected a number, string, bool or null, got {typename(v)}"))
    cx.alloc(len(out))
    return out


def b_round(cx, x):
    _number("round", x)
    if _int(x):
        return x
    s = -1 if x < 0 else 1
    return _norm(math.floor(abs(x) + 0.5) * s)


def b_floor(cx, x):
    _number("floor", x)
    return x if _int(x) else _norm(math.floor(x))


def b_ceil(cx, x):
    _number("ceil", x)
    return x if _int(x) else _norm(math.ceil(x))


def b_abs(cx, x):
    _number("abs", x)
    return _norm(abs(x))


def b_clamp(cx, x, lo, hi):
    _number("clamp", x)
    _number("clamp", lo)
    _number("clamp", hi)
    if lo > hi:
        return Err("arg", "clamp: lo is greater than hi")
    return lo if x < lo else hi if x > hi else x


_UNITS = (("ms", 0), ("s", 1), ("m", 60), ("h", 3600), ("d", 86400))


def b_duration(cx, s):
    """"1h30m", "90s", "1.5d", "250ms" -> seconds."""
    _str("duration", s)
    cx.strwork(s)
    i, n, total, ok = 0, len(s), 0, False
    while i < n:
        j = i
        while j < n and "0" <= s[j] <= "9":
            j += 1
        if j < n and s[j] == "." and j + 1 < n and "0" <= s[j + 1] <= "9":
            j += 1
            while j < n and "0" <= s[j] <= "9":
                j += 1
        if j == i:
            return Err("arg", f'duration: can\'t read "{_quote(s)}"')
        num = float(s[i:j])
        for u, f in _UNITS:
            if s.startswith(u, j):
                total += num / 1000 if u == "ms" else num * f
                i = j + len(u)
                ok = True
                break
        else:
            return Err("arg", f'duration: can\'t read "{_quote(s)}"')
    if not ok:
        return Err("arg", f'duration: can\'t read "{_quote(s)}"')
    return _norm(total)


_BYTE_UNITS = "KMGTP"


def b_bytes(cx, s):
    """"1.5M", "512K", "10G", "2048" -> bytes, an integer (rounded): K M G T P are powers of 1024 (as grovy shows
    sizes); a trailing B or iB changes nothing ("1KB" = "1KiB" = "1K"); either case."""
    _str("bytes", s)
    cx.strwork(s)
    bad = Err("arg", f'bytes: can\'t read "{_quote(s)}" (e.g. "512", "1.5M", "10G")')
    i, n = 0, len(s)
    while i < n and "0" <= s[i] <= "9":
        i += 1
    if i == 0:
        return bad
    if i < n and s[i] == "." and i + 1 < n and "0" <= s[i + 1] <= "9":
        i += 1
        while i < n and "0" <= s[i] <= "9":
            i += 1
    num, unit = float(s[:i]), s[i:]
    if unit not in ("", "B", "b"):
        k = _BYTE_UNITS.find(unit[0].upper())
        if k < 0 or unit[1:] not in ("", "B", "b", "iB", "ib"):
            return bad
        num = num * 1024 ** (k + 1)
    if not num <= SAFE:   # (inf too)
        return Err("overflow", f'bytes: "{_quote(s)}" is too large')
    return _norm(math.floor(num + 0.5))


def b_bind(cx, f, *args):
    _fn("bind", f)
    if len(f.bound) + len(args) > len(f.params):
        n = len(f.params) - len(f.bound)
        return Err("arity", f"bind: the function takes {n} argument{'' if n == 1 else 's'}, got {len(args)}")
    if len(f.bound) + len(args) >= BIND_CHUNK:
        cx.step((len(f.bound) + len(args)) // BIND_CHUNK)
    return Fn(f.params, f.body, f.env, f.bound + tuple(args))


_BUILTINS = {name[2:]: fn for name, fn in globals().items() if name.startswith("b_")}
assert set(_BUILTINS) == set(ARITY), set(_BUILTINS) ^ set(ARITY)


# ------------------------------------------------------------------------------- matches: a linear-time regex subset
# Syntax: literals, . (any character), [abc] [a-z] [^...], \d \w \s (and \D \W \S outside brackets), \n \t \r, \ before
# any ASCII punctuation, ( ) groups, | alternation, * + ? quantifiers, ^ $ (start and end of the text). No {n,m},
# backreferences or lookaround. Compiled to a Thompson NFA and simulated (Pike VM without captures): O(text × pattern).
# Search semantics (anywhere in the text) unless anchored. Mirrored by extensions/twig.js.

_CLS = {"d": [(48, 57)], "w": [(48, 57), (65, 90), (95, 95), (97, 122)],
        "s": [(9, 13), (32, 32)]}
_PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def _re_compile(p):
    cps = [ord(c) for c in p]
    if len(cps) > MAX_PATTERN:
        raise ValueError(f"the pattern is over {MAX_PATTERN} characters")
    st = {"i": 0, "depth": 0}

    def peek():
        return cps[st["i"]] if st["i"] < len(cps) else None

    def alt():
        branches = [concat()]
        while peek() == ord("|"):
            st["i"] += 1
            branches.append(concat())
        node = branches[0]
        for b in branches[1:]:
            node = ("alt", node, b)
        return node

    def concat():
        items = []
        while peek() is not None and peek() not in (ord("|"), ord(")")):
            items.append(repeat())
        return ("cat", items)

    def repeat():
        a = atom()
        c = peek()
        if c in (ord("*"), ord("+"), ord("?")):
            st["i"] += 1
            if peek() in (ord("*"), ord("+"), ord("?")):
                raise ValueError("nothing to repeat")
            a = ({ord("*"): "star", ord("+"): "plus", ord("?"): "quest"}[c], a)
        return a

    def escape(in_class):
        st["i"] += 1
        c = peek()
        if c is None:
            raise ValueError("a pattern can't end with \\")
        st["i"] += 1
        ch = chr(c)
        if ch in _CLS:
            return ("set", _CLS[ch], False)
        if ch.lower() in _CLS and not in_class:
            return ("set", _CLS[ch.lower()], True)
        if ch in "ntr":
            v = {"n": 10, "t": 9, "r": 13}[ch]
            return ("set", [(v, v)], False)
        if ch in _PUNCT:
            return ("set", [(c, c)], False)
        raise ValueError(f"unknown escape \\{ch}")

    def atom():
        c = peek()
        if c in (ord("*"), ord("+"), ord("?")):
            raise ValueError("nothing to repeat")
        if c in (ord("{"), ord("}")):
            raise ValueError("{...} repetition isn't supported")
        if c == ord("("):
            st["i"] += 1
            st["depth"] += 1
            if st["depth"] > 50:
                raise ValueError("groups nested too deeply")
            a = alt()
            st["depth"] -= 1
            if peek() != ord(")"):
                raise ValueError("unbalanced parenthesis")
            st["i"] += 1
            return a
        if c == ord(")"):
            raise ValueError("unbalanced parenthesis")
        if c == ord("["):
            return klass()
        if c == ord("."):
            st["i"] += 1
            return ("set", [(0, 0x10FFFF)], False)
        if c == ord("^"):
            st["i"] += 1
            return ("bol",)
        if c == ord("$"):
            st["i"] += 1
            return ("eol",)
        if c == ord("\\"):
            return escape(False)
        st["i"] += 1
        return ("set", [(c, c)], False)

    def klass():
        st["i"] += 1
        neg = peek() == ord("^")
        if neg:
            st["i"] += 1
        ranges, first = [], True
        while True:
            c = peek()
            if c is None:
                raise ValueError("unterminated [")
            if c == ord("]") and not first:
                st["i"] += 1
                break
            first = False
            if c == ord("\\"):
                s = escape(True)
                lo = s[1]
                if len(lo) != 1 or lo[0][0] != lo[0][1]:
                    ranges.extend(lo)
                    continue
                lo = lo[0][0]
            else:
                st["i"] += 1
                lo = c
            if peek() == ord("-") and st["i"] + 1 < len(cps) and cps[st["i"] + 1] != ord("]"):
                st["i"] += 1
                c = peek()
                if c == ord("\\"):
                    s = escape(True)
                    if len(s[1]) != 1 or s[1][0][0] != s[1][0][1]:
                        raise ValueError("bad range")
                    hi = s[1][0][0]
                else:
                    st["i"] += 1
                    hi = c
                if hi < lo:
                    raise ValueError("bad range")
                ranges.append((lo, hi))
            else:
                ranges.append((lo, lo))
        return ("set", ranges, neg)

    tree = alt()
    if st["i"] != len(cps):
        raise ValueError("unbalanced parenthesis")
    prog = []

    def emit(n):
        k = n[0]
        if k == "cat":
            for x in n[1]:
                emit(x)
        elif k == "set":
            prog.append(["set", n[1], n[2]])
        elif k in ("bol", "eol"):
            prog.append([k])
        elif k == "alt":
            split = ["split", len(prog) + 1, 0]
            prog.append(split)
            emit(n[1])
            jmp = ["jmp", 0]
            prog.append(jmp)
            split[2] = len(prog)
            emit(n[2])
            jmp[1] = len(prog)
        elif k == "star":
            start = len(prog)
            split = ["split", start + 1, 0]
            prog.append(split)
            emit(n[1])
            prog.append(["jmp", start])
            split[2] = len(prog)
        elif k == "plus":
            start = len(prog)
            emit(n[1])
            prog.append(["split", start, len(prog) + 1])
        elif k == "quest":
            split = ["split", len(prog) + 1, 0]
            prog.append(split)
            emit(n[1])
            split[2] = len(prog)

    emit(tree)
    prog.append(["match"])
    return prog


def _re_search(prog, s):
    cps = [ord(c) for c in s]
    n = len(cps)

    def closure(states, pcs, pos):
        stack = list(pcs)
        while stack:
            pc = stack.pop()
            if pc in states:
                continue
            states.add(pc)
            ins = prog[pc]
            if ins[0] == "jmp":
                stack.append(ins[1])
            elif ins[0] == "split":
                stack.append(ins[2])
                stack.append(ins[1])
            elif ins[0] == "bol":
                if pos == 0:
                    stack.append(pc + 1)
            elif ins[0] == "eol":
                if pos == n:
                    stack.append(pc + 1)

    cur = set()
    closure(cur, [0], 0)
    for i in range(n + 1):
        for pc in cur:
            if prog[pc][0] == "match":
                return True
        if i == n:
            break
        c = cps[i]
        nxt = []
        for pc in cur:
            ins = prog[pc]
            if ins[0] == "set" and any(lo <= c <= hi for lo, hi in ins[1]) != ins[2]:
                nxt.append(pc + 1)
        cur = set()
        closure(cur, nxt + [0], i + 1)
    return False


# ------------------------------------------------------------------------------------------------- running twig

def run(core, input=_NO, env=None, fuel=DEFAULT_FUEL, stats=None):   # noqa: A002
    """Evaluate a core and, given an input, apply the result to it. Returns JSON: the value, or an
    {"$err": {code, message}} (bad_core, bad_input, fuel, limit, internal, or any runtime failure). Never raises.
    `stats` (a dict), if given, gets "fuel": the fuel used (grovy charges it to the caller's budget)."""
    try:
        return _run(core, input, env, fuel, stats)
    except RecursionError:
        return encode(Err("limit", "nested too deeply"))
    except Exception:
        return {"$err": {"code": "internal", "message": "internal error"}}


def _run(core, input, env, fuel, stats=None):   # noqa: A002
    try:
        e = validate(core)
    except CoreError as err:
        return encode(Err("bad_core", str(err)))
    try:
        g = decode(env) if env is not None else {}
        if not isinstance(g, dict):
            raise DecodeError("env must be a record")
        arg = decode(input) if input is not _NO else _NO
    except DecodeError as err:
        return encode(Err("bad_input", f"bad input: {err}"))
    cx = _Ctx(fuel, g)
    if stats is not None:
        stats["ctx"] = cx
    try:
        v = _ev(e, _EMPTY, cx)
        if arg is not _NO and not _special(v):
            v = _apply(cx, v, [arg])
        cx.size(v)   # every value built was measured; this bounds what encoding writes whatever it is
        return encode(v)
    except _Fatal as f:
        return encode(f.err)
    except _Fail as f:   # not expected outside a call; never a crash
        return encode(f.err)
    except RecursionError:
        return encode(Err("limit", "nested too deeply"))
    except MemoryError:
        return encode(Err("limit", "value too large"))
    except Exception:   # a bug in twig itself: a clean error, never a crash in the daemon
        return encode(Err("internal", "internal error"))


def fuel_used(stats, fuel):
    """After run(..., stats=stats): the fuel it used (all of it, if it ran out; none if it never started)."""
    cx = stats.pop("ctx", None)
    return 0 if cx is None else min(fuel, max(0, fuel - cx.fuel))


def evaluate(src_or_core, input=_NO, env=None, fuel=DEFAULT_FUEL):   # noqa: A002
    """run(), from source text or core."""
    core = compile(src_or_core) if isinstance(src_or_core, str) else src_or_core
    return run(core, input, env, fuel)


# ---------------------------------------------------------------------------------------------------- the printer

_P = {"or": 3, "and": 4, "==": 5, "!=": 5, "is": 5, "<": 6, "<=": 6, ">": 6, ">=": 6, "??": 7, "+": 8, "-": 8,
      "*": 9, "/": 9, "%": 9}
_OPTEXT = {"or": "||", "and": "&&"}


def _is_ident(s):
    return isinstance(s, str) and s and _ident_start(s[0]) and all(_ident_char(c) for c in s) and s != "_"


def _free_in(e, name):
    """Does variable `name` occur free in core e?"""
    if isinstance(e, str):
        return e == name
    if not isinstance(e, list) or not e:
        return False
    h = e[0]
    if h == "lit":
        return False
    if h == "fn":
        return name not in _pat_names(e[1]) and _free_in(e[2], name)
    if h == "let":
        return _free_in(e[2], name) or (name not in _pat_names([e[1]]) and _free_in(e[3], name))
    if h == "?.":
        return _free_in(e[1], name) or (e[2] != name and _free_in(e[3], name))
    if h == "record":
        return any(_free_in(f[1], name) for f in e[1:])
    if h == "call":
        return any(_free_in(x, name) for x in e[2:])
    if h == ".":
        return _free_in(e[1], name)
    if h == "is":
        return _free_in(e[1], name)
    if h == "match":
        return _free_in(e[1], name) or any(
            (a[1] is None or name not in _pat_names([a[1]])) and _free_in(a[2], name) for a in e[2:])
    return any(_free_in(x, name) for x in e[1:])


def _pat_names(ps):
    out = []
    for p in ps:
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, list) and p and p[0] == "tuple":
            out.extend(_pat_names(p[1:]))
        elif isinstance(p, list) and p and p[0] == "fields":
            out.extend(_pat_names([f[1] for f in p[1:]]))
    return out


def _subst(e, old, new):
    """Rename free variable old to new in e (new is fresh, so nothing is captured)."""
    if isinstance(e, str):
        return new if e == old else e
    if not isinstance(e, list) or not e or e[0] == "lit":
        return e
    h = e[0]
    if h == "fn":
        return e if old in _pat_names(e[1]) else ["fn", e[1], _subst(e[2], old, new)]
    if h == "let":
        return ["let", e[1], _subst(e[2], old, new),
                e[3] if old in _pat_names([e[1]]) else _subst(e[3], old, new)]
    if h == "?.":
        return ["?.", _subst(e[1], old, new), e[2], e[3] if e[2] == old else _subst(e[3], old, new)]
    if h == "record":
        return ["record", *[[f[0], _subst(f[1], old, new)] for f in e[1:]]]
    if h == "call":
        return ["call", e[1], *[_subst(x, old, new) for x in e[2:]]]
    if h == ".":
        return [".", _subst(e[1], old, new), e[2]]
    if h == "is":
        return ["is", _subst(e[1], old, new), e[2]]
    if h == "match":
        return ["match", _subst(e[1], old, new),
                *[[a[0], a[1], a[2] if a[1] is not None and old in _pat_names([a[1]]) else _subst(a[2], old, new)]
                  for a in e[2:]]]
    return [h, *[_subst(x, old, new) for x in e[1:]]]


def _bad_under(e):
    """Is a free `_` of e somewhere the parser wouldn't read it as the enclosing placeholder's argument: inside an
    explicit lambda's body, a let's value, a built-in's function parameter, or an applied function's argument (except
    a bare one, which belongs outside)? Mirrors the parser's `_` rule."""
    if not isinstance(e, list) or not e or e[0] == "lit":
        return False
    h = e[0]
    if h == "fn":
        return "_" not in _pat_names(e[1]) and _free_in(e[2], "_")
    if h == "let":
        return _free_in(e[2], "_") or ("_" not in _pat_names([e[1]]) and _bad_under(e[3]))
    if h == "call":
        fns = FN_PARAMS.get(e[1], ())
        return any(_free_in(x, "_") if i in fns else _bad_under(x) for i, x in enumerate(e[2:]))
    if h == "apply":
        if len(e) == 3 and isinstance(e[1], list) and e[1] and e[1][0] == "fn":   # printed as `x |> (f)`
            return _bad_under(e[1]) or _bad_under(e[2])
        if _pipe_apply(e):   # printed as `x |> (f)`: x is read where the pipe is
            return _bad_under(e[2])
        return _bad_under(e[1]) or any(x != "_" and _free_in(x, "_") for x in e[2:])
    if h == "?.":
        return _bad_under(e[1]) or (e[2] != "_" and _bad_under(e[3]))
    if h == "record":
        return any(_bad_under(f[1]) for f in e[1:])
    if h in (".", "is"):
        return _bad_under(e[1])
    if h == "match":
        return _bad_under(e[1]) or any((a[1] is None or "_" not in _pat_names([a[1]])) and _bad_under(a[2])
                                       for a in e[2:])
    return any(_bad_under(x) for x in e[1:])


def _pipe_apply(e):
    """An application f(x) the parser makes from `x |> f`, x using the placeholder: it must print as a pipe, where x
    is read in the enclosing boundary (as an argument it would be a boundary of its own)."""
    return (len(e) == 3 and not (isinstance(e[1], list) and e[1] and e[1][0] == "fn") and e[2] != "_"
            and _free_in(e[2], "_") and not _free_in(e[1], "_"))


def _all_names(e, out=None):
    """Every string in a core (variables, parameters, fields...): a fresh name avoids them all."""
    out = set() if out is None else out
    if isinstance(e, str):
        out.add(e)
    elif isinstance(e, list):
        for x in e:
            _all_names(x, out)
    return out


class _Printer:
    def __init__(self):
        self.bound = []        # names bound around the node being printed
        self.chain = None      # (tmp, root text) while printing a ?. chain

    def pr(self, e, need, boundary=False):
        s, p = self.fmt(e, boundary)
        return f"({s})" if p < need else s

    def pattern(self, p):
        if isinstance(p, str):
            return p
        if p[0] == "tuple":
            return "[" + ", ".join(self.pattern(x) for x in p[1:]) + "]"
        return "{" + ", ".join(k if p2 == k and _is_ident(k) and k not in KEYWORDS else
                               f"{self.key(k)}: {self.pattern(p2)}" for k, p2 in p[1:]) + "}"

    def key(self, k):
        return k if _is_ident(k) and k not in KEYWORDS else json.dumps(k, ensure_ascii=False)

    def scoped(self, names, fn):
        self.bound.append(set(names))
        try:
            return fn()
        finally:
            self.bound.pop()

    def is_bound(self, name):
        return any(name in s for s in self.bound)

    def literal(self, v):
        if v is None or isinstance(v, bool):
            return json.dumps(v), 12
        if _num(v):
            return numstr(_norm(v)), (10 if v < 0 else 12)
        if isinstance(v, str):
            return json.dumps(v, ensure_ascii=False), 12
        if isinstance(v, list):
            return "[" + ", ".join(self.literal(x)[0] for x in v) + "]", 12
        if isinstance(v, dict):
            return "{" + ", ".join(f"{self.key(k)}: {self.literal(x)[0]}" for k, x in v.items()) + "}", 12
        raise ValueError("not printable: a literal")

    def fmt(self, e, boundary=False):
        if e is None or isinstance(e, (bool, int, float)):
            return self.literal(e)
        if isinstance(e, str):
            if self.chain and e == self.chain[0]:
                raise ValueError("not printable: ?. must be followed by a field or a method")
            if e == "_":
                return "_", 12
            if not _is_ident(e) or e in KEYWORDS:
                raise ValueError(f"not printable: variable {e!r}")
            return e, 12
        h = e[0]
        if h == "lit":
            return self.literal(e[1])
        if h == "list":
            return "[" + ", ".join(self.pr(x, 0) for x in e[1:]) + "]", 12
        if h == "record":
            return "{" + ", ".join(f"{self.key(k)}: {self.pr(x, 0)}" for k, x in e[1:]) + "}", 12
        if h == "fn":
            params, body = e[1], e[2]
            if params == ["_"] and boundary and body != "_" and _free_in(body, "_") and not _bad_under(body):
                return self.fmt(body)
            if params == ["_"] and not _bad_under(body):   # `_ => …` reads back as this very function
                return "_ => " + self.scoped(["_"], lambda: self.pr(body, 0)), 0
            if "_" in _pat_names(params):
                taken = _all_names(body)
                fresh = next(n for n in (f"it{i}" if i else "it" for i in range(10000))
                             if n not in taken and not self.is_bound(n))
                params = [fresh if p == "_" else p for p in params]
                body = _subst(body, "_", fresh)
            ps = params[0] if len(params) == 1 and isinstance(params[0], str) else \
                "(" + ", ".join(self.pattern(p) for p in params) + ")"
            return f"{ps} => " + self.scoped(_pat_names(params), lambda: self.pr(body, 0)), 0
        if h == "call":
            name, args = e[1], e[2:]
            fns = FN_PARAMS.get(name, ())
            if args and not (isinstance(args[0], list) and args[0] and args[0][0] == "fn"):
                recv = self.recv(args[0])
                rest = ", ".join(self.pr(x, 0, i in fns) for i, x in enumerate(args[1:], 1))
                return f"{recv}.{name}({rest})", 11
            return f"{name}(" + ", ".join(self.pr(x, 0, i in fns) for i, x in enumerate(args)) + ")", 11
        if h == "apply":
            f, args = e[1], e[2:]
            if len(args) == 1 and isinstance(f, list) and f and f[0] == "fn":
                return f"{self.pr(args[0], 2)} |> ({self.fmt(f, True)[0]})", 1
            if _pipe_apply(e):
                rhs = f if isinstance(f, str) and f != "_" and self.is_bound(f) else f"({self.fmt(f)[0]})"
                return f"{self.pr(args[0], 2)} |> {rhs}", 1
            if isinstance(f, str) and f != "_" and self.is_bound(f):
                ftext = f
            else:
                s, p = self.fmt(f)
                ftext = f"({s})"
            return ftext + "(" + ", ".join(self.pr(x, 0, True) for x in args) + ")", 11
        if h == ".":
            f = int(e[2]) if isinstance(e[2], float) else e[2]
            if isinstance(f, int) or _is_ident(f):
                return f"{self.recv(e[1])}.{f}", 11
            if self.chain and e[1] == self.chain[0]:
                raise ValueError("not printable: ?. followed by a field that isn't a name")
            return f"{self.recv(e[1])}[{json.dumps(f, ensure_ascii=False)}]", 11
        if h == "?.":
            root = self.pr(e[1], 11)
            saved = self.chain
            self.chain = (e[2], root + "?")
            try:
                text = self.scoped([e[2]], lambda: self.fmt(e[3])[0])
            finally:
                self.chain = saved
            return text, 10.5   # a ?. chain takes every postfix after it: parenthesised to be a receiver
        if h == "index":
            return f"{self.pr(e[1], 11)}[{self.pr(e[2], 0)}]", 11
        if h == "??":
            return f"{self.pr(e[1], 8)} ?? {self.pr(e[2], 7)}", 7
        if h in _P:
            p = _P[h]
            if h == "is":
                return f"{self.pr(e[1], 6)} is {'|'.join(e[2])}", 5
            return f"{self.pr(e[1], p)} {_OPTEXT.get(h, h)} {self.pr(e[2], p + 1)}", p
        if h == "not":
            return "!" + self.pr(e[1], 10), 10
        if h == "neg":
            s = self.pr(e[1], 10)
            return "-" + (f"({s})" if s.startswith("-") else s), 10
        if h == "if":
            return f"{self.pr(e[1], 3)} ? {self.pr(e[2], 2)} : {self.pr(e[3], 2)}", 2
        if h == "let":
            v = self.pr(e[2], 0)
            return f"let {self.pattern(e[1])} = {v}; " + self.scoped(_pat_names([e[1]]),
                                                                    lambda: self.pr(e[3], 0)), 0
        if h == "match":
            arms = []
            for kind, pat, body in e[2:]:
                head = kind + (f"({self.pattern(pat)})" if pat is not None else "")
                arms.append(f"{head} => " + self.scoped(_pat_names([pat]) if pat is not None else [],
                                                        lambda: self.pr(body, 0)))
            return f"match {self.pr(e[1], 3)} {{ " + ", ".join(arms) + " }", 12
        raise ValueError(f"not printable: {h}")

    def recv(self, e):
        """A receiver of .field or .method(): the ?. temporary prints as `root?`."""
        if self.chain and e == self.chain[0]:
            return self.chain[1]
        if _num(e):   # 2.1 would lex as a number
            return f"({self.literal(e)[0]})"
        return self.pr(e, 11)


def to_text(core, exact=False):
    """Core -> source text. What the parser produced compiles back to the very same core; a hand-written core may
    come back different but equivalent (e.g. a `_` parameter named `it`). exact=True raises ValueError unless the
    text compiles back to the same core: use it before showing a core to a person as what will run."""
    e = validate(core)
    text = "_" if e == ["fn", ["_"], "_"] else _Printer().pr(e, 0, True)
    if exact and not round_trips(core, text):
        raise ValueError("this core doesn't print back to itself: " + text)
    return text


def round_trips(core, text=None):
    """Does the core print to text that compiles back to the very same core?"""
    try:
        text = to_text(core) if text is None else text
        return compile(text) == core
    except (ValueError, TwigError):
        return False


# ----------------------------------------------------------------------------------------------- the type checker
# Types are grovy schemas (schema.py's subset); True is "anything". Functions are ("fn", node, scope) and are
# checked where they're applied, with the argument types of that place (no recursion, so this terminates).

ANY = True
BOOL, NUM, INT, STR, NULL = ({"type": t} for t in ("boolean", "number", "integer", "string", "null"))
ERR_T = {"type": "object", "properties": {"code": STR, "message": STR}, "required": ["code", "message"],
         "additionalProperties": False}
UNKNOWN_T = {"type": "object", "properties": {"reason": STR, "since": ANY}, "required": ["reason"],
             "additionalProperties": False}
_KIND_OF = {"integer": "number"}
MAX_CHECK_WORK = 50_000   # steps (and types compared, scopes copied, by their size); beyond it, everything is "any"
MAX_TYPE = 200            # nodes of a type the checker builds ([x, x], {a: x}, map, zip ...); beyond it, just its kind


def _kinds(t):
    """The JSON kinds a type allows ("number" covers integer), or None for anything."""
    if isinstance(t, tuple):
        return {"function"}
    if t is True or not isinstance(t, dict) or not t or "$ref" in t:
        return None
    if "oneOf" in t:
        return {"object"}
    ty = t.get("type")
    if ty is None:
        vals = [t["const"]] if "const" in t else t.get("enum")
        if vals is not None:
            return {_KIND_OF.get(schema._json_type(v), schema._json_type(v)) for v in vals}
        if "properties" in t:
            return {"object"}
        if "items" in t or "prefixItems" in t:
            return {"array"}
        return None
    return {_KIND_OF.get(x, x) for x in (ty if isinstance(ty, list) else [ty])}


def _label(t):
    return "function" if isinstance(t, tuple) else schema.type_label(t)


def _non_null(t):
    if isinstance(t, dict) and isinstance(t.get("type"), list) and "null" in t["type"]:
        rest = [x for x in t["type"] if x != "null"]
        return {**t, "type": rest[0] if len(rest) == 1 else rest} if rest else t
    return t


def _same(a, b):
    """Equal types (no function type is). Uncharged: _Checker.same charges for it."""
    if isinstance(a, tuple) or isinstance(b, tuple):
        return False
    if a is b:
        return True
    try:
        return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    except RecursionError:
        return False


def _schema_of(t):
    return ANY if isinstance(t, tuple) else t


_NEED = {"list": ({"array"}, "a list"), "str": ({"string"}, "a string"), "num": ({"number"}, "a number"),
         "rec": ({"object"}, "a record"), "fn": ({"function"}, "a function"),
         "strlist": ({"string", "array"}, "a string or a list"),
         "sized": ({"string", "array", "object"}, "a string, list or record"),
         "scalar": ({"number", "string", "boolean", "null"}, "a number, string, bool or null")}
# name -> argument kinds ("any" unchecked); the function arguments' parameters are typed in _Checker.call
_SIG = {
    "map": ("list", "fn"), "filter": ("list", "fn"), "reduce": ("list", "any", "fn"), "sort_by": ("list", "fn"),
    "sort": ("list",), "reverse": ("list",), "take": ("list", "num"), "drop": ("list", "num"),
    "zip": ("list", "list"), "flat_map": ("list", "fn"), "any": ("list", "fn"), "all": ("list", "fn"),
    "count": ("list", "fn"), "sum": ("list",), "min": ("list",), "max": ("list",), "group_by": ("list", "fn"),
    "unique": ("list",), "range": ("num", "num"), "len": ("sized",), "keys": ("rec",), "values": ("rec",),
    "entries": ("rec",), "merge": ("rec", "rec"), "pick": ("rec", "list"), "omit": ("rec", "list"),
    "has": ("rec", "str"), "lower": ("str",), "upper": ("str",), "trim": ("str",), "split": ("str", "str"),
    "join": ("list", "str"), "contains": ("strlist", "any"), "starts_with": ("str", "str"),
    "ends_with": ("str", "str"), "replace": ("str", "str", "str"), "matches": ("str", "str"), "glob": ("str", "str"),
    "str": ("scalar",), "round": ("num",), "floor": ("num",), "ceil": ("num",), "abs": ("num",),
    "clamp": ("num", "num", "num"), "duration": ("str",), "bytes": ("str",), "bind": ("fn",),
}
_ELEM_FNS = {"map", "filter", "sort_by", "flat_map", "any", "all", "count", "group_by"}


class _Checker:
    def __init__(self, positions, env):
        self.pos = positions or {}
        self.env = env
        self.errors = []
        self.seen = set()      # errors given (as their json), so each is given once
        self.work = 0
        self.sizes = {}        # id(type built here) -> its size in nodes (MAX_TYPE); a schema given counts 1
        self.keep = []         # the types measured, so no id is reused
        self.guarded = set()   # ids of field accesses under ?? or ?.: a missing field there is expected
        self.has = []          # (receiver, field) proven present by has(receiver, "field") && ...

    def error(self, at, msg, warning=False):
        e = {"message": msg, "line": at[0] if at else None, "col": at[1] if at else None}
        if warning:
            e["severity"] = "warning"
        key = json.dumps(e, sort_keys=True)
        if key not in self.seen:
            self.seen.add(key)
            self.errors.append(e)

    def same(self, a, b):
        """_same, charged for the text it compares: types are never compared for free."""
        if a is b or isinstance(a, tuple) or isinstance(b, tuple):
            return _same(a, b)
        try:
            ta, tb = json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True)
        except RecursionError:
            return False
        self.work += (len(ta) + len(tb)) // 64
        return ta == tb

    def made(self, t, parts, kind):
        """A type built from parts: itself, or just {"type": kind} once it's over MAX_TYPE nodes (types grow
        exponentially through applications: f(x) = {a: x, b: x}; f(f(f(...))))."""
        n = 1 + sum(self.sizes.get(id(x), 1) for x in parts)
        self.work += len(parts)
        if n > MAX_TYPE:
            return {"type": kind}
        self.sizes[id(t)] = n
        self.keep.append(t)
        return t

    def scope(self, sc):
        """A copy of a scope to bind in, charged for its size."""
        self.work += len(sc) // 16
        return dict(sc)

    def guard(self, e):
        """Mark the field accesses along e's chain (a.b.c, a?.b, a.b.len()) as allowed to miss."""
        while isinstance(e, list) and e:
            if e[0] in (".", "index"):
                self.guarded.add(id(e))
                e = e[1]
            elif e[0] == "?.":
                self.guard(e[3])
                e = e[1]
            elif e[0] == "call" and len(e) > 2:
                e = e[2]
            else:
                return

    def lenient(self, e):
        f = e[2][1] if e[0] == "index" and isinstance(e[2], list) and e[2][:1] == ["lit"] else e[2]
        if id(e) in self.guarded:
            return True
        if not self.has:
            return False
        key = json.dumps(e[1])
        self.work += len(key) // 64
        return (key, f) in self.has

    def has_test(self, c):
        """has(x, "f") as a condition: (x, "f"), else None."""
        if isinstance(c, list) and len(c) == 4 and c[:2] == ["call", "has"] and isinstance(c[3], list) \
                and c[3][:1] == ["lit"] and isinstance(c[3][1], str):
            key = json.dumps(c[2])
            self.work += len(key) // 64
            return (key, c[3][1])
        return None

    def where(self, e, at):
        return self.pos.get(id(e), at) if isinstance(e, list) else at

    def need(self, name, kind, t, at):
        ks = _kinds(t)
        allowed, want = _NEED[kind]
        if ks is not None and not (ks & allowed):
            self.error(at, f"{name}: expected {want}, got {_label(t)}")

    def field(self, t, name, at, prefix=None, lenient=False):
        ks = _kinds(t)
        if ks is None:
            return ANY
        t = _non_null(t)
        ks = ks - {"null"}
        if not ks:
            return ANY
        if isinstance(name, int) and ks == {"array"}:
            pre = t.get("prefixItems")
            if pre:
                if name < len(pre):
                    return pre[name]
                if t.get("items", False) is False:
                    self.error(at, f".{name}: a tuple of {len(pre)}")
                    return ANY
            return t.get("items", ANY)
        key = str(name)
        if ks == {"array"}:
            self.error(at, f"no field .{key} on a list")
            return ANY
        if ks == {"object"}:
            if "oneOf" in t:
                found = [b["properties"][key] for b in t["oneOf"] if key in (b.get("properties") or {})]
                if not found:
                    names = sorted({k for b in t["oneOf"] for k in (b.get("properties") or {})})
                    near = _near_msg(key, names)
                    self.error(at, f'unknown field "{key}"' + (near or ": expected " + ", ".join(names)),
                               warning=lenient)
                    return ANY
                return found[0] if all(self.same(found[0], f) for f in found) else ANY
            props = t.get("properties") or {}
            if key in props:
                return props[key]
            ap = t.get("additionalProperties", not props)
            if ap is False:   # under ?? / ?. / has() a missing field is expected: only a warning there
                what = prefix or "field"
                near = _near_msg(key, props)
                self.error(at, f'unknown {what} "{key}"' + (near or (": expected " + ", ".join(sorted(props))
                                                                     if props else "")), warning=lenient)
                return ANY
            return ANY if ap is True else ap
        if not (ks & {"object", "array"}):
            self.error(at, f"no field .{key} on a {_label(t)}")
        return ANY

    def bind(self, p, t, sc, at):
        self.work += 1
        if isinstance(p, str):
            sc[p] = t
            return
        if p[0] == "tuple":
            for i, sub in enumerate(p[1:]):
                self.bind(sub, self.field(t, i, at) if _kinds(t) == {"array"} else ANY, sc, at)
            return
        for k, sub in p[1:]:
            self.bind(sub, self.field(t, k, at), sc, at)

    def apply(self, ft, args, at, what=None):
        if isinstance(ft, tuple) and ft[0] == "partial":
            return self.apply(ft[1], list(ft[2]) + list(args), at, what)
        if isinstance(ft, tuple):
            _, node, sc = ft
            params = node[1]
            if len(params) != len(args):
                n = len(params)
                self.error(at, (f"{what}: the function should take {len(args)} argument"
                                f"{'' if len(args) == 1 else 's'}, it takes {n}") if what else
                           f"the function takes {n} argument{'' if n == 1 else 's'}, got {len(args)}")
                return ANY
            sc2 = self.scope(sc)
            pat = self.where(node, at)
            for p, a in zip(params, args):
                self.bind(p, a, sc2, pat)
            return self.typ(node[2], sc2, pat)
        ks = _kinds(ft)
        if ks is not None and "function" not in ks:
            self.error(at, f"not a function: {_label(ft)}")
        return ANY

    def typ(self, e, sc, at):
        self.work += 1
        if self.work > MAX_CHECK_WORK:
            return ANY
        at = self.where(e, at)
        if e is None:
            return NULL
        if isinstance(e, bool):
            return BOOL
        if isinstance(e, (int, float)):
            return INT if _int(_norm(e)) else NUM
        if isinstance(e, str):
            if e in sc:
                return sc[e]
            if self.env is None:
                return ANY
            return self.field(self.env, e, at, "variable")
        h = e[0]
        if h == "lit":
            return {"type": schema._json_type(e[1])} if not isinstance(e[1], (list, dict)) else ANY
        if h == "list":
            ts = [_schema_of(self.typ(x, sc, at)) for x in e[1:]]
            items = ts[0] if ts and all(self.same(ts[0], t) for t in ts) else ANY
            return self.made({"type": "array", "items": items}, [items], "array") if items is not True \
                else {"type": "array"}
        if h == "record":
            props = {k: _schema_of(self.typ(x, sc, at)) for k, x in e[1:]}   # open: the same function may well be
            return self.made({"type": "object", "properties": props, "required": list(props),   # given other shapes
                              "additionalProperties": True}, list(props.values()), "object")
        if h == "fn":
            return ("fn", e, sc)
        if h == "call":
            return self.call(e, sc, at)
        if h == "apply":
            ft = self.typ(e[1], sc, at)
            return self.apply(ft, [self.typ(x, sc, at) for x in e[2:]], at)
        if h == ".":
            f = int(e[2]) if isinstance(e[2], float) else e[2]
            return self.field(self.typ(e[1], sc, at), f, at, lenient=self.lenient(e))
        if h == "?.":
            self.guard(e[3])
            t = self.typ(e[1], sc, at)
            sc2 = self.scope(sc)
            sc2[e[2]] = _non_null(t)
            return self.typ(e[3], sc2, at)
        if h == "index":
            t = self.typ(e[1], sc, at)
            i = e[2]
            self.typ(i, sc, at)
            if isinstance(i, list) and i[0] == "lit" and isinstance(i[1], str):
                return self.field(t, i[1], at, lenient=self.lenient(e))
            if _int(i) and i >= 0:
                return self.field(t, i, at)
            return t.get("items", ANY) if _kinds(t) == {"array"} else ANY
        if h == "??":
            self.guard(e[1])
            a = self.typ(e[1], sc, at)
            b = self.typ(e[2], sc, at)
            a = _non_null(a)
            return a if self.same(a, b) else ANY
        if h in ("and", "or", "not"):
            proven = self.has_test(e[1]) if h == "and" else None
            for i, x in enumerate(e[1:]):
                if i == 1 and proven:
                    self.has.append(proven)
                try:
                    t = self.typ(x, sc, at)
                finally:
                    if i == 1 and proven:
                        self.has.pop()
                ks = _kinds(t)
                if ks is not None and "boolean" not in ks:
                    self.error(self.where(x, at), f"{_OPTEXT.get(h, '!')}: expected a bool, got {_label(t)}")
            return BOOL
        if h == "neg":
            t = self.typ(e[1], sc, at)
            self.need("-", "num", t, at)
            return NUM
        if h in ("==", "!="):
            ts = [self.typ(e[1], sc, at), self.typ(e[2], sc, at)]
            for x, other in ((e[1], ts[1]), (e[2], ts[0])):   # "idel" against an enum: always false, a fail-open typo
                if isinstance(x, list) and x[:1] == ["lit"] and isinstance(x[1], str) and isinstance(other, dict):
                    allowed = other.get("enum") if "enum" in other else [other["const"]] if "const" in other else None
                    if allowed is not None and all(isinstance(v, str) for v in allowed) and x[1] not in allowed:
                        self.error(self.where(x, at), f'"{x[1]}" is not one of '
                                   + ", ".join(json.dumps(v, ensure_ascii=False) for v in allowed))
            return BOOL
        if h in ("<", "<=", ">", ">=", "+", "-", "*", "/", "%"):
            a = self.typ(e[1], sc, at)
            b = self.typ(e[2], sc, at)
            ka, kb = _kinds(a), _kinds(b)
            one = lambda k: k is not None and len(k) == 1   # noqa: E731
            if h in ("-", "*", "/", "%"):
                for t in (a, b):
                    self.need(h, "num", t, at)
                return INT if self.same(a, INT) and self.same(b, INT) and h != "/" else NUM
            if one(ka) and one(kb):
                ok = ka == kb and ka <= ({"number", "string"} if h != "+" else {"number", "string", "array"})
                if not ok:
                    self.error(at, f"{h}: can't {'add' if h == '+' else 'compare'} {_label(a)} and {_label(b)}")
            if h != "+":
                return BOOL
            if ka == kb == {"string"}:
                return STR
            if ka == kb == {"number"}:
                return INT if self.same(a, INT) and self.same(b, INT) else NUM
            if ka == kb == {"array"}:
                return a if self.same(a, b) else {"type": "array"}
            return ANY
        if h == "if":
            c = self.typ(e[1], sc, at)
            ks = _kinds(c)
            if ks is not None and "boolean" not in ks:
                self.error(at, f"if: expected a bool, got {_label(c)}")
            a = self.typ(e[2], sc, at)
            b = self.typ(e[3], sc, at)
            return a if self.same(a, b) else ANY
        if h == "let":
            v = self.typ(e[2], sc, at)
            sc2 = self.scope(sc)
            self.bind(e[1], v, sc2, at)
            return self.typ(e[3], sc2, at)
        if h == "match":
            t = self.typ(e[1], sc, at)
            out = []
            for kind, pat, body in e[2:]:
                sc2 = self.scope(sc)
                if pat is not None:
                    self.bind(pat, _non_null(t) if kind == "ok" else ERR_T if kind == "err" else UNKNOWN_T, sc2, at)
                out.append(self.typ(body, sc2, at))
            return out[0] if all(self.same(out[0], x) for x in out) else ANY
        if h == "is":
            self.typ(e[1], sc, at)
            x = e[1]
            if "none" in e[2] and isinstance(x, list) and x[0] == "." and isinstance(x[2], str):
                t = _non_null(self.typ(x[1], sc, at))
                if isinstance(t, dict) and x[2] in (t.get("properties") or {}) and x[2] not in (t.get("required") or []):
                    self.error(self.where(x, at), f'"{x[2]}" may be missing, and a missing field is an Err, not none: '
                               f'use has(x, "{x[2]}") or ?? to test it', warning=True)
            return BOOL
        return ANY

    def call(self, e, sc, at):
        name, args = e[1], e[2:]
        ts = [self.typ(x, sc, at) for x in args]
        for i, (kind, t) in enumerate(zip(_SIG[name], ts)):
            if kind != "any":
                self.need(name, kind, t, self.where(args[i], at))
        t0 = ts[0] if ts else ANY
        elem = t0.get("items", ANY) if isinstance(t0, dict) and _kinds(t0) == {"array"} else ANY
        fres = ANY
        if name in _ELEM_FNS and len(ts) > 1:
            fres = self.apply(ts[1], [elem], self.where(args[1], at), name)
        elif name == "reduce":
            fres = self.apply(ts[2], [ANY, elem], self.where(args[2], at), name)
        if name == "map":
            return self.made({"type": "array", "items": _schema_of(fres)}, [fres], "array") if fres is not True \
                else {"type": "array"}
        if name in ("filter", "sort_by", "sort", "take", "drop", "reverse", "unique"):
            return t0 if _kinds(t0) == {"array"} else {"type": "array"}
        if name == "flat_map":
            return fres if _kinds(fres) == {"array"} else {"type": "array"}
        if name in ("any", "all", "has", "contains", "starts_with", "ends_with", "matches", "glob"):
            return BOOL
        if name in ("count", "len"):
            return INT
        if name in ("sum", "abs", "clamp", "duration"):
            return NUM
        if name == "bytes":
            return INT
        if name in ("round", "floor", "ceil"):
            return INT
        if name in ("min", "max"):
            return elem
        if name == "group_by":
            return self.made({"type": "object", "additionalProperties": _schema_of(t0)}, [t0], "object")
        if name == "zip":
            e1 = ts[1].get("items", ANY) if isinstance(ts[1], dict) and _kinds(ts[1]) == {"array"} else ANY
            pair = self.made({"type": "array", "prefixItems": [_schema_of(elem), _schema_of(e1)], "items": False},
                             [elem, e1], "array")
            return self.made({"type": "array", "items": pair}, [pair], "array")
        if name == "range":
            return {"type": "array", "items": INT}
        if name == "keys":
            return {"type": "array", "items": STR}
        if name in ("lower", "upper", "trim", "replace", "join", "str"):
            return STR
        if name == "split":
            return {"type": "array", "items": STR}
        if name in ("merge", "pick", "omit"):
            return {"type": "object"}
        if name == "bind":
            return ("partial", ts[0], ts[1:])
        if name == "reduce":
            return fres
        return ANY


def check(core, input=None, env=None, positions=None):   # noqa: A002
    """Type-check a core. `input`: the schema of the value it's applied to (then the core must be a function);
    `env`: a record schema for its free variables. Returns a list of {message, line, col} (line/col None when the
    core came without positions). Checks: field names (with a suggestion), what a built-in or an operator expects
    against what it's given when both are known, the arity of functions. Doesn't check: anything typed "any",
    nullability (`.x` on a value that may be null), the bodies of functions that are never applied."""
    def fail(msg):
        return [{"message": msg, "line": None, "col": None}]
    try:
        e = validate(core)
    except CoreError as err:
        return fail(str(err))
    for what, sch in (("input", input), ("env", env)):
        if sch is not None:
            try:
                schema.check_schema(sch, what)
            except ValueError as err:
                return fail(f"bad {what} schema: {err}")
            except RecursionError:
                return fail(f"bad {what} schema: nested too deeply")
    c = _Checker(positions, env)
    try:
        t = c.typ(e, {}, None)
        if input is not None:
            if isinstance(t, tuple):
                c.apply(t, [input], c.where(e, (1, 1) if positions is not None else None))
            elif _kinds(t) is not None:
                props = input.get("properties") if isinstance(input, dict) else None
                env_props = (env or {}).get("properties") or {} if isinstance(env, dict) else {}
                fields = [k for k in (props or {}) if _is_ident(k) and k not in env_props and _free_in(e, k)]
                hint = (" (did you mean " + ", ".join("_." + f for f in fields[:3]) + "? the input's fields are read "
                        "from _)") if fields else ""
                c.error(c.where(e, None), f"expected a function to apply to the input, got {_label(t)}{hint}")
    except RecursionError:
        c.error(None, "too deeply nested to check")
    return c.errors
