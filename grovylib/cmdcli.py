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
import os
import sys

from . import cmdclient, tui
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
CORE_NOUNS = {"session", "page", "command", "stream", "promise", "rule", "notification", "widget", "machine"}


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


HANDLES = ("$stream", "$promise", "$watch")


def handle_id(text):
    """The id inside a handle given as JSON (`{"$promise": "ab12..."}`, as --json and the REPL show one), else the
    text as it is: wherever an id is taken, its handle is taken too."""
    t = text.strip() if isinstance(text, str) else text
    if isinstance(t, str) and t.startswith("{") and t.endswith("}"):
        try:
            v = json.loads(t)
        except ValueError:
            return text
        if isinstance(v, dict) and len(v) == 1 and next(iter(v)) in HANDLES and isinstance(next(iter(v.values())), str):
            return next(iter(v.values()))
    return text


def coerce(sch, raw, field, files=()):
    """A command-line word as the value its schema wants. `@FILE` is read for JSON-typed fields, and for text only
    where the command says so (`files`): a title of "@notes" must not quietly become the file notes."""
    sch = sch if isinstance(sch, dict) else {}
    if "fn" in sch:   # a twig function: source text, or its core as JSON (an array); @FILE reads either
        text, _ = _read_at(raw, allowed=True)
        if text.lstrip().startswith("["):   # core only as ["twig", ...]: `["a"]` and `[_.a, _.b]` are source
            try:
                v = json.loads(text)
                if isinstance(v, list) and v[:1] == ["twig"]:
                    return v
            except ValueError:
                pass
        return text
    t = sch.get("type")
    if "$ref" in sch:
        t = "string"
        if sch["$ref"] not in ("grovy:path", "grovy:entry"):
            raw = handle_id(raw)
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
    if t == "array" and _text_items(sch) and not text.lstrip().startswith("["):
        return [coerce(sch["items"], raw, field, files)]   # a list of paths or names: one word is a list of one
    try:
        return json.loads(text)
    except ValueError:
        if t is None:
            return text
        raise CommandError("invalid", f"--{field}: JSON ({t}), not {text[:60]!r}")


def _text_items(sch):
    """Whether a list's items are words (text, or a path or id): what a word on the command line can be."""
    it = sch.get("items") if isinstance(sch, dict) else None
    return isinstance(it, dict) and ("$ref" in it or it.get("type") == "string")


