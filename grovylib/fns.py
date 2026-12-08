"""twig at the boundary: functions as command arguments (docs/commands.md §5; DESIGN.md → "twig at the boundary").

A schema says an argument is a function with the `fn` keyword (grovylib/schema.py):

    {"fn": {"input": SCHEMA, "env": SCHEMA}}      Fn<input, _>: a twig applied to a value of that schema

The caller gives twig **source** (a string: parsed, then checked against the input schema) or its **core** (a JSON
array: shape-checked, size-bounded, then checked the same way). Either way the command gets the core; a parse or
type error is `invalid`, with `data.errors` = [{message, line, col}] (positions for source). The evaluation happens
in the daemon, with a fuel budget for what it is used for, never under Store.lock. Every result is JSON; a runtime
failure is an {"$err": ...} value, never an exception.
"""
import json
import threading
import time

from . import schema, twig

FUEL_WHERE = 200_000      # a `where` / `sort_by` over a command's list: one run for the whole list
FUEL_WATCH = 100_000      # a watch's map/filter, per change
FUEL_RULE = 100_000       # a rule's function, per run
FUEL_CONDITION = 10_000   # a grant condition, per decision (it runs on every call it applies to)
CORE_MAX = 256 * 1024     # bytes of JSON in a core given as an argument (source is at most twig.MAX_SOURCE)
# Every principal but you (a session, a program on this computer, and a rule as its creator) has one fuel budget for
# all the twig it makes grovy run (where, watch map/filter, rule functions): BUDGET_RATE a second, up to
# BUDGET_BURST at once. Spent: its functions give Err "budget" (a where call: unavailable) until it refills.
BUDGET_RATE, BUDGET_BURST = 500_000, 1_000_000
_budgets = {}
_budget_lock = threading.Lock()


LOCAL_SCALE = 4   # every `local` connection has its own budget, and all of them together this many budgets' worth
_sids = {"at": 0.0, "map": {}}


def _session_sid(name):
    """A session's stable id (sessions.json `created`), cached a couple of seconds; its name when it has none."""
    now = time.monotonic()
    if now - _sids["at"] > 2:
        try:
            from . import sessions
            reg = sessions.registry()
            m = {}
            for k, v in reg.items():
                if isinstance(v, dict) and v.get("created") is not None:
                    for n in [k, *(v.get("aliases") or [])]:
                        m.setdefault(n, v["created"])
            _sids.update(at=now, map=m)
        except (OSError, ValueError):
            pass
    got = _sids["map"].get(name)
    return got if got is not None else name


def budget_key(caller):
    """Whose budgets `caller`'s twig is charged to: a tuple of keys (all must have room), or None for you and grovy
    itself. A session's is its stable id (a rename keeps it); a program on this computer has one per connection,
    plus a ceiling for all of them; a rule's is its creator's (a `local` creator's: per rule, under that ceiling)."""
    if caller is None:
        return None
    if getattr(caller, "rule", None) is not None:
        c = caller.creator
        if c is not None and c.principal == "local":
            return ("rule:" + str(caller.rule), "local:*")
        return budget_key(c) if c is not None else ("rule:" + str(caller.rule),)
    if caller.principal in ("user", "grovy"):
        return None
    if caller.principal == "local":
        return (json.dumps(["local", id(caller.conn) if caller.conn is not None else None]), "local:*")
    if caller.principal == "session":
        return (json.dumps(["session", _session_sid(caller.session)]),)
    return (json.dumps([caller.principal, caller.session]),)


def _scale(k):
    return LOCAL_SCALE if k == "local:*" else 1


def _available(keys):
    if keys is None:
        return None
    if isinstance(keys, str):
        keys = (keys,)
    now = time.monotonic()
    with _budget_lock:
        have = None
        for k in keys:
            burst, rate = BUDGET_BURST * _scale(k), BUDGET_RATE * _scale(k)
            tokens, at = _budgets.get(k, (burst, now))
            tokens = min(burst, tokens + (now - at) * rate)
            _budgets[k] = (tokens, now)
            have = tokens if have is None else min(have, tokens)
        return have


def _charge(keys, used):
    if keys is None or not used:
        return
    if isinstance(keys, str):
        keys = (keys,)
    with _budget_lock:
        for k in keys:
            tokens, at = _budgets.get(k, (BUDGET_BURST * _scale(k), time.monotonic()))
            _budgets[k] = (tokens - used, at)


BUDGET_ERR = {"$err": {"code": "budget", "message": "this caller's twig budget is used up for now: try again "
                                                    "in a moment"}}


def run_as(key, core, input, env, fuel):   # noqa: A002
    """twig.run, charged to budget `key` (None: no budget), with at most what is left of it."""
    have = _available(key)
    capped = False
    if have is not None:
        if have < 1:
            return dict(BUDGET_ERR)
        capped = have < fuel
        fuel = int(min(fuel, have))
    stats = {}
    out = twig.run(core, input, env, fuel, stats)
    _charge(key, twig.fuel_used(stats, fuel))
    if capped and is_err(out) and out["$err"]["code"] == "fuel":   # out of the budget, not of its own fuel
        return dict(BUDGET_ERR)
    return out


def as_core(text):
    """A function given as text (CLI word, query parameter): its core when it is a JSON ["twig", ...] array, else
    the text itself (source, even one that starts with a list: `["a"]`, `[_.a, _.b]`)."""
    if isinstance(text, str) and text.lstrip().startswith("["):
        try:
            v = json.loads(text)
        except ValueError:
            return text
        if isinstance(v, list) and v[:1] == ["twig"]:
            return v
    return text


class BudgetError(ValueError):
    """The caller's twig budget is spent (unavailable, for a moment)."""


