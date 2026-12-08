"""The CLI side of commands: `grovy NOUN VERB [args]`, `grovy call NAME [JSON]`, `grovy help [NAME | NOUN]`.

Arguments come from the command's schema (asked from grovyd, `command.get`): its positional arguments in order,
then `--field VALUE` (or `--field=VALUE`) for any argument. A value is read as the field's type: a number for
integer/number, true/false for a boolean (`--flag` alone is true, `--no-flag` false), JSON for lists and objects,
text otherwise. `--field @FILE` reads the value from FILE (`@-`: stdin); `@@...` is a literal leading @.

The result is formatted here, never by the command (docs/commands.md, "Results"): a list of objects as a table
(the command's `columns`), text and numbers as they are, anything else as indented JSON. `--json` prints the raw
result on one line, and an error as `{"error": {...}}` on stdout too, so scripts and agents never parse a table.
Exit codes: 0, or the error's (invalid 2, not_found 3, denied 4, conflict 5, unavailable 6, failed 1).
"""
import json
import sys

from . import tui
from .cmdclient import CommandError, call, check_timeout, request


def _fail(e, as_json):
    if as_json:
        print(json.dumps({"error": {"code": e.code, "message": e.message,
                                    **({"data": e.data} if e.data is not None else {})}}))
    else:
        print(f"grovy: {e.message}", file=sys.stderr)
        if e.code == "invalid" and isinstance(e.data, dict) and e.data.get("name"):
            print(f"  (grovy help {e.data['name']})", file=sys.stderr)
    return e.exit_code


BOOL_WORDS = {"true": True, "yes": True, "1": True, "on": True, "false": False, "no": False, "0": False, "off": False}
# Nouns grovy itself defines: with grovyd down, `grovy session list` says so; any other unknown word gets argparse's
# own "invalid choice" (a typo like `grovy kil t1` must not read as "grovyd is down").
CORE_NOUNS = {"session", "page", "command"}


def _prop(props, k):
    s = props.get(k, {})
    return s if isinstance(s, dict) else {}   # a property schema of `true` is "anything"


def _read_at(v, allowed=True):
    if v.startswith("@@"):
        return v[1:], False
    if v.startswith("@") and allowed:
        path = v[1:]
        try:
            if path == "-":
                return sys.stdin.read(), True
            with open(path, encoding="utf-8", errors="surrogateescape") as f:
                return f.read(), True
        except OSError as e:
            raise CommandError("invalid", f"{path}: {e.strerror or e}")
    return v, False


def coerce(sch, raw, field, files=()):
    """A command-line word as the value its schema wants. `@FILE` is read for JSON-typed fields, and for text only
    where the command says so (`files`): a title of "@notes" must not quietly become the file notes."""
    sch = sch if isinstance(sch, dict) else {}
    t = sch.get("type")
    if "$ref" in sch:
        t = "string"
    if isinstance(t, list):   # nullable text is text
        t = "string" if "string" in t else None
    text_like = t == "string" or (t is None and "enum" in sch and all(isinstance(e, str) for e in sch["enum"]))
    text, from_file = _read_at(raw, allowed=field in files or not text_like)
    if text_like:
        return text
    if t == "boolean":
        low = text.strip().lower()
        if low in BOOL_WORDS:
            return BOOL_WORDS[low]
        raise CommandError("invalid", f"--{field}: true or false, not {text!r}")
    if t in ("integer", "number") and not from_file:
        try:
            return int(text) if t == "integer" else float(text)
        except ValueError:
            raise CommandError("invalid", f"--{field}: a number, not {text!r}")
    try:
        return json.loads(text)
    except ValueError:
        if t is None:
            return text
        raise CommandError("invalid", f"--{field}: JSON ({t}), not {text[:60]!r}")


