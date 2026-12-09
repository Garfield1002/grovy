"""The JSON Schema subset command arguments and results are described in (docs/commands.md, "Arguments").

One small validator, standard library only. The subset is part of the stable API: schemas only ever gain keywords,
never lose them, so `check_schema` refuses anything outside it when a command is defined (a typo in a schema is a
bug at start-up, not a silently ignored constraint).

    type             "string" | "integer" | "number" | "boolean" | "array" | "object" | "null", or a list of them
    enum, const      allowed values (compared as JSON: 1 is not true)
    properties, required, additionalProperties (true | false | a schema: a map)   for objects; additional
                     properties are refused unless allowed (an argument's typo must not pass silently)
    items, prefixItems (tuples), minItems, maxItems                               for arrays
    minLength, maxLength                                                          for strings
    minimum, maximum                                                              for numbers
    default          filled in for a missing property
    description, title, examples                                                  documentation only
    format           how a frontend shows a number (display only, never validated against): "bytes" (4.0K),
                     "time" (seconds since the epoch, as local time), "duration" (seconds, as 1h02m), "text" (a string
                     shown as a block of lines, after a record's other fields); grovylib/render.py
    oneOf            the one union form: a TAGGED union, each branch an object whose `tag` property is a const
    $ref             only to a named domain type, "grovy:session" or "PLUGIN:NAME" (see registry.DomainType), alone
                     (with documentation and a default at most): the domain type has its own schema
    fn               a function: {"fn": {"input": SCHEMA, "env": SCHEMA}} (both optional), alone like $ref but for a
                     `type` of string and/or array (what a form or the CLI should offer: source text). The value is
                     twig source (a string) or core (an array), compiled and checked against `input` at the boundary
                     (grovylib/fns.py); the command gets the core

A const, default or enum value that could never validate against its own schema is refused too.

No `pattern` (a plugin's regex is a ReDoS risk), no untagged unions, no `$ref` chains.
"""
import json

KEYWORDS = {"type", "enum", "const", "properties", "required", "additionalProperties", "items", "prefixItems",
            "minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum", "default", "description",
            "title", "examples", "oneOf", "$ref", "fn", "format"}
FORMATS = {"bytes", "time", "duration", "text"}   # `format`: display hints, only ever added to
TYPES = {"string", "integer", "number", "boolean", "array", "object", "null"}
TAG = "tag"
MAX_DEPTH = 32   # values nested deeper than this are refused (a stack, not a recursion bomb)


class SchemaError(ValueError):
    """A value doesn't match its schema. `path` is where ("args.session", "items[2]"); `schema` the part it
    failed, so the error can teach the caller what was expected."""

    def __init__(self, path, message, schema=None):
        super().__init__(f"{path}: {message}" if path else message)
        self.path, self.message, self.schema = path, message, schema