def parse_args(desc, words):
    """(args dict, options) from the words after `grovy NOUN VERB`. Options: json, timeout, wait (`--wait` or
    `--wait=SECONDS`: wait for the promise the result hands out; not for a command with an argument named wait).
    The last positional argument of a command defined with rest=True (exec.new's argv) takes every word from where it
    starts as one item each, options included: `grovy exec new ls -l --color` (the command's own options go before
    it). Any other last positional list takes the words left too, but options are still read wherever they are."""
    props = (desc.get("args") or {}).get("properties") or {}
    positional = list(desc.get("positional") or [])
    files = list(desc.get("files") or [])
    args, opts, i = {}, {"json": False, "timeout": 30.0, "wait": None}, 0

    def rest(f):   # the last positional of a command defined with rest=True (exec.new's argv): the rest of the line
        s = _prop(props, f)
        items = s.get("items")
        return desc.get("rest") is True and positional == [f] and s.get("type") == "array" and \
            isinstance(items, dict) and items.get("type") == "string"

    def rest_of(ws):   # (one word that is a JSON list of text is that list, as it always was)
        if len(ws) == 1 and ws[0].lstrip().startswith("["):
            try:
                v = json.loads(ws[0])
                if isinstance(v, list) and all(isinstance(x, str) for x in v):
                    return v
            except ValueError:
                pass
        return list(ws)

    tail = None   # a last positional list of paths/ids: takes the (non-option) words left
    while i < len(words):
        w = words[i]
        if w == "--json":
            opts["json"] = True
        elif w == "--timeout":
            i += 1
            if i >= len(words):
                raise CommandError("invalid", "--timeout: a number of seconds")
            opts["timeout"] = timeout_arg(words[i])
        elif (w == "--wait" or w.startswith("--wait=")) and "wait" not in props:
            opts["wait"] = cmdclient.wait_flag(desc, [w])[1]
        elif w == "--":
            for j, x in enumerate(words[i + 1:]):
                while positional and positional[0] in args:
                    positional.pop(0)
                if not positional:
                    raise CommandError("invalid", f"unexpected {x!r}")
                if rest(positional[0]):
                    args[positional.pop(0)] = rest_of(words[i + 1 + j:])
                    break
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
        elif tail is not None:   # the last positional is a list: it takes every word left (`archive new o.tgz a b`)
            args[tail].append(coerce(_prop(props, tail)["items"], w, tail, files))
        else:
            while positional and positional[0] in args:
                positional.pop(0)
            if not positional:
                raise CommandError("invalid", f"unexpected {w!r}", {"name": desc["name"]})
            if rest(positional[0]):
                args[positional.pop(0)] = rest_of(words[i:])
                break
            f = positional.pop(0)
            sub = _prop(props, f)
            if not positional and sub.get("type") == "array" and _text_items(sub) and not w.lstrip().startswith("["):
                tail = f
                args[f] = [coerce(sub["items"], w, f, files)]
            else:
                args[f] = coerce(sub, w, f, files)
        i += 1
    if desc.get("read"):   # a read command's folder not given is where you are (`files list`, as `ls`)
        for k in (desc.get("args") or {}).get("required") or []:
            if k not in args and _prop(props, k).get("$ref") == "grovy:path":
                args[k] = "."
    return args, opts


def timeout_arg(text):
    try:
        return check_timeout(float(text))
    except ValueError:
        raise CommandError("invalid", f"--timeout: a number of seconds, not {text!r}")


def _tty(stream):
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def render(desc, result, order=None):
    """Print a result for a person (grovylib/render.py, shared with the REPL and `grovy watch`): text as it is, a
    list of records as a table (cut to the terminal's width only on a terminal), a record as `key  value` lines,
    numbers by the result schema's format hints."""
    from . import render as r
    if isinstance(result, str) and not isinstance(result, r.Shown):
        return print(result)
    if isinstance(result, list) and not result:
        return print(tui.paint("(none)", "dim") if tui.color_on(sys.stdout) else "(none)")
    print("\n".join(r.lines(result, desc, order, None if _tty(sys.stdout) else 1 << 20)))


def with_now(v):
    """A twig argument that names `now` gets it bound (`let now = SECONDS; …`, this machine's clock as the call is
    made): the frontend provides the time, twig has no clock. Anything else is given back as it is."""
    from . import twig
    import time
    try:
        core = v if isinstance(v, list) else twig.parse(v)[0] if isinstance(v, str) else None
    except twig.TwigError:
        return v   # (the command says what is wrong with it)
    if not (isinstance(core, list) and len(core) == 3 and core[0] == "twig") or not twig._free_in(core[2], "now"):
        return v
    return ["twig", core[1], ["let", "now", ["lit", time.time()], core[2]]]


def _fn_args(desc, args):
    props = (desc.get("args") or {}).get("properties") or {}
    return {k: with_now(v) if "fn" in _prop(props, k) else v for k, v in args.items()}


def describe(name, machine=None):
    return call("command.get", name=name, timeout=5.0, machine=machine)