def parse_args(desc, words):
    """(args dict, options) from the words after `grovy NOUN VERB`. Options: json, timeout."""
    props = (desc.get("args") or {}).get("properties") or {}
    positional = list(desc.get("positional") or [])
    files = list(desc.get("files") or [])
    args, opts, i = {}, {"json": False, "timeout": 30.0}, 0
    while i < len(words):
        w = words[i]
        if w == "--json":
            opts["json"] = True
        elif w == "--timeout":
            i += 1
            if i >= len(words):
                raise CommandError("invalid", "--timeout: a number of seconds")
            opts["timeout"] = timeout_arg(words[i])
        elif w == "--":
            for x in words[i + 1:]:
                if not positional:
                    raise CommandError("invalid", f"unexpected {x!r}")
                f = positional.pop(0)
                args[f] = coerce(_prop(props, f), x, f, files)
            break
        elif w.startswith("--") and len(w) > 2:
            key, eq, val = w[2:].partition("=")
            field = key.replace("-", "_")
            if field not in props and field.startswith("no_") and _prop(props, field[3:]).get("type") == "boolean" and not eq:
                args[field[3:]] = False
            elif field not in props:
                raise CommandError("invalid", f"unknown option --{key}" + (": " + ", ".join("--" + k for k in props)
                                                                           if props else "") , {"name": desc["name"]})
            elif not eq and _prop(props, field).get("type") == "boolean" and \
                    (i + 1 >= len(words) or words[i + 1] not in ("true", "false")):
                args[field] = True   # `--force t1`, `--on 1`: the flag, then a positional (only true/false is its value)
            else:
                if not eq:
                    i += 1
                    if i >= len(words):
                        raise CommandError("invalid", f"--{key} needs a value")
                    val = words[i]
                args[field] = coerce(_prop(props, field), val, field, files)
                if field in positional:
                    positional.remove(field)
        else:
            while positional and positional[0] in args:
                positional.pop(0)
            if not positional:
                raise CommandError("invalid", f"unexpected {w!r}", {"name": desc["name"]})
            f = positional.pop(0)
            args[f] = coerce(_prop(props, f), w, f, files)
        i += 1
    return args, opts


def timeout_arg(text):
    try:
        return check_timeout(float(text))
    except ValueError:
        raise CommandError("invalid", f"--timeout: a number of seconds, not {text!r}")


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return str(v)


def render(desc, result):
    """Print a result for a person."""
    if isinstance(result, str):
        return print(result)
    if isinstance(result, (int, float, bool)) or result is None:
        return print(json.dumps(result))
    if isinstance(result, list) and result and all(isinstance(r, dict) for r in result):
        cols = list((desc or {}).get("columns") or [])
        if not cols:
            for r in result:
                cols += [k for k in r if k not in cols and not isinstance(r[k], (dict, list))]
            cols = cols[:6]
        rows = [[_cell(r.get(c)) for c in cols] for r in result]
        lines, _ = tui.table(rows, header=[c.upper() for c in cols], cut_start=())
        return print("\n".join(lines))
    if isinstance(result, list) and not result:
        return print(tui.paint("(none)", "dim") if tui.color_on(sys.stdout) else "(none)")
    print(json.dumps(result, indent=2, ensure_ascii=False))


def describe(name):
    return call("command.get", name=name, timeout=5.0)


def run(name, words, desc=None):
    """`grovy NOUN VERB ...` once we know NOUN.VERB is a command (`desc`: its description, if already fetched)."""
    as_json = "--json" in words
    try:
        desc = desc or describe(name)
        args, opts = parse_args(desc, words)
        res = call(name, args, timeout=opts["timeout"])
    except CommandError as e:
        return _fail(e, as_json)
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        render(desc, res)
    return 0


def cmd_call(a):
    """`grovy call NAME [JSON]`: the raw form, for scripts. Prints the result as JSON."""
    as_json = True
    try:
        args = {}
        if a.args is not None:
            text, _ = _read_at(a.args)
            args = json.loads(text)
            if not isinstance(args, dict):
                raise CommandError("invalid", "the arguments are one JSON object, e.g. '{\"session\": \"t1\"}'")
        res = call(a.name, args, timeout=timeout_arg(a.timeout))
    except ValueError as e:
        return _fail(CommandError("invalid", f"arguments: not JSON ({e})"), as_json)
    except CommandError as e:
        return _fail(e, as_json)
    print(json.dumps(res, ensure_ascii=False, indent=None if a.compact else 2))
    return 0


def _usage(d):
    props = (d.get("args") or {}).get("properties") or {}
    req = set((d.get("args") or {}).get("required") or [])
    from .schema import type_label
    words = ["grovy", *d["name"].split(".")]
    for p in d.get("positional") or []:
        words.append(p.upper() if p in req else f"[{p.upper()}]")
    for k, s in props.items():
        if k in (d.get("positional") or []):
            continue
        s = s if isinstance(s, dict) else {}
        opt = f"--{k} {type_label(s).upper()}" if s.get("type") != "boolean" else f"--{k}"
        words.append(opt if k in req else f"[{opt}]")
    return " ".join(words)


