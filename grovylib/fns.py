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

from . import schema, twig

FUEL_WHERE = 200_000      # a `where` / `sort_by` over a command's list: one run for the whole list
FUEL_WATCH = 100_000      # a watch's map/filter, per change
FUEL_RULE = 100_000       # a rule's function, per run
FUEL_CONDITION = 10_000   # a grant condition, per decision (it runs on every call it applies to)
CORE_MAX = 256 * 1024     # bytes of JSON in a core given as an argument (source is at most twig.MAX_SOURCE)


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


def run(core, input, env=None, fuel=FUEL_WATCH):   # noqa: A002
    """Apply a function core to one input: its JSON result ({"$err": ...} for a failure). Never raises."""
    return twig.run(core, input, env, fuel)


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


def map_all(core, items, fuel):
    """[f(x) for x in items] in one run with `fuel` for all of them; raises ValueError(why) on a fatal failure."""
    got = twig.run(_map_core(core), items, None, fuel)
    if not isinstance(got, list):
        raise ValueError(describe(got))
    return got


def apply_list(items, where=None, sort_by=None, label=None, fuel=FUEL_WHERE):
    """A command's list filtered by `where` (Fn<item, Bool>) and ordered by `sort_by` (Fn<item, Number|String>).
    A condition that isn't true or false for some item (an Err, an Unknown, a missing field) is an error for the
    whole call, never a guess: default it with `??`. Raises ValueError(message)."""
    label = label or (lambda x: "")
    if where is not None:
        got = map_all(where, items, fuel)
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
        keys = map_all(sort_by, items, fuel)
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
    s = {"fn": {}}
    if input is not None:
        s["fn"]["input"] = input
    if env is not None:
        s["fn"]["env"] = env
    if doc:
        s["description"] = doc
    return s