def run(name, words, desc=None, machine=None):
    """`grovy NOUN VERB ...` once we know NOUN.VERB is a command (`desc`: its description, if already fetched).
    `machine`: another machine's command (--machine pc)."""
    as_json = "--json" in words
    try:
        desc = desc or describe(name, machine)
        args, opts = parse_args(desc, words)   # --wait: the promise its result hands out (a job's)
        as_json, wait = opts["json"], opts["wait"]
        res = call(name, _fn_args(desc, args), timeout=opts["timeout"], machine=machine)
        if wait is not None and cmdclient.follows_output(res) and wait is True:
            # a program (exec.new): its output as it comes, Ctrl-C stops it, its exit status is ours
            rec = cmdclient.foreground(res, output_sink(sys.stdout), output_sink(sys.stderr), machine=machine,
                                       note=lambda t: print(tui.paint(t, "dim", stream=sys.stderr), file=sys.stderr))
            if as_json:
                print(json.dumps(rec, ensure_ascii=False))
            return cmdclient.exit_status(rec)
        if wait is not None:
            res = cmdclient.settle(cmdclient.promise_of(res) or _no_promise(name, res),
                                   timeout=None if wait is True else wait)
    except CommandError as e:
        return _fail(e, as_json)
    except KeyboardInterrupt:
        print("grovy: stopped following (it goes on)", file=sys.stderr)
        return 130
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        render(desc, res)
    return 0


def _no_promise(name, res):
    raise CommandError("invalid", f"{name} ran, but its result has no promise to wait for (data.result is what it "
                                  "answered)", {"result": res})


def output_sink(stream):
    """Where a program's output goes (`--wait`, the REPL's `!`): a pipe or a file gets its bytes as they are; a
    terminal gets its text with control characters shown as ?, never obeyed (escape sequences included: it is
    untrusted), newlines and tabs kept. UTF-8 split between two chunks is put back together."""
    import codecs
    import re
    buf = getattr(stream, "buffer", None)
    if buf is not None and not _tty(stream):
        def raw(b):
            buf.write(b)
            buf.flush()
        return raw
    dec = codecs.getincrementaldecoder("utf-8")("replace")
    bad = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f­؜᠎​-‏‪-‮⁠-⁩﻿]")

    def text(b):
        stream.write(bad.sub("?", dec.decode(b)))
        stream.flush()
    return text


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
        res = call(a.name, args, timeout=timeout_arg(a.timeout), machine=getattr(a, "machine", None) or None)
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
        if s.get("type") == "boolean":
            opt = f"--{k}"
        elif isinstance(s.get("enum"), list):   # the values themselves, as they are typed (never upper-cased)
            opt = f"--{k} " + "|".join(e if isinstance(e, str) else json.dumps(e) for e in s["enum"] if e is not None)
        else:
            opt = f"--{k} {type_label(s).upper()}"
        words.append(opt if k in req else f"[{opt}]")
    return " ".join(words)


def _label(s):
    """A field's type for a person: type_label without the null an optional field allows."""
    from .schema import type_label
    if isinstance(s, dict) and isinstance(s.get("type"), list) and "null" in s["type"] and len(s["type"]) > 1:
        s = dict(s, type=[t for t in s["type"] if t != "null"] if len(s["type"]) > 2 else
                 next(t for t in s["type"] if t != "null"))
    if isinstance(s, dict) and isinstance(s.get("enum"), list) and None in s["enum"]:
        s = dict(s, enum=[e for e in s["enum"] if e is not None])
    if isinstance(s, dict) and s.get("type") == "array" and isinstance(s.get("items"), dict):
        return "list of " + _label(s["items"])
    return type_label(s)


def _fields(s, prefix="", out=None):
    """(path, what, doc) lines for an object schema's fields, nested objects and lists of them included."""
    out = [] if out is None else out
    props = (s or {}).get("properties") or {}
    req = set((s or {}).get("required") or [])
    for k, sub in props.items():
        if not prefix and k == "type":
            continue
        sub = sub if isinstance(sub, dict) else {}
        bits = [_label(sub)]
        if k in req:
            bits.append("required")
        lo, hi = sub.get("minItems"), sub.get("maxItems")
        if hi is not None:
            bits.append(f"{lo or 0}-{hi} items")
        elif lo:
            bits.append(f"at least {lo}")
        if "default" in sub:
            bits.append(f"default {json.dumps(sub['default'])}")
        out.append((prefix + k, ", ".join(bits), sub.get("description", "")))
        inner = sub.get("items") if sub.get("type") == "array" else sub
        if isinstance(inner, dict) and inner.get("properties"):
            _fields(inner, prefix + k + ("[]." if inner is not sub else "."), out)
    return out


