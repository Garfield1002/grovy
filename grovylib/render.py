"""Values for a person, in a terminal: the one renderer of `grovy NOUN VERB`, `grovy watch` and the REPL (`grovy twig`).
Formatting is the frontend's (docs/commands.md, "Results"): a command returns data, never text for a person, and
`--json` always prints that data as it is.

    lines(value, desc=None, order=None, width=None)   -> the lines to print

A list of records with the same fields is a table (the command's `columns` first, else `order`, the fields in the
order a twig record literal or `pick` wrote them, else as they come), a record of short fields aligned `key  value`
lines, a list of scalars one a line, anything else indented JSON-like text. Handles show their whole id (what you
type to use one), an Err `error CODE: message`, an Unknown `unknown: reason`; every string is made safe for the
terminal (tui.safe).

Numbers are shown by the `format` hint of the command's result schema (`returns`; schema.py: `bytes`, `time` seconds
since the epoch, `duration` seconds): 4.0K, 2026-12-09 14:03, 1h02m. A field with no hint is shown by its name when
that name is unambiguous (FALLBACK: `mtime`, `size`, `uptime`...): commands whose schema doesn't say still read well.
"""
import json
import re
import time

from . import tui

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# a field with no format hint, by its name (any schema's hint wins): what grovy's own results call these
FALLBACK = {
    **{k: "time" for k in ("mtime", "updated", "created", "last_event", "ts", "since", "started", "ended",
                           "last_request", "last_run", "last_seen")},
    **{k: "bytes" for k in ("size", "rss", "bytes")},
    **{k: "duration" for k in ("uptime", "elapsed")},
}


class Shown(str):
    """A value already formatted for a person (4.0K): printed as it is, never quoted."""


def is_handle(v):
    return isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ("$stream", "$watch", "$promise", "$ref", "$call")


def err_parts(e):
    """(code, message) of an error value from anywhere (a command, twig, a peer): made safe to print, whatever shape."""
    if isinstance(e, dict):
        return tui.safe(e.get("code") or "failed"), tui.safe(e.get("message") or "")
    return "failed", tui.safe(e)


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def human_bytes(n):
    """1536 -> 1.5K (powers of 1024, as `ls -h`; bytes("1.5K") reads it back)."""
    if abs(n) < 1024:
        return f"{n:g}" if isinstance(n, float) else str(n)
    for unit in "KMGTPE":
        n /= 1024
        if abs(n) < 1024 or unit == "E":
            return (f"{n:.1f}" if abs(n) < 10 else f"{n:.0f}") + unit


def human_time(t, seconds=False):
    """Seconds since the epoch as local time."""
    try:
        return time.strftime("%Y-%m-%d %H:%M" + (":%S" if seconds else ""), time.localtime(t))
    except (OverflowError, OSError, ValueError):
        return str(t)


def human_duration(s):
    """Seconds as 250ms, 4.2s, 3m05s, 1h02m, 3d04h."""
    neg, s = s < 0, abs(s)
    if s < 1:
        out = f"{s * 1000:.0f}ms"
    elif s < 60:
        out = f"{s:.1f}s" if s < 10 and s != int(s) else f"{s:.0f}s"
    elif s < 3600:
        out = f"{int(s // 60)}m{int(s % 60):02d}s"
    elif s < 86400:
        out = f"{int(s // 3600)}h{int(s % 3600 // 60):02d}m"
    else:
        out = f"{int(s // 86400)}d{int(s % 86400 // 3600):02d}h"
    return ("-" if neg else "") + out


def shown(fmt, v, seconds=False):
    """v as the format says, or None when it doesn't apply (not a number; an epoch that can't be one)."""
    if not _number(v):
        return None
    if fmt == "bytes":
        return Shown(human_bytes(v))
    if fmt == "time":
        return Shown(human_time(v, seconds)) if v > 1e8 else None
    if fmt == "duration":
        return Shown(human_duration(v))
    return None


def _sub(schema, key):
    if not isinstance(schema, dict):
        return None
    if isinstance(key, int):
        items = schema.get("items")
        return items if isinstance(items, dict) else None
    props = schema.get("properties")
    s = props.get(key) if isinstance(props, dict) else None
    if s is None and isinstance(schema.get("additionalProperties"), dict):
        s = schema["additionalProperties"]
    return s if isinstance(s, dict) else None