def _json_type(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def _norm(v):
    """A value for JSON equality: true is not 1, 1 is 1.0, at every depth."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return (type(v).__name__, v)
    if isinstance(v, (int, float)):
        return ("num", v)
    if isinstance(v, list):
        return ("list", tuple(_norm(x) for x in v))
    if isinstance(v, dict):
        return ("obj", tuple(sorted((k, _norm(x)) for k, x in v.items())))
    return ("other", repr(v))


def _same(a, b):
    return _norm(a) == _norm(b)


def check_schema(s, path="schema", refs=None):
    """Refuse a schema outside the subset (raises ValueError). `refs` (a set) collects the $ref names it uses."""
    if s is True or s == {}:
        return
    if not isinstance(s, dict):
        raise ValueError(f"{path}: a schema is an object")
    extra = set(s) - KEYWORDS
    if extra:
        raise ValueError(f"{path}: not in grovy's schema subset: {', '.join(sorted(extra))}")
    t = s.get("type")
    for one in (t if isinstance(t, list) else [t] if t is not None else []):
        if not isinstance(one, str) or one not in TYPES:
            raise ValueError(f"{path}.type: unknown type {one!r}")
    if "$ref" in s:
        if not isinstance(s["$ref"], str) or ":" not in s["$ref"]:
            raise ValueError(f"{path}.$ref: only a domain type such as 'grovy:session'")
        mixed = set(s) - {"$ref", "description", "title", "examples", "default"}
        if mixed:   # validate() checks only the domain type: anything beside it would be silently ignored
            raise ValueError(f"{path}: $ref stands alone (the domain type has its own schema), not with "
                             + ", ".join(sorted(mixed)))
        if refs is not None:
            refs.add(s["$ref"])
    if "fn" in s:
        f = s["fn"]
        if not isinstance(f, dict) or set(f) - {"input", "env"}:
            raise ValueError(f"{path}.fn: an object with input and env schemas (both optional)")
        mixed = set(s) - {"fn", "description", "title", "examples", "type"}
        t = s.get("type")
        if t is not None and not set(t if isinstance(t, list) else [t]) <= {"string", "array"}:
            mixed.add("type (a function's is string or array)")
        if mixed:
            raise ValueError(f"{path}: fn stands alone (a function is source text or core), not with "
                             + ", ".join(sorted(mixed)))
        for k in ("input", "env"):
            if k in f:
                check_schema(f[k], f"{path}.fn.{k}", refs)
    if "format" in s and s["format"] not in FORMATS:
        raise ValueError(f"{path}.format: one of {', '.join(sorted(FORMATS))}, not {s['format']!r}")
    if "enum" in s and (not isinstance(s["enum"], list) or not s["enum"]):
        raise ValueError(f"{path}.enum: a non-empty list")
    for k in ("minItems", "maxItems", "minLength", "maxLength"):
        if k in s and (not isinstance(s[k], int) or isinstance(s[k], bool) or s[k] < 0):
            raise ValueError(f"{path}.{k}: a non-negative integer")
    for k in ("minimum", "maximum"):
        if k in s and (not isinstance(s[k], (int, float)) or isinstance(s[k], bool)):
            raise ValueError(f"{path}.{k}: a number")
    if "required" in s and (not isinstance(s["required"], list) or not all(isinstance(x, str) for x in s["required"])):
        raise ValueError(f"{path}.required: a list of names")
    if "properties" in s and not isinstance(s["properties"], dict):
        raise ValueError(f"{path}.properties: an object of name: schema")
    for k, sub in (s.get("properties") or {}).items():
        check_schema(sub, f"{path}.properties.{k}", refs)
    ap = s.get("additionalProperties")
    if ap is not None and not isinstance(ap, bool):
        check_schema(ap, f"{path}.additionalProperties", refs)
    if "items" in s:
        check_schema(s["items"], f"{path}.items", refs)
    for i, sub in enumerate(s.get("prefixItems") or []):
        check_schema(sub, f"{path}.prefixItems[{i}]", refs)
    if "oneOf" in s:
        if not isinstance(s["oneOf"], list) or not s["oneOf"]:
            raise ValueError(f"{path}.oneOf: a non-empty list")
        seen = set()
        for i, b in enumerate(s["oneOf"]):
            check_schema(b, f"{path}.oneOf[{i}]", refs)
            tag = ((b.get("properties") or {}).get(TAG) or {}).get("const") if isinstance(b, dict) else None
            if not isinstance(tag, str) or TAG not in (b.get("required") or []):
                raise ValueError(f"{path}.oneOf[{i}]: every branch needs a required '{TAG}' property with a const "
                                 "string (grovy only has tagged unions)")
            if tag in seen:
                raise ValueError(f"{path}.oneOf[{i}]: tag {tag!r} used twice")
            seen.add(tag)
    for k in ("const", "default"):   # a value that could never validate is a bug in the schema
        if k in s:
            try:
                validate(s if k == "default" else {x: y for x, y in s.items() if x not in ("const", "default")},
                         s[k], f"{path}.{k}", resolve=None)
            except SchemaError as e:
                raise ValueError(f"{path}.{k}: {e}")
    for k in s.get("enum") or ():
        try:
            validate({x: y for x, y in s.items() if x not in ("enum", "default", "const")}, k, f"{path}.enum")
        except SchemaError as e:
            raise ValueError(f"{path}.enum: {e}")


def validate(s, v, path="", resolve=None, _depth=0):
    """Check `v` against schema `s` and return it with defaults filled in (a copy where anything was added).
    `resolve(ref, value, path)` handles domain types; it returns the (canonical) value or raises SchemaError.
    Without it, a $ref only checks that the value is a string."""
    if _depth > MAX_DEPTH:
        raise SchemaError(path, "nested too deeply")
    if s is True or s == {}:
        return v
    if "fn" in s:   # a function: compiled and checked here, at the boundary (grovylib/fns.py)
        from . import fns
        return fns.compile_fn(v, s["fn"].get("input"), s["fn"].get("env"), path or "fn")
    if "$ref" in s:
        if resolve is None:
            if not isinstance(v, str):
                raise SchemaError(path, f"expected a {s['$ref']} (a string), got {_json_type(v)}", s)
            return v
        return resolve(s["$ref"], v, path)
    t = s.get("type")
    if t is not None:
        want = t if isinstance(t, list) else [t]
        got = _json_type(v)
        if got == "number" and "integer" in want and "number" not in want and v.is_integer():
            v, got = int(v), "integer"   # 1.0 is an integer (as in JSON Schema, and in JS, which can't tell them apart)
        if not (got in want or (got == "integer" and "number" in want)):
            raise SchemaError(path, f"expected {' or '.join(want)}, got {got}", s)
    if "const" in s and not _same(v, s["const"]):
        raise SchemaError(path, f"must be {json.dumps(s['const'])}", s)
    if "enum" in s and not any(_same(v, e) for e in s["enum"]):
        raise SchemaError(path, "must be one of " + ", ".join(json.dumps(e) for e in s["enum"]), s)
    if isinstance(v, str):
        if len(v) < s.get("minLength", 0):
            raise SchemaError(path, f"at least {s['minLength']} characters", s)
        if "maxLength" in s and len(v) > s["maxLength"]:
            raise SchemaError(path, f"at most {s['maxLength']} characters", s)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if "minimum" in s and v < s["minimum"]:
            raise SchemaError(path, f"at least {s['minimum']}", s)
        if "maximum" in s and v > s["maximum"]:
            raise SchemaError(path, f"at most {s['maximum']}", s)
    if "oneOf" in s:
        if not isinstance(v, dict) or not isinstance(v.get(TAG), str):
            raise SchemaError(path, f"expected an object with a '{TAG}'", s)
        for b in s["oneOf"]:
            if b["properties"][TAG]["const"] == v[TAG]:
                return validate(b, v, path, resolve, _depth + 1)
        tags = [b["properties"][TAG]["const"] for b in s["oneOf"]]
        raise SchemaError(path, f"unknown {TAG} {v[TAG]!r}: one of " + ", ".join(tags), s)
    if isinstance(v, list):
        if len(v) < s.get("minItems", 0):
            raise SchemaError(path, f"at least {s['minItems']} items", s)
        if "maxItems" in s and len(v) > s["maxItems"]:
            raise SchemaError(path, f"at most {s['maxItems']} items", s)
        pre = s.get("prefixItems") or []
        out = []
        for i, x in enumerate(v):
            sub = pre[i] if i < len(pre) else s.get("items", True if not pre else False)
            if sub is False:
                raise SchemaError(f"{path}[{i}]", f"a tuple of {len(pre)}", s)
            out.append(validate(sub, x, f"{path}[{i}]", resolve, _depth + 1))
        if len(v) < len(pre):
            raise SchemaError(path, f"a tuple of {len(pre)}", s)
        return out
    if isinstance(v, dict):
        props = s.get("properties") or {}
        ap = s.get("additionalProperties", not props)   # a bare {"type": "object"} is any object
        out = {}
        for k, x in v.items():
            sub = props.get(k)
            if sub is None:
                if ap is False:
                    near = _near(k, props)
                    raise SchemaError(_join(path, k), "unknown field" + (f" (did you mean {near!r}?)" if near else "")
                                      + (": expected " + ", ".join(sorted(props)) if props else ""), s)
                sub = True if ap is True else ap
            out[k] = validate(sub, x, _join(path, k), resolve, _depth + 1)
        for k in s.get("required") or []:
            if k not in out:
                raise SchemaError(_join(path, k), "required" + (f": {props[k]['description']}"
                                                               if isinstance(props.get(k), dict)
                                                               and props[k].get("description") else ""), props.get(k))
        for k, sub in props.items():
            if k not in out and isinstance(sub, dict) and "default" in sub:
                out[k] = json.loads(json.dumps(sub["default"]))   # a copy: a mutable default is never shared
        return out
    return v


def _join(path, k):
    return f"{path}.{k}" if path else str(k)


def _near(word, options):
    import difflib
    got = difflib.get_close_matches(word, list(options), n=1, cutoff=0.6)
    return got[0] if got else None


def type_label(s):
    """A short human label for a schema: 'string', 'session', 'list of string', '"a" | "b"'."""
    if s is True or not isinstance(s, dict) or not s:
        return "any"
    if "$ref" in s:
        return s["$ref"].split(":", 1)[1] if s["$ref"].startswith("grovy:") else s["$ref"]
    if "fn" in s:
        return "twig (text)"
    if "enum" in s:
        return " | ".join(json.dumps(e) for e in s["enum"])
    if "oneOf" in s:
        return " | ".join(b["properties"][TAG]["const"] for b in s["oneOf"])
    t = s.get("type")
    if t == "array":
        if s.get("prefixItems"):
            return "(" + ", ".join(type_label(x) for x in s["prefixItems"]) + ")"
        return "list of " + type_label(s.get("items", True))
    if isinstance(t, list):
        return " or ".join(t)
    return t or "any"