def _widgets_data(name=None):
    """widget.list / widget.get from grovyd, else read from the files here (the same ones, on this machine)."""
    try:
        return call("widget.get", name=name, timeout=5.0) if name else call("widget.list", timeout=5.0)
    except CommandError as e:
        if e.code != "unavailable":
            raise
    from . import widgets
    got = widgets.load()
    if name:
        w = got["widgets"].get(name)
        if w is None:
            raise CommandError("not_found", f"no widget type {name!r}: " + ", ".join(got["widgets"]))
        return w
    return [{"name": n, "doc": w["doc"]} for n, w in got["widgets"].items()] + [
        {"name": os.path.basename(e["file"]), "doc": "not loaded: " + e["error"], "error": e["error"]}
        for e in got["errors"]]


def widget_help(rest, as_json=False):
    """`grovy help widget` (the types) and `grovy help widget TYPE` (its fields, schema and an example)."""
    from . import helptopics
    try:
        if rest:
            w = _widgets_data(rest[0])
            if as_json:
                print(json.dumps(w, ensure_ascii=False))
                return 0
            print(f"{w['name']}: {w['doc']}")
            rows = _fields(w["schema"])
            if rows:
                print()
                width = min(24, max(len(r[0]) for r in rows))
                for path, what, doc in rows:
                    print(f"  {path:<{width}} {what}" + (f"  {doc}" if doc else ""))
            print()
            print("```widget\n" + json.dumps(w["example"], ensure_ascii=False) + "\n```")
            print()
            print(f"The JSON Schema: grovy help widget {w['name']} --json (or grovy widget get {w['name']}).")
            return 0
        got = _widgets_data()
    except CommandError as e:
        return _fail(e, as_json)
    if as_json:
        print(json.dumps(got, ensure_ascii=False))
        return 0
    print(helptopics.text("widget"))
    for w in got:
        print(f"  {w['name']:<10} {w['doc']}")
    print()
    print("grovy help widget TYPE: its fields and an example. Your own types: ~/.config/grovy/widgets/*.json.")
    return 0


def cmd_help(a):
    """`grovy help` (every command, by noun), `grovy help NOUN`, `grovy help NOUN.VERB` (or NOUN VERB), and the
    topics (grovylib/helptopics.py): `grovy help widget [TYPE]`, `grovy help live`, ..."""
    from . import helptopics
    from .schema import type_label
    what = list(a.what or [])
    as_json = getattr(a, "json", False)
    if what and what[0] == "widget" and not (len(what) > 1 and what[1] in ("list", "get")):
        return widget_help(what[1:], as_json)
    topic = helptopics.text(what[0]) if len(what) == 1 and not as_json else None
    if topic:
        print(topic)
    target = ".".join(a.what) if a.what else None
    machine = getattr(a, "machine", None) or None   # another machine's registry: never merged with this one's
    try:
        if target and "." in target:
            d = describe(target, machine)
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
        got = call("command.list", noun=target, timeout=5.0, machine=machine) if target else \
            call("command.list", timeout=5.0, machine=machine)
    except CommandError as e:
        if topic:
            return 0
        code = _fail(e, False)
        if not target:   # the topics don't need grovyd
            print(helptopics.footer(), file=sys.stderr)
        return code
    if getattr(a, "json", False):
        print(json.dumps(got, ensure_ascii=False))
        return 0
    if not got:
        if topic:
            return 0
        sub = _subcommand_help(target)
        if sub:   # `grovy help ls`: one of the older subcommands
            print(sub, end="")
            return 0
        print(f"no commands on {target!r}" if target else "no commands")
        return 3 if target else 0
    if topic:
        print("Commands:")
    nouns = {}
    for c in got:
        nouns.setdefault(c["name"].rsplit(".", 1)[0], []).append(c)
    for noun, cmds in nouns.items():
        print(noun)
        for c in cmds:
            print(f"  {c['name'].rsplit('.', 1)[1]:<10} {c['doc']}")
    print()
    print("grovy NOUN VERB [args] runs one (grovy session list); grovy help NOUN.VERB for its arguments; --json for data.")
    if not target:
        print(helptopics.footer())
    return 0