def formatted(v, schema=None, name=None, seconds=False, depth=0):
    """v with each number a hint (or, with none, its field's name) applies to replaced by its Shown text."""
    fmt = schema.get("format") if isinstance(schema, dict) else None
    if fmt is None and name is not None:
        fmt = FALLBACK.get(name)
    if fmt is not None and _number(v):
        return shown(fmt, v, seconds) or v
    if depth > 32 or is_handle(v):
        return v
    if isinstance(v, dict) and set(v) not in ({"$err"}, {"$unknown"}):
        return {k: formatted(x, _sub(schema, k), k, seconds, depth + 1) for k, x in v.items()}
    if isinstance(v, list):
        sub = _sub(schema, 0)
        return [formatted(x, sub, None, seconds, depth + 1) for x in v]
    return v


def compact(v, width=60):
    """One short line for a value (table cells, records' fields)."""
    if isinstance(v, Shown):
        return str(v)
    if is_handle(v):
        k, hid = next(iter(v.items()))   # the whole id: it is what you type to use it
        return f"‹{k[1:]} {tui.safe(hid) if isinstance(hid, str) else compact(hid, width)}›"
    if isinstance(v, dict) and set(v) == {"$err"}:
        code, msg = err_parts(v["$err"])
        return f"‹err {code}: {msg[:width]}›" if msg else f"‹err {code}›"
    if isinstance(v, dict) and set(v) == {"$unknown"}:
        return "‹unknown›"
    if v is None:
        return "none"
    if isinstance(v, bool):
        return "true" if v else "false"
    if _number(v):
        from . import twig
        return twig.numstr(v)
    if isinstance(v, str):
        return tui.safe(v)
    text = tui.safe(json.dumps(v, ensure_ascii=False, separators=(", ", ": "), default=str))
    return text if len(text) <= width else text[:width - 1] + "…"


def _scalar(v):
    return v is None or isinstance(v, (str, int, float, bool)) or is_handle(v)


def _key(k):
    return k if WORD.fullmatch(k) else json.dumps(tui.safe(k), ensure_ascii=False)


def _one_line(v, budget=200):
    if isinstance(v, Shown):
        return str(v)
    if is_handle(v) or (isinstance(v, dict) and set(v) in ({"$err"}, {"$unknown"})):
        return compact(v)
    if isinstance(v, str):
        return json.dumps(tui.safe(v), ensure_ascii=False) if len(v) <= budget else None
    if _scalar(v):
        return compact(v)
    if isinstance(v, list):
        parts = [_one_line(x, budget) for x in v]
        return None if None in parts else "[" + ", ".join(parts) + "]"
    if isinstance(v, dict):
        parts = [(k, _one_line(x, budget)) for k, x in v.items()]
        return None if any(p is None for _, p in parts) else "{" + ", ".join(f"{_key(k)}: {p}" for k, p in parts) + "}"
    return compact(v)


def pretty(v, indent=0):
    """A value as indented, JSON-like text (handles short, strings quoted, control characters made safe)."""
    pad = "  " * indent
    one = _one_line(v)
    if one is not None and len(one) + len(pad) <= 100:
        return one
    if isinstance(v, list):
        return "[\n" + ",\n".join(pad + "  " + pretty(x, indent + 1) for x in v) + "\n" + pad + "]"
    if isinstance(v, dict) and not is_handle(v):
        return "{\n" + ",\n".join(f"{pad}  {_key(k)}: {pretty(x, indent + 1)}" for k, x in v.items()) + "\n" + pad + "}"
    return one if one is not None else compact(v)


def _ordered(keys, order):
    """keys in `order` where it names them (a twig literal's order), the rest after, as they come."""
    if not order:
        return list(keys)
    first = [k for k in order if k in keys]
    return first + [k for k in keys if k not in first]


def _flat(x):
    """A non-empty record whose values are all scalars (shown as `  name: value` lines)."""
    return isinstance(x, dict) and bool(x) and not is_handle(x) and set(x) not in ({"$err"}, {"$unknown"}) and all(
        _scalar(y) for y in x.values())


def _text_fields(v, returns):
    """The string fields of record `v` whose schema says format "text" (shown as a block of lines, last)."""
    if not isinstance(v, dict) or is_handle(v):
        return []
    return [k for k, x in v.items() if isinstance(x, str) and (_sub(returns, k) or {}).get("format") == "text"]


def _blocks(v, keys):
    out = []
    for k in keys:
        out.append(f"{tui.safe(k)}:")
        out += [tui.safe(line) for line in v[k].rstrip("\n").split("\n")]
    return out