def cmd_help(a):
    """`grovy help` (every command, by noun), `grovy help NOUN`, `grovy help NOUN.VERB` (or NOUN VERB)."""
    from .schema import type_label
    target = ".".join(a.what) if a.what else None
    try:
        if target and "." in target:
            d = describe(target)
            if getattr(a, "json", False):
                print(json.dumps(d, ensure_ascii=False))
                return 0
            print(_usage(d))
            print()
            print("  " + d.get("doc", ""))
            props = (d.get("args") or {}).get("properties") or {}
            req = set((d.get("args") or {}).get("required") or [])
            if props:
                print()
                for k, s in props.items():
                    bits = [type_label(s)]
                    if k in req:
                        bits.append("required")
                    if isinstance(s, dict) and "default" in s:
                        bits.append(f"default {json.dumps(s['default'])}")
                    doc = s.get("description", "") if isinstance(s, dict) else ""
                    print(f"  {k:<12} {', '.join(bits)}" + (f"  {doc}" if doc else ""))
            flags = [w for w, on in (("read-only", d.get("read")), ("destructive", d.get("destructive")),
                                     ("yours alone (phone only)", d.get("user_only"))) if on]
            if flags:
                print()
                print("  " + ", ".join(flags))
            print()
            print("  --json prints the result as JSON; grovy call " + d["name"] + " '{...}' takes the arguments as JSON.")
            return 0
        got = call("command.list", noun=target, timeout=5.0) if target else call("command.list", timeout=5.0)
    except CommandError as e:
        return _fail(e, False)
    if getattr(a, "json", False):
        print(json.dumps(got, ensure_ascii=False))
        return 0
    if not got:
        print(f"no commands on {target!r}" if target else "no commands")
        return 3 if target else 0
    nouns = {}
    for c in got:
        nouns.setdefault(c["name"].rsplit(".", 1)[0], []).append(c)
    for noun, cmds in nouns.items():
        print(noun)
        for c in cmds:
            print(f"  {c['name'].rsplit('.', 1)[1]:<10} {c['doc']}")
    print()
    print("grovy NOUN VERB [args] runs one (grovy session list); grovy help NOUN.VERB for its arguments; --json for data.")
    return 0


def lookup(words):
    """If `words` start with NOUN VERB naming a command: (name, the rest, its description); else None. One quick
    socket round trip, asked only for words that aren't one of the older subcommands. Raises CommandError
    (unavailable) when grovyd can't be asked."""
    if len(words) < 2 or words[0].startswith("-") or words[1].startswith("-"):
        return None
    for n in (3, 2):   # github pr list before github pr
        if len(words) >= n and all(w.replace("-", "").replace("_", "").isalnum() for w in words[:n]):
            name = ".".join(words[:n])
            got = request({"name": "command.get", "args": {"name": name}}, timeout=5.0).get("result")
            if isinstance(got, dict):
                return name, words[n:], got
    return None


def dispatch(words, legacy):
    """cli.main's hook: run `words` as a command if they name one and aren't an older subcommand (`legacy`: the
    argparse subcommands, and the older `page` operations). Returns an exit code, or None to let argparse go on."""
    if not words or words[0].startswith("-"):
        return None
    if words[0] in legacy and not (words[0] == "page" and len(words) > 1 and words[1] not in ("publish", "rm", "ls")
                                   and not words[1].startswith("-")):
        return None
    try:
        got = lookup(words)
    except CommandError as e:   # grovyd can't be asked: for one of grovy's own nouns say so; for anything else
        # (an older subcommand's word, a typo, a plugin's noun) argparse's own usage error says more
        if words[0] in CORE_NOUNS and words[0] not in legacy and len(words) >= 2 and not words[1].startswith("-"):
            return _fail(e, "--json" in words)
        return None
    if got:
        return run(*got)
    if len(words) == 1 or words[1].startswith("-"):   # `grovy session`: what can be done to one
        try:
            if call("command.list", noun=words[0], timeout=5.0):
                return cmd_help(type("A", (), {"what": [words[0]], "json": False})())
        except CommandError:
            pass
    return None