def _subcommand_help(name):
    """argparse's help for one of grovy's older subcommands (`grovy help ls` = `grovy ls --help`), else None."""
    import argparse
    from . import cli
    sub = next((a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)), None)
    p = sub.choices.get(name) if sub is not None and name else None
    return p.format_help() if p is not None else None


def lookup(words, machine=None):
    """If `words` start with NOUN VERB naming a command: (name, the rest, its description); else None. One quick
    socket round trip, asked only for words that aren't one of the older subcommands. Raises CommandError
    (unavailable) when grovyd can't be asked. `machine`: another machine's commands."""
    if len(words) < 2 or words[0].startswith("-") or words[1].startswith("-"):
        return None
    for n in (3, 2):   # github pr list before github pr
        if len(words) >= n and all(w.replace("-", "").replace("_", "").isalnum() for w in words[:n]):
            name = ".".join(words[:n])
            got = request({"name": "command.get", "args": {"name": name},
                           **({"machine": machine} if machine else {})}, timeout=5.0).get("result")
            if isinstance(got, dict):
                return name, words[n:], got
    return None


GLOBAL_FLAGS = ("--json", "--yes")          # grovy's own options, without a value
GLOBAL_VALUED = ("--timeout", "--machine")  # ... with one (the next word)


def split_rest(desc, words):
    """(head, rest): the words of a call (after NOUN VERB) before the verbatim rest of a command defined with
    rest=True (exec.new's argv: the program's own words, `--machine` and `--wait` included, never grovy's), and that
    rest; (words, []) for any other command. As parse_args reads them: grovy's own options and the command's are
    skipped (with their values), the positionals before the last one counted, and `--` ends the options."""
    words = list(words)
    if not isinstance(desc, dict) or desc.get("rest") is not True:
        return words, []
    props = (desc.get("args") or {}).get("properties") or {}
    need = max(0, len(desc.get("positional") or []) - 1)   # positionals before the rest
    i = 0
    while i < len(words):
        w = words[i]
        if w == "--":
            k = min(len(words), i + 1 + need)
            return words[:k], words[k:]
        if w in GLOBAL_FLAGS or w.startswith("--wait") or (w.startswith("--") and "=" in w):
            i += 1
        elif w in GLOBAL_VALUED:
            i += 2
        elif w.startswith("--") and len(w) > 2:
            field = w[2:].replace("-", "_")
            flag = _prop(props, field).get("type") == "boolean" or (
                field.startswith("no_") and _prop(props, field[3:]).get("type") == "boolean")
            i += 1 if flag and (i + 1 >= len(words) or words[i + 1] not in ("true", "false")) else 2
        elif need:
            need -= 1
            i += 1
        else:
            return words[:i], words[i:]
    return words, []


def _opt(words, name, conv, default=None):
    """Take `--name VALUE` (or --name=VALUE) out of `words`."""
    for i, w in enumerate(words):
        if w == "--" + name or w.startswith(f"--{name}="):
            if "=" in w:
                v, n = w.split("=", 1)[1], 1
            elif i + 1 < len(words):
                v, n = words[i + 1], 2
            else:
                raise CommandError("invalid", f"--{name} needs a value")
            del words[i:i + n]
            try:
                return conv(v)
            except ValueError:
                raise CommandError("invalid", f"--{name}: not {v!r}")
    return default