def lines(v, desc=None, order=None, width=None):
    """The lines for a person (see the module's doc). `desc`: the command's description (`columns`, `returns`);
    `order`: field names in the order to show them; `width`: the table's width (None: the terminal's)."""
    desc = desc or {}
    v = formatted(v, desc.get("returns"), seconds=isinstance(v, dict))   # (a record's times to the second)
    if isinstance(v, dict) and set(v) == {"$err"}:
        code, msg = err_parts(v["$err"])
        return [f"error {code}: {msg}"]
    if isinstance(v, dict) and set(v) == {"$unknown"}:
        u = v["$unknown"]
        return [f"unknown: {tui.safe(u.get('reason') if isinstance(u, dict) else u)}"]
    if isinstance(v, list) and not v:
        return ["(none)"]
    if isinstance(v, dict) and isinstance(v.get("hits"), list) and isinstance(v.get("providers"), list):
        return search_lines(v, width)
    if isinstance(v, list) and all(isinstance(r, dict) and not is_handle(r) for r in v):
        keys = _ordered(v[0], order)
        given = desc.get("columns") or []
        # the same fields, or every record has the command's columns (a failed job's record has more fields)
        if all(list(r) == list(v[0]) or set(r) == set(keys) for r in v) or (
                given and all(all(c in r for c in given) for r in v)):
            cols = [c for c in (desc.get("columns") or []) if c in keys]
            cols = cols or [k for k in keys if all(_scalar(r[k]) for r in v)][:8] or keys[:8]
            if len(cols) < len(keys) and desc.get("columns") is None and len(keys) <= 8:
                cols = keys
            rows = [[compact(r.get(c), 40) for c in cols] for r in v]
            out, _ = tui.table(rows, header=[c.upper() for c in cols], cut_start=(), total=width)
            return out
    if isinstance(v, list) and all(_scalar(x) for x in v):
        return [compact(x, 200) if not isinstance(x, str) or isinstance(x, Shown) else tui.safe(x) for x in v]
    if isinstance(v, dict) and v and not is_handle(v):
        got = _with_tables(v, desc, width)
        if got is not None:
            return got
    blocks = _text_fields(v, desc.get("returns"))
    if isinstance(v, dict) and v and not is_handle(v) and all(
            _scalar(x) or (_one_line(x, 60) is not None and not (_flat(x) and len(_one_line(x, 60)) > 80))
            for k, x in v.items() if k not in blocks):
        rest = [k for k in v if k not in blocks]
        w = min(20, max(len(k) for k in v))
        out = [f"{tui.safe(k):<{w}}  " + (compact(v[k], 200) if _scalar(v[k]) else _one_line(v[k], 60))
               for k in _ordered(rest, order)]
        return out + _blocks(v, blocks)
    if isinstance(v, dict) and v and not is_handle(v) and all(
            _scalar(x) or _one_line(x, 200) is not None or _flat(x) for k, x in v.items() if k not in blocks):
        # a record with a nested record of short values (an HTTP answer's headers): that one as `  name: value`
        # lines under its key, the others aligned; a long text field (format "text") as lines after them all
        w = min(20, max(len(k) for k in v))
        out = []
        for k in _ordered([k for k in v if k not in blocks], order):
            x = v[k]
            if _scalar(x) or (_one_line(x, 200) is not None and not _flat(x)):
                out.append(f"{tui.safe(k):<{w}}  " + (compact(x, 200) if _scalar(x) else _one_line(x, 200)))
            else:
                out.append(tui.safe(k))
                for n, y in x.items():   # (a value of several lines: one line each, its name repeated)
                    for part in (y.split("\n") if isinstance(y, str) else [None]):
                        out.append(f"  {tui.safe(str(n))}: " + (tui.safe(part) if part is not None
                                                                 else compact(y, 200)))
        return out + _blocks(v, blocks)
    if isinstance(v, Shown):
        return [str(v)]
    if isinstance(v, str):
        return [tui.safe(line) for line in v.split("\n")]
    return pretty(v).split("\n")


