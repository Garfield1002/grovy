"""The widget registry: every ```widget type declared once as data (docs/commands.md, "Surfaces").

grovy's own types are in extensions/widgets.json, the user's in ~/.config/grovy/widgets/*.json (one declaration, or
{"widgets": [...]}; a user's type replaces grovy's of the same name). A declaration is

    {"name": "chart", "doc": "one line", "schema": {"type": "object", ...}, "example": {"type": "chart", ...}}

with the schema in grovy's subset (grovylib/schema.py) minus `$ref` and `fn` (the page checks it alone). Every
schema gets the frame's two fields: `type` (the name, required) and `tone`. The daemon serves them (`widget.list`,
`widget.get`), `grovyd.load_index()` hands the schemas to the page, which validates each block before its renderer
(extensions/widgets.js, or a user's grovy.widget) sees it, and the SessionStart hint names them
(claude.session_hint). A bad file is reported (widget.list, `grovy help widget`, the daemon's log), never fatal.

Cheap to import (the hook process reads the names): json, os, re and grovylib.schema.
"""
import json
import os
import re
import threading

from . import core, schema

BUILTIN = os.path.join(core.HERE, "extensions", "widgets.json")
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")   # as grovy.widget's (index.html)
DOC_MAX = 400
FILE_MAX = 256 * 1024
FILES_MAX = 100
TONE = {"enum": ["ok", "warn", "bad", None], "description": "the frame's colour: ok, warn or bad"}

_cache = {"key": None, "value": None}
_lock = threading.Lock()


def user_dir():
    return os.path.join(core.config_dir(), "widgets")


def user_files():
    """The user's widget files, sorted (at most FILES_MAX)."""
    d = user_dir()
    try:
        names = sorted(f for f in os.listdir(d) if f.endswith(".json") and not f.startswith("."))
    except OSError:
        return []
    return [os.path.join(d, f) for f in names[:FILES_MAX]]


def files():
    """Every file the registry is read from (for the page's hot reload)."""
    return [BUILTIN] + user_files()


def _no_refs(s, path):
    """Refuse $ref and fn anywhere: the page validates widgets by itself, with no domain types or twig."""
    if not isinstance(s, dict):
        return
    for k in ("$ref", "fn"):
        if k in s:
            raise ValueError(f"{path}: a widget's schema can't use {k}")
    for k, sub in (s.get("properties") or {}).items():
        _no_refs(sub, f"{path}.properties.{k}")
    for k in ("items", "additionalProperties"):
        _no_refs(s.get(k), f"{path}.{k}")
    for i, sub in enumerate(s.get("prefixItems") or []):
        _no_refs(sub, f"{path}.prefixItems[{i}]")
    for i, sub in enumerate(s.get("oneOf") or []):
        _no_refs(sub, f"{path}.oneOf[{i}]")


def check(decl, where="widget"):
    """A declaration, checked and with the frame's fields added (a new dict). Raises ValueError with what's wrong."""
    if not isinstance(decl, dict):
        raise ValueError(f"{where}: a widget is an object with name, doc, schema and example")
    extra = set(decl) - {"name", "doc", "schema", "example"}
    if extra:
        raise ValueError(f"{where}: unknown field {', '.join(sorted(extra))} (name, doc, schema, example)")
    name = decl.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(f"{where}: name {name!r}: lowercase letters, digits and -, starting with a letter (max 31)")
    where = f"{where} {name}"
    doc = decl.get("doc")
    if not isinstance(doc, str) or not doc.strip() or "\n" in doc or len(doc) > DOC_MAX:
        raise ValueError(f"{where}: doc is one line of text (at most {DOC_MAX} characters)")
    s = decl.get("schema")
    if not isinstance(s, dict) or s.get("type") != "object":
        raise ValueError(f"{where}: schema is an object schema, {{\"type\": \"object\", \"properties\": {{...}}}}")
    s = json.loads(json.dumps(s))   # a copy we can add to
    props = s.setdefault("properties", {})
    if not isinstance(props, dict):
        raise ValueError(f"{where}: schema.properties: an object of name: schema")
    if "type" in props and props["type"] != {"const": name}:
        raise ValueError(f"{where}: schema.properties.type is the frame's (always the widget's name): leave it out")
    props["type"] = {"const": name}
    props.setdefault("tone", dict(TONE))
    req = s.get("required", [])
    if not isinstance(req, list):
        raise ValueError(f"{where}: schema.required: a list of names")
    s["required"] = ["type"] + [r for r in req if r != "type"]
    _no_refs(s, f"{where}: schema")
    schema.check_schema(s, f"{where}: schema")
    ex = decl.get("example")
    if not isinstance(ex, dict):
        raise ValueError(f"{where}: example: one widget of this type, as Claude would write it")
    ex = dict(ex)
    ex.setdefault("type", name)
    try:
        schema.validate(s, ex)
    except schema.SchemaError as e:
        raise ValueError(f"{where}: the example doesn't match the schema: {e}")
    return {"name": name, "doc": doc.strip(), "schema": s, "example": ex}