def _flag(words, name):
    if "--" + name in words:
        words.remove("--" + name)
        return True
    return False


def cmd_watch(words):
    """`grovy watch NOUN VERB [args]` (a read command, its arguments as `grovy NOUN VERB` takes them) or
    `grovy watch --handle ID` (a handle's id, or the handle as JSON): the value again at each change, the first at
    once, as `grovy NOUN VERB` prints it (a one-line value after the time; else a `── HH:MM:SS` line first);
    --json: one JSON line per change ({"version", "result" | "value" | "error"}). --min SECONDS between lines,
    --count N to stop after N, --timeout SECONDS to stop after that long. Composed on the server: --map TWIG,
    --filter TWIG (only output changes are sent), --every 5m (the time, every 5 minutes), --spec JSON (a watch spec:
    {"zip": [...]} and the rest, DESIGN.md)."""
    from .cmdclient import watch
    words = list(words)
    try:
        mi = _opt(words, "min", float, 0.0)
        count = _opt(words, "count", int)
        timeout = _opt(words, "timeout", float)
        handle = _opt(words, "handle", str)
        fn = lambda t: with_now(coerce({"fn": {}}, t, "map"))   # noqa: E731
        map_, filter_ = _opt(words, "map", fn), _opt(words, "filter", fn)
        spec = _opt(words, "spec", lambda t: json.loads(_read_at(t)[0]))
        every = _opt(words, "every", str)
        machine = _opt(words, "machine", str)
        as_json = _flag(words, "json")
        desc = None
        if every is not None:
            if spec is not None or handle is not None or words:
                raise CommandError("invalid", "--every watches the time alone (zip it with --spec)")
            spec = {"every": every}
        if spec is not None:
            if words or handle is not None:
                raise CommandError("invalid", "--spec says what to watch: no command or --handle beside it")
            it = watch(spec=spec, map=map_, filter=filter_, min_interval=mi, timeout=timeout)
        elif handle is not None:
            if words:
                raise CommandError("invalid", f"unexpected {words[0]!r} (--handle watches that handle alone)")
            it = watch(handle=handle_id(handle), min_interval=mi, timeout=timeout, map=map_, filter=filter_)
        else:
            got = lookup(words, machine)
            if got is None:
                raise CommandError("invalid", "watch what? grovy watch NOUN VERB [args] (a read command), or "
                                              "grovy watch --handle ID")
            name, rest, desc = got
            args, _ = parse_args(desc, rest)
            args = _fn_args(desc, args)
            if map_ is not None:
                desc = {"columns": None}   # the command's columns and formats are of what it returns, not the map's
            it = watch(name, args, min_interval=mi, timeout=timeout, map=map_, filter=filter_, machine=machine)
        order = _map_order(map_)
        n = 0
        for m in it:
            if as_json:
                print(json.dumps(m, ensure_ascii=False), flush=True)
            else:
                _show_change(m, desc, order)
            n += 1
            if count is not None and n >= count:
                it.close()
                break
    except CommandError as e:
        return _fail(e, "--json" in words)
    except KeyboardInterrupt:
        return 130
    return 0


def _map_order(map_):
    """The field order a watch's --map writes its records in (render.key_order), for showing them."""
    if map_ is None:
        return None
    from . import render, twig
    try:
        return render.key_order(map_ if isinstance(map_, list) else twig.parse(map_)[0])
    except Exception:
        return None


def _show_change(m, desc, order):
    import time
    from . import render
    stamp = time.strftime("%H:%M:%S")
    color = tui.color_on(sys.stdout)
    if "error" in m:
        code, msg = render.err_parts(m["error"])
        print(f"{stamp}  error {code}: {msg}", file=sys.stderr, flush=True)
        return
    v = m["result"] if "result" in m else m.get("value")
    ls = render.lines(v, desc, order, None if _tty(sys.stdout) else 1 << 20)
    if len(ls) == 1:
        print((tui.paint(stamp, "dim") if color else stamp) + "  " + ls[0], flush=True)
        return
    head = f"── {stamp}"
    print(tui.paint(head, "dim") if color else head)
    print("\n".join(ls), flush=True)