def _with_tables(v, desc, width):
    """A record holding lists of records (a page {items, next, skipped}, a usage's children): its short fields as
    `key  value` lines, each list as a table under its name. A page shows its items first, unnamed (with the
    command's `columns`), and the rest on one line after, only what isn't empty. None if it isn't that shape."""
    tables = [k for k, x in v.items() if isinstance(x, list) and x
              and all(isinstance(r, dict) and not is_handle(r) for r in x)]
    if not tables or not all(k in tables or _scalar(x) or _one_line(x, 60) is not None for k, x in v.items()):
        return None
    paged = "items" in v and isinstance(v["items"], list) and "next" in v
    out = []
    if paged:
        out += lines(v["items"], {"columns": desc.get("columns")}, None, width) if v["items"] else ["(none)"]
    else:
        short = {k: x for k, x in v.items() if k not in tables}
        if short:
            out += lines(short, None, None, width)
    for k in tables:
        if paged and k == "items":
            continue
        out.append(f"{tui.safe(k)}:")
        out += ["  " + line for line in lines(v[k], None, None, width)]
    if paged:
        rest = [f"{tui.safe(k)}: {len(x) if isinstance(x, list) else compact(x, 120)}" for k, x in v.items()
                if k not in tables and k != "items" and x not in (None, [], 0, False, "")]
        if rest:
            out.append("(" + ", ".join(rest) + ")")
    return out


def search_lines(v, width=None):
    """A search's answer (search.find): its hits as a table (the machine only when they come from more than one),
    then what wasn't searched and why (a provider that failed, was refused or ran out of time: never left unsaid),
    and how to see more."""
    hits = [h for h in v["hits"] if isinstance(h, dict)]
    where = {h.get("location") for h in hits}
    out = []
    if hits:
        rows = [[compact(h.get("kind"), 14), compact(h.get("title"), 50), compact(h.get("snippet"), 70)]
                + ([compact(h.get("location"), 20)] if len(where) > 1 else []) for h in hits]
        out, _ = tui.table(rows, header=["KIND", "TITLE", "SNIPPET"] + (["MACHINE"] if len(where) > 1 else []),
                           cut_start=(), total=width)
    else:
        out = ["(no hits)"]
    bad = [p for p in v["providers"] if isinstance(p, dict) and p.get("state") not in ("ok", "skipped")]
    for p in bad:
        at = f" @{p.get('machine')}" if p.get("machine") and len(where) > 1 else ""
        out.append(tui.safe(f"not searched: {p.get('source')}{at}: {p.get('state')}"
                            + (f" ({_one_line(p.get('error'), 120) or ''})" if p.get("error") else "")))
    if v.get("next"):
        out.append(tui.safe(f"more: --after {v['next']}"))
    return out


# ----------------------------------------------------------------------------------- field order from twig source
def key_order(core):
    """The field names, in the order the source wrote them, of the records a twig core makes last (a record
    literal, or `pick(r, [names])`, at the end of its body, through map/filter/let/if/|>). None if it makes none
    that can be seen. twig's records have no order (code-point order, by its spec): this is only for display."""
    def walk(e, depth=0):
        if depth > 50 or not isinstance(e, list) or not e:
            return None
        head = e[0]
        if head == "twig" and len(e) == 3:
            return walk(e[2], depth + 1)
        if head == "record":
            return [kv[0] for kv in e[1:] if isinstance(kv, list) and kv and isinstance(kv[0], str)]
        if head == "fn" and len(e) == 3:
            return walk(e[2], depth + 1)
        if head == "let" and len(e) == 4:
            return walk(e[3], depth + 1)
        if head == "if" and len(e) == 4:
            return walk(e[2], depth + 1) or walk(e[3], depth + 1)
        if head == "call" and len(e) >= 3:
            name = e[1]
            if name == "pick" and len(e) == 4:
                ks = e[3]
                if isinstance(ks, list) and ks[:1] == ["lit"] and isinstance(ks[1], list):
                    return [k for k in ks[1] if isinstance(k, str)]
                if isinstance(ks, list) and ks[:1] == ["list"]:
                    return [k[1] for k in ks[1:] if isinstance(k, list) and k[:1] == ["lit"] and isinstance(k[1], str)]
                return None
            if name in ("map", "flat_map") and len(e) == 4:
                return walk(e[3], depth + 1)
            if name in ("filter", "sort_by", "take", "drop", "reverse", "sort", "unique"):
                return walk(e[2], depth + 1)
            return None
        if head == "apply" and len(e) >= 2:
            return walk(e[1], depth + 1)
        if head == "list" and len(e) > 1:
            return walk(e[1], depth + 1)
        if head == "lit" and len(e) == 2:   # constant data, in the order the source wrote it
            v = e[1][0] if isinstance(e[1], list) and e[1] else e[1]
            return list(v) if isinstance(v, dict) else None
        return None
    try:
        got = walk(core)
    except Exception:   # display only: never a reason for a line to fail
        return None
    return got or None