class FnError(schema.SchemaError):
    """A function argument that doesn't compile or check: `errors` [{message, line, col, severity?}]."""

    def __init__(self, path, message, errors=None):
        super().__init__(path, message, None)
        self.errors = errors or []


def _where(e):
    return f"{e['line']}:{e['col']}: " if e.get("line") else ""


def compile_fn(value, input=None, env=None, path="fn"):   # noqa: A002
    """Source text or core -> a checked core ["twig", 1, expr]. Raises FnError."""
    pos = None
    if isinstance(value, str):
        try:
            core, pos = twig.parse(value)
        except twig.TwigError as e:
            raise FnError(path, f"{_where(e.to_json())}{e.message}", [e.to_json()]) from None
        except RecursionError:   # parse() counts depth; a backstop
            raise FnError(path, "nested too deeply") from None
    elif isinstance(value, list):
        try:
            size = len(json.dumps(value))
        except (TypeError, ValueError):
            raise FnError(path, "a twig core is JSON") from None
        if size > CORE_MAX:
            raise FnError(path, f"too large ({size} bytes of core, max {CORE_MAX})")
        try:
            twig.validate(value)
        except twig.CoreError as e:
            raise FnError(path, str(e), [{"message": str(e), "line": None, "col": None}]) from None
        except RecursionError:
            raise FnError(path, "bad core: nested too deeply") from None
        core = json.loads(json.dumps(value))   # a copy nobody else holds
    else:
        raise FnError(path, "a twig function: source text (e.g. '_.state == \"idle\"') or its core (a JSON array)")
    errs = twig.check(core, input=input, env=env, positions=pos)
    hard = [e for e in errs if e.get("severity") != "warning"]
    if hard:
        raise FnError(path, "; ".join(_where(e) + e["message"] for e in hard[:5])
                      + (f" (and {len(hard) - 5} more)" if len(hard) > 5 else ""), errs)
    return core


def text(core):
    """A core as text, for people (the exact form when there is one)."""
    try:
        return twig.to_text(core, exact=True)
    except Exception:
        try:
            return twig.to_text(core)
        except Exception:
            return json.dumps(core)


def run(core, input, env=None, fuel=FUEL_WATCH, who=None):   # noqa: A002
    """Apply a function core to one input: its JSON result ({"$err": ...} for a failure). Never raises. `who`: the
    budget it is charged to (budget_key)."""
    return run_as(who, core, input, env, fuel)


def is_err(v):
    return isinstance(v, dict) and len(v) == 1 and "$err" in v


def is_unknown(v):
    return isinstance(v, dict) and len(v) == 1 and "$unknown" in v


def describe(v):
    """A short reason for a value that isn't a usable result (an Err, an Unknown, the wrong kind)."""
    if is_err(v):
        e = v["$err"]
        return f"{e.get('code')}: {e.get('message')}"
    if is_unknown(v):
        return "unknown: " + str(v["$unknown"].get("reason"))
    return "got " + ("nothing (null)" if v is None else "a bool" if isinstance(v, bool) else "a string"
                     if isinstance(v, str) else "a number" if isinstance(v, (int, float)) else "a record"
                     if isinstance(v, dict) else "a list" if isinstance(v, list) else type(v).__name__)


def _map_core(core):
    """[x...] -> [f(x)...] as one run: the fuel is for the whole list."""
    return ["twig", core[1], ["fn", ["$xs"], ["call", "map", "$xs", core[2]]]]


def map_all(core, items, fuel, who=None):
    """[f(x) for x in items] in one run with `fuel` for all of them; raises ValueError(why) on a fatal failure."""
    got = run_as(who, _map_core(core), items, None, fuel)
    if is_err(got) and got["$err"]["code"] == "budget":
        raise BudgetError(got["$err"]["message"])
    if not isinstance(got, list):
        raise ValueError(describe(got))
    return got


def apply_list(items, where=None, sort_by=None, label=None, fuel=FUEL_WHERE, who=None):
    """A command's list filtered by `where` (Fn<item, Bool>) and ordered by `sort_by` (Fn<item, Number|String>).
    A condition that isn't true or false for some item (an Err, an Unknown, a missing field) is an error for the
    whole call, never a guess: default it with `??`. Raises ValueError(message)."""
    label = label or (lambda x: "")
    if where is not None:
        got = map_all(where, items, fuel, who)
        keep = []
        for x, ok in zip(items, got):
            if not isinstance(ok, bool):
                name = label(x)
                raise ValueError(f"where: {'for ' + repr(name) + ': ' if name else ''}{describe(ok)} "
                                 "(a condition must give true or false: default a missing value with ??)")
            if ok:
                keep.append(x)
        items = keep
    if sort_by is not None and items:
        keys = map_all(sort_by, items, fuel, who)
        kinds = {("n" if isinstance(k, (int, float)) and not isinstance(k, bool) else "s" if isinstance(k, str)
                  else "?") for k in keys}
        if "?" in kinds or len(kinds) > 1:
            bad = next((k for k in keys if not isinstance(k, (int, float, str)) or isinstance(k, bool)), keys[0])
            raise ValueError("sort_by: every key a number, or every key a string" +
                             (f" ({describe(bad)})" if "?" in kinds else " (got both)"))
        order = sorted(range(len(items)), key=lambda i: keys[i])
        items = [items[i] for i in order]
    return items


def fn_schema(input=None, env=None, doc=""):   # noqa: A002
    """The schema of a function argument: Fn<input, _>."""
    s = {"fn": {}, "type": ["string", "array"]}   # source text, or core: what a form or the CLI sees
    if input is not None:
        s["fn"]["input"] = input
    if env is not None:
        s["fn"]["env"] = env
    if doc:
        s["description"] = doc
    return s