def cmd_stream(verb, words):
    """`grovy stream new [FILE] [--path FILE] [--name N] [--type T] [--ttl S] [--json]`: a stream from FILE's bytes
    or from stdin (`make | grovy stream new --name build.log`, open until the pipe ends; its id is printed at once),
    or --path: FILE served from disk as it is now. `grovy stream get ID [--from N] [--follow]`: its bytes, to stdout."""
    import os
    from . import cmdclient
    words = list(words)
    if verb == "get" and ("--json" in words or any(w == "--wait" or w.startswith("--wait=") for w in words)):
        return run("stream.get", words)   # the command itself: its result (data in base64), as JSON with --json
    as_json = _flag(words, "json")
    try:
        if verb == "get":
            start = _opt(words, "from", int, 0)
            most = _opt(words, "max", int)
            sid = _opt(words, "stream", str)
            follow = _flag(words, "follow")
            if sid is not None:
                words.insert(0, sid)
            if len(words) != 1 or words[0].startswith("-") or (most is not None and most < 0):
                raise CommandError("invalid", "usage: grovy stream get ID [--from N] [--max BYTES] [--follow] "
                                              "(its bytes); --json or --wait S: the stream.get command's result")
            out = sys.stdout.buffer
            for chunk in cmdclient.read(handle_id(words[0]), start, follow=follow):
                if most is not None:
                    chunk, most = chunk[:most], most - len(chunk[:most])
                out.write(chunk)
                out.flush()
                if most == 0:
                    break
            return 0
        path = _opt(words, "path", str)
        opts = {k: v for k, v in (("name", _opt(words, "name", str)), ("type", _opt(words, "type", str)),
                                  ("ttl", _opt(words, "ttl", float))) if v is not None}
        if path is not None or len(words) > 1 or (words and words[0].startswith("-")):
            if words:
                raise CommandError("invalid", "grovy stream new [FILE | --path FILE] [--name N] [--type T] [--ttl S]")
            res = call("stream.new", dict(opts, path=path))
        else:
            src = words[0] if words else None
            if src is None and sys.stdin.isatty():
                raise CommandError("invalid", "give a FILE, --path FILE, or pipe something in")
            try:
                f = open(src, "rb") if src else None
            except OSError as e:
                raise CommandError("invalid", f"{src}: {e.strerror or e}")
            if src and "name" not in opts:
                opts["name"] = os.path.basename(src)
            w = cmdclient.stream_open(opts.get("name"), type=opts.get("type"), ttl=opts.get("ttl"))
            res = {"id": w.id, "stream": w.stream, "writer": w.writer}
            print(json.dumps(res) if as_json else w.id, flush=True)   # at once: it can be read while it is written
            try:
                fd = f.fileno() if f else 0
                while True:
                    b = os.read(fd, STREAM_CHUNK)
                    if not b:
                        break
                    w.write(b)
            except KeyboardInterrupt:
                w.fail("interrupted")
                return 130
            except OSError as e:
                w.fail(f"reading the input failed: {e.strerror or e}")
                raise CommandError("failed", f"reading the input failed: {e.strerror or e}")
            finally:
                if f:
                    f.close()
            w.close()
            return 0
    except CommandError as e:
        return _fail(e, as_json)
    print(json.dumps(res, ensure_ascii=False) if as_json else res["id"])
    return 0


STREAM_CHUNK = 1 << 20


def _wordish(w):
    return w.replace("-", "").replace("_", "").isalnum()