JSON_DEPTH_MAX = 40   # nesting levels a widget file may have (a schema of a list of objects is ~10)


def read_regular(path, cap):
    """A small file's bytes, safely: never blocks (a FIFO named *.json would hang every hook and page load), only a
    regular file, at most `cap` bytes (ValueError beyond). Raises OSError or ValueError."""
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        raw = f.read(cap + 1)
    if len(raw) > cap:
        raise ValueError(f"over {cap // 1024} KB")
    return raw


def json_depth(text):
    """How deeply `text` (JSON) nests, counted without parsing: json.loads recurses once per level, so a file of
    100k brackets would raise RecursionError there (and every later walk over it)."""
    depth = top = 0
    in_str = esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
            top = max(top, depth)
        elif ch in "]}":
            depth -= 1
    return top


def _read(path):
    """The declarations in one file (a list). Raises ValueError (or OSError)."""
    raw = read_regular(path, FILE_MAX)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"not UTF-8: {e}")
    if json_depth(text) > JSON_DEPTH_MAX:
        raise ValueError(f"nested more than {JSON_DEPTH_MAX} levels deep")
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"not JSON: {e}")
    if isinstance(data, dict) and set(data) == {"widgets"}:
        data = data["widgets"]
        if not isinstance(data, list):
            raise ValueError("widgets: a list of declarations")
        return data
    return [data]


def _stamp():
    out = []
    for p in files():
        try:
            st = os.stat(p)
            out.append((p, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append((p, None))
    return tuple(out)


def load():
    """{"widgets": {name: declaration (with "from": "grovy" | the user's file)}, "errors": [{"file", "error"}]}:
    grovy's types, then the user's (which replace grovy's of the same name). Cached until a file changes."""
    key = _stamp()
    with _lock:
        if _cache["key"] == key:
            return _cache["value"]
    widgets, errors = {}, []
    for path in files():
        mine = path != BUILTIN
        try:
            decls = _read(path)
        except Exception as e:   # anything at all: one bad file never costs the others (or the daemon its start)
            errors.append({"file": path, "error": str(getattr(e, "strerror", None) or e) or type(e).__name__})
            continue
        seen = set()
        for i, d in enumerate(decls):
            try:
                w = check(d, os.path.basename(path) + (f"[{i}]" if len(decls) > 1 else ""))
            except Exception as e:   # ValueError mostly; anything else is reported the same way
                errors.append({"file": path, "error": str(e) or type(e).__name__})
                continue
            if w["name"] in seen:
                errors.append({"file": path, "error": f"{w['name']}: declared twice in this file"})
                continue
            seen.add(w["name"])
            if mine and w["name"] in widgets and widgets[w["name"]]["from"] != "grovy":
                errors.append({"file": path, "error": f"{w['name']}: already declared in {widgets[w['name']]['from']}"})
                continue
            w["from"] = path if mine else "grovy"
            widgets[w["name"]] = w
    value = {"widgets": widgets, "errors": errors}
    with _lock:
        _cache.update(key=key, value=value)
    return value


def names():
    """The widget types, grovy's first (in their file's order), then the user's."""
    return list(load()["widgets"])


def schemas():
    """{name: schema}: what the page validates widget blocks against."""
    return {n: w["schema"] for n, w in load()["widgets"].items()}


def page_meta():
    """What load_index() gives the page: the schemas, and which types the user's files declare (those check any
    renderer of the type; grovy's check only grovy's own renderer, not one custom.js put in its place)."""
    got = load()["widgets"]
    return {"schemas": {n: w["schema"] for n, w in got.items()},
            "user": [n for n, w in got.items() if w["from"] != "grovy"]}


# ---------------------------------------------------------------- commands
def widget_list(call):
    got = load()
    out = [{"name": n, "from": "grovy" if w["from"] == "grovy" else "user", "doc": w["doc"]}
           for n, w in got["widgets"].items()]
    out += [{"name": os.path.basename(e["file"]), "from": "user", "doc": "not loaded: " + e["error"],
             "error": e["error"], "file": e["file"]} for e in got["errors"]]
    return out


def widget_get(call):
    from .registry import CmdError
    w = load()["widgets"].get(call.args["name"])
    if w is None:
        raise CmdError("not_found", f"no widget type {call.args['name']!r}: " + ", ".join(names()))
    return dict(w, **{"from": "grovy" if w["from"] == "grovy" else "user"})


def define(reg):
    reg.define("widget.list", widget_list, read=True, caller_independent=True, depends=["widget"],
               columns=["name", "from", "doc"],
               doc="The ```widget types the phone draws (grovy's and yours, ~/.config/grovy/widgets/*.json), and "
                   "any widget file that couldn't be loaded, with why.")
    reg.define("widget.get", widget_get, {"type": "object", "required": ["name"], "properties": {
                   "name": {"type": "string", "maxLength": 31, "description": "the widget type"}}},
               read=True, caller_independent=True, depends=["widget"],
               doc="One widget type: its one-line doc, the JSON Schema a ```widget block of it must match, and an "
                   "example.")