def _no_such_verb(words, machine=None):
    """When words[0] is a noun with commands but what follows names none: that, with grovyd's did-you-mean, and the
    not_found exit code. None when words[0] isn't a noun (argparse's own error then)."""
    try:
        cmds = call("command.list", noun=words[0], timeout=5.0, machine=machine)
    except CommandError:
        return None
    if not cmds:
        return None
    n = 3 if len(words) > 2 and _wordish(words[2]) and any(
        c.get("name", "").startswith(f"{words[0]}.{words[1]}.") for c in cmds if isinstance(c, dict)) else 2
    name = ".".join(words[:n])
    try:
        describe(name, machine)
    except CommandError as e:
        return _fail(CommandError(e.code, f"{e.message} (grovy help {words[0]} lists them)"), "--json" in words)
    return None


def search_words(words):
    """`search WORDS... [--opts]` as `search find "WORDS..." [--opts]` (the words before the first option are the
    query), or None when it isn't that (`search` alone: its help; `search find ...`: as written). `search find`
    alone looks for the word find."""
    if words[:2] == ["search", "find"] and len(words) == 2:
        return ["search", "find", "find"]
    if len(words) < 2 or words[0] != "search" or words[1] == "find" or words[1].startswith("-"):
        return None
    n = next((i for i, w in enumerate(words) if i and w.startswith("--")), len(words))
    return ["search", "find", " ".join(words[1:n])] + list(words[n:])


def dispatch(words, legacy):
    """cli.main's hook: run `words` as a command if they name one and aren't an older subcommand (`legacy`: the
    argparse subcommands, and the older `page` operations). Returns an exit code, or None to let argparse go on."""
    if not words or words[0].startswith("-"):
        return None
    if words[0] == "watch" and "watch" not in legacy:
        return cmd_watch(words[1:])
    if words[0] == "stream" and len(words) > 1 and words[1] in ("new", "get") and "stream" not in legacy:
        return cmd_stream(words[1], words[2:])
    if words[0] in legacy and not (words[0] == "page" and len(words) > 1 and words[1] not in ("publish", "rm", "ls")
                                   and not words[1].startswith("-")):
        return None
    words = list(words)
    if words[0] == "search" and "search" not in legacy:   # `grovy search WORDS...`: search.find, the words one query
        words = search_words(words) or words
    try:
        orig = list(words)
        machine = _opt(words, "machine", str)   # another machine's command: grovy session list --machine pc
        try:
            got = lookup(words, machine)
        except CommandError:
            if machine is None:
                raise
            got = None   # (maybe no such machine: unless --machine was a program's own word, below)
        if machine is not None and (got is None or got[2].get("rest")):
            # unless it was the program's own (`exec new ssh --machine x`): a word of the verbatim rest
            here = got
            if here is None:
                try:
                    here = lookup(list(orig), None)
                except CommandError:
                    here = None
            if here and here[2].get("rest"):
                n = len(orig) - len(here[1]) if got is None else len(words) - len(got[1])
                head, _ = split_rest(here[2], orig[n:])
                if not any(w == "--machine" or w.startswith("--machine=") for w in head):
                    words, machine = orig, None
                    got = lookup(words, None)
            if got is None:
                got = lookup(words, machine)   # (its error, as before)
    except CommandError as e:   # grovyd can't be asked: for one of grovy's own nouns say so; for anything else
        # (an older subcommand's word, a typo, a plugin's noun) argparse's own usage error says more
        if words[0] in CORE_NOUNS and words[0] not in legacy and len(words) >= 2 and not words[1].startswith("-"):
            return _fail(e, "--json" in words)
        return None
    if got:
        return run(*got, machine=machine)
    if len(words) >= 2 and words[0] not in legacy and all(_wordish(w) for w in words[:2]):
        code = _no_such_verb(words, machine)   # `grovy files lst .`: say there's no files.lst, not "no 'files'"
        if code is not None:
            return code
    if len(words) == 1 or words[1].startswith("-"):   # `grovy session`: what can be done to one
        try:
            if call("command.list", noun=words[0], timeout=5.0, machine=machine):
                return cmd_help(type("A", (), {"what": [words[0]], "json": False, "machine": machine})())
        except CommandError:
            pass
    return None
